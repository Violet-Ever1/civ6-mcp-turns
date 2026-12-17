"""The optional turn stream is causal, private and independent of game actions."""

import json
from types import SimpleNamespace

import pytest
import test_fast_turns as helpers

from civ_mcp.turns import timeline
from civ_mcp.turns.plan import Plan, Task
from civ_mcp.turns.store import Store

sim = helpers.sim


def records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]


def setup(monkeypatch, path):
    monkeypatch.setenv("CIV_MCP_TURN_TRACE", str(path))
    return timeline.TurnTimeline()


def test_advance_streams_real_boundaries_even_inside_one_request(
    sim, tmp_path, monkeypatch
):
    game, api = sim
    path = tmp_path / "private" / "turns.jsonl"
    api.timeline = setup(monkeypatch, path)
    snap = helpers.run(api.call("get_turn_snapshot"))
    assert len(records(path)) == 1
    first = records(path)[0]
    assert first["turn"] == 10 and first["kind"] == "turn_begin" and first["partial"]
    assert first["decisions"] == 1 and first["ready_units"] == 1
    assert first["cities"] == 1 and first["units"] == 1
    plan = Plan(
        plan_id="watch",
        tasks=[Task(id="guard", action="skip", unit_id=65537, repeat_until=15)],
        memory={"strategy": "Never export this"},
    )
    start = helpers.execute(api, plan, snap)
    # Check ordering at each actual dispatch, not just after the fact.
    send = game.request

    async def inspect(code, *args, **kwargs):
        if "ACTION_ENDTURN" in code:
            row = records(path)[-1]
            assert row["kind"] == "turn_begin" and row["turn"] == game.s.turn
        return await send(code, *args, **kwargs)

    monkeypatch.setattr(game, "request", inspect)
    result = helpers.advance(api, start)
    assert result["advanced"] == 3 and game.ends == 3
    rows = records(path)
    assert len(rows) == 7 and rows[-1]["decisions"] == 1
    assert len({r["id"] for r in rows}) == 4
    for i in range(3):
        begin, end, nxt = rows[i * 2 : i * 2 + 3]
        assert begin["kind"] == "turn_begin" and end["kind"] == "turn_end"
        assert begin["id"] == end["id"] and begin["turn"] == end["turn"] == 10 + i
        assert begin["ts"] <= end["settlement_begin_ts"] <= end["ts"] == nxt["ts"]
        assert end["interrupted"] is (i == 0)
        assert end["wall_ms"] >= end["server_ms"] >= end["settlement_ms"] > 0
        assert end["wall_ms"] == pytest.approx(
            end["server_ms"] + end["other_wait_ms"], abs=0.003
        )
        assert end["mcp_rtt_ms"] is None
        assert "wall_ms" not in begin
    assert sum(
        r["settlement_ms"] for r in rows if r["kind"] == "turn_end"
    ) == pytest.approx(result["metrics"]["settlement_ms"], abs=30)
    assert helpers.advance(api, start)["replayed"]
    assert records(path) == rows and not api.timeline.failed
    data = path.read_text()
    for value in (
        "Never export this",
        "65537",
        "CIVILIZATION_",
        "alpha",
        "北京",
        "LEADER_",
        "UNIT_",
    ):
        assert value not in data


def test_unwritable_trace_does_not_change_execution(sim, tmp_path, monkeypatch):
    game, api = sim
    path = tmp_path / "occupied.jsonl"
    path.mkdir()
    api.timeline = setup(monkeypatch, path)
    snap = helpers.run(api.call("get_turn_snapshot"))
    assert snap["ok"] and snap["timeline_write_failed"]
    r = helpers.execute(api, helpers.repair_plan(), snap)
    assert r["ok"] and r["timeline_write_failed"]
    assert len(game.commands) == 2


def test_bad_extension_does_not_append_to_other_files(tmp_path, monkeypatch):
    path = tmp_path / "save.db"
    path.write_bytes(b"original")
    o = setup(monkeypatch, path)
    with_store(o)
    assert o.failed and path.read_bytes() == b"original"


def with_store(observer, multi=False):
    db = Store(":memory:")
    try:
        s = helpers.state()
        s.game["multiplayer"] = multi
        db.observe(s)
        observer.observe(s, db)
    finally:
        db.close()


def test_default_off_and_no_multiplayer(tmp_path, monkeypatch):
    monkeypatch.delenv("CIV_MCP_TURN_TRACE", raising=False)
    o = timeline.TurnTimeline()
    with_store(o)
    assert o.path is None and not o.failed
    path = tmp_path / "multi.jsonl"
    with_store(setup(monkeypatch, path), True)
    assert not path.exists()


def test_monotonic_totals_and_manual_wait(tmp_path, monkeypatch):
    path = tmp_path / "time.jsonl"
    o = setup(monkeypatch, path)
    db = Store(":memory:")
    timer = [20.0]
    clock = SimpleNamespace(monotonic=lambda: timer[0], time=lambda: 1000 + timer[0])
    monkeypatch.setattr(timeline, "time", clock)

    async def go():
        s = helpers.state()
        db.observe(s)
        async with o.tool():
            o.observe(s, db)
            timer[0] += 1.0
        timer[0] += 10.0
        async with o.tool():
            o.start_settlement()
            timer[0] += 4.0
            s.game["turn"] += 1
            o.observe(s, db)
            assert len(records(path)) == 1
            o.finish_settlement(False)
            o.observe(s, db, settled=True)
            timer[0] += 2
        timer[0] += 1
        async with o.tool():
            o.start_settlement()
            timer[0] += 2
            o.finish_settlement(True)
            o.observe(s, db)
            assert len(records(path)) == 3
            s.game["turn"] += 1
            o.observe(s, db)

    try:
        helpers.run(go())
    finally:
        db.close()
    first, second = records(path)[1::2]
    assert (
        first["wall_ms"],
        first["server_ms"],
        first["settlement_ms"],
        first["other_wait_ms"],
    ) == (15000, 5000, 4000, 10000)
    assert second["wall_ms"] == 5000 and second["server_ms"] == 4000
    assert second["interrupted"]


def test_timeout_is_not_a_completed_turn(sim, tmp_path, monkeypatch):
    game, api = sim
    game.s.records["unit"][0]["ready"] = False
    game.mode = "poll_error"
    path = tmp_path / "turns.jsonl"
    api.timeline = setup(monkeypatch, path)
    snap = helpers.run(api.call("get_turn_snapshot"))
    assert not helpers.advance(api, snap)["ok"]
    blocked = helpers.run(api.call("get_turn_snapshot"))
    assert blocked["pending"] and len(records(path)) == 1 and game.ends == 1
    game.s.game["outcome"] = "victory"
    finished = helpers.run(api.call("get_turn_snapshot"))
    assert finished["game"]["outcome"] == "victory"
    assert (
        len(records(path)) == 2
        and records(path)[1]["terminal"]
        and records(path)[1]["interrupted"]
    )


def test_only_selected_interruption_kinds_reach_local_log(sim, tmp_path, monkeypatch):
    _, api = sim
    path = tmp_path / "trace.jsonl"
    api.timeline = setup(monkeypatch, path)
    api.timeline.interruption("disaster")
    helpers.run(api.call("get_turn_snapshot"))
    api.timeline.interruption("diplomacy")
    api.timeline.interruption("unrecognized")
    api.timeline.interruption("disaster")
    first, dip, report = records(path)
    assert first["id"] == dip["id"] == report["id"]
    assert dip["kind"] == report["kind"] == "interruption"
    assert (dip["reason"], report["reason"]) == ("diplomacy", "disaster")
    assert set(report) == {"id", "ts", "kind", "replay", "turn", "reason"}


@pytest.mark.parametrize("screen", ["report", "wonder", "natural", "project"])
def test_post_dialog_popup_uses_poll_without_new_end(
    sim, monkeypatch, tmp_path, screen
):
    from civ_mcp.turns.wire import Timing

    game, api = sim
    path = tmp_path / "trace.jsonl"
    api.timeline = setup(monkeypatch, path)
    helpers.run(api.call("get_turn_snapshot"))
    game.s.game["active"] = False
    game.s.records["status"].update(sent=True, congress=False, diplomacy=False)
    snap = helpers.run(api.call("get_turn_snapshot"))
    send = game.request
    clicks = []
    seen = []

    async def reply(code, timeout=6, *, report=False):
        assert "ACTION_ENDTURN" not in code
        if report:
            assert report == (True if screen == "report" else screen)
            clicks.append(code)
            return ["closed"]
        if not seen:
            seen.append(code)
            return ["10|" + screen + "|10"]
        game.s.game["active"] = True
        game.s.records["status"]["sent"] = False
        return ["10|" + (await send(code, timeout))[0]]

    monkeypatch.setattr(game, "request", reply)

    async def resume():
        async with api.lock, game.turn_channel(Timing()) as ch:
            return await api.resume_interrupted(ch, snap["snapshot_id"])

    observe = api.timeline.observe

    def boundary(state, store, *, settled=False):
        observe(state, store, settled=settled)
        if settled and state.turn == 11:
            api.timeline.pause = {"type": "performance_pause", "ticket": "third"}

    monkeypatch.setattr(api.timeline, "observe", boundary)
    result = helpers.run(resume())
    assert result["ok"] and result["turn"] == 11
    assert result["needs_replan"] and not result["review_token"]
    assert result["events"].count(api.timeline.pause) == 1
    assert game.ends == 0 and len(clicks) == 1 and "OnClose()" in clicks[0]
    assert (
        game.timing.reports
        + game.timing.wonders
        + game.timing.natural_wonders
        + game.timing.projects
        == game.timing.settled
        == 1
    )
    assert game.timing.natural_wonders == int(screen == "natural")
    assert game.timing.projects == int(screen == "project")
    assert game.timing.wonders == int(screen == "wonder")
    assert [r["reason"] for r in records(path) if r["kind"] == "interruption"] == [
        "disaster" if screen == "report" else screen
    ]
    assert records(path)[-2]["interrupted"]
    with pytest.raises(ValueError):
        helpers.run(resume())


@pytest.mark.parametrize(
    "reason",
    ["active", "unsent", "stale", "dialog", "congress", "hold", "multi", "terminal"],
)
def test_resume_requires_resolved_interruption(sim, reason):
    from civ_mcp.turns.wire import Timing

    game, api = sim
    game.s.game.update(
        active=reason == "active",
        multiplayer=reason == "multi",
        outcome="victory" if reason == "terminal" else "",
    )
    game.s.records["status"].update(
        sent=reason != "unsent",
        diplomacy=reason == "dialog",
        congress=reason == "congress",
    )
    snap = helpers.run(api.call("get_turn_snapshot"))
    if reason == "hold":
        api.timeline.pause = {"type": "performance_pause"}

    async def resume():
        async with api.lock, game.turn_channel(Timing()) as ch:
            return await api.resume_interrupted(
                ch, "old" if reason == "stale" else snap["snapshot_id"]
            )

    with pytest.raises(ValueError):
        helpers.run(resume())
    assert game.ends == game.timing.requests == 0


def test_partial_path_with_moves_left_is_not_reissued_or_discarded(sim):
    game, api = sim
    game.s.tiles[3] = {**game.s.tiles[1], "x": 3, "index": 3}
    snap = helpers.run(api.call("get_turn_snapshot"))
    plan = Plan(
        plan_id="p", tasks=[Task(id="route", action="move", unit_id=65537, x=3, y=0)]
    )
    initial = helpers.execute(api, plan, snap)
    reply = helpers.advance(api, initial)
    assert reply["ok"] and reply["needs_replan"]
    assert reply["events"] == [
        {
            "type": "movement_review",
            "task": "route",
            "unit_id": 65537,
            "at": [2, 0],
            "target": [3, 0],
            "moves": 1,
        }
    ]
    assert reply["remaining"] == ["route"] and reply["results"][0]["verified"]
    assert not game.ends and len(game.commands) == 1
    assert helpers.advance(api, initial)["replayed"]
    assert len(game.commands) == 1
    state = helpers.run(api.call("get_turn_snapshot"))
    assert state["tasks"][0]["id"] == "route"


def test_satellite_reports_do_not_resubmit_the_turn(sim, monkeypatch, tmp_path):
    from civ_mcp.turns.wire import Timing

    game, api = sim
    path = tmp_path / "flight.jsonl"
    api.timeline = setup(monkeypatch, path)
    game.s.game["active"] = False
    game.s.records["status"].update(sent=True, congress=False, diplomacy=False)
    snap = helpers.run(api.call("get_turn_snapshot"))
    send = game.request
    queue = ["natural"] * 9 + ["project"]
    closed = []

    async def receive(code, timeout=6, *, report=False):
        assert "ACTION_ENDTURN" not in code
        if report:
            assert report == queue.pop(0)
            assert "OnClose()" in code and "GetPlot" not in code
            closed.append(report)
            return ["closed"]
        if queue:
            return ["10|" + queue[0] + "|11"]
        game.s.game["active"] = True
        game.s.records["status"]["sent"] = False
        return ["10|" + (await send(code, timeout))[0]]

    monkeypatch.setattr(game, "request", receive)

    async def resume():
        async with api.lock, game.turn_channel(Timing()) as ch:
            return await api.resume_interrupted(ch, snap["snapshot_id"])

    result = helpers.run(resume())
    assert result["ok"] and result["turn"] == 11 and not game.ends
    assert closed == ["natural"] * 9 + ["project"]
    assert game.timing.report()["project_reports"] == 1
    assert game.timing.report()["natural_wonder_reports"] == 9


def test_dialog_can_already_show_the_next_turn_before_it_is_active(sim, monkeypatch):
    from civ_mcp.turns.wire import Timing

    game, api = sim
    game.s.records["unit"][0]["ready"] = False
    snap = helpers.run(api.call("get_turn_snapshot"))
    old = game.request
    replies = []

    async def request(code, *args, **kwargs):
        if "ACTION_ENDTURN" in code:
            return await old(code)
        if not replies:
            replies.append("dialog")
            game.s.game.update(turn=11, active=False)
            game.s.records["status"].update(diplomacy=True, sent=True)
            return ["stop|diplomacy"]
        if kwargs.get("report"):
            assert "expectedTurn=10 " in code and kwargs["report"] == "project"
            replies.append("close")
            return ["closed"]
        assert "poll(emit,true)" in code
        if len(replies) == 1:
            replies.append("project")
            return ["10|project|11"]
        game.s.game["active"] = True
        game.s.records["status"]["sent"] = False
        replies.append("active")
        return ["10|active|11"]

    monkeypatch.setattr(game, "request", request)
    stopped = helpers.advance(api, snap)
    assert stopped["events"] == [{"type": "diplomacy", "during_settlement": True}]
    assert stopped["advanced"] == 0 and stopped["turn"] == 11
    assert game.ends == 1 and not game.s.game["active"]
    game.s.records["status"]["diplomacy"] = False
    current = helpers.run(api.call("get_turn_snapshot"))

    async def resume():
        async with api.lock, game.turn_channel(Timing()) as ch:
            return await api.resume_interrupted(ch, current["snapshot_id"])

    result = helpers.run(resume())
    assert result["turn"] == 11 and result["ok"] and game.ends == 1
    assert replies == ["dialog", "project", "close", "active"] and not game.commands


@pytest.mark.parametrize(
    "frames",
    [
        ["active|11"],
        ["8|active|11"],
        ["12|active|11"],
        ["11|active|11"],
        ["10|active|12"],
        ["10|wait|11", "11|active|12"],
        ["10|project|10"],
    ],
)
def test_resume_never_guesses_origin_or_accepts_a_second_advance(
    sim, monkeypatch, frames
):
    from civ_mcp.turns.engine import Unconfirmed
    from civ_mcp.turns.wire import Timing

    game, api = sim
    game.s.game.update(turn=11, active=False)
    game.s.records["status"].update(sent=True)
    snap = helpers.run(api.call("get_turn_snapshot"))

    async def request(code, *args, **kwargs):
        assert "ACTION_ENDTURN" not in code and not kwargs.get("report")
        return [frames.pop(0)]

    monkeypatch.setattr(game, "request", request)

    async def resume():
        async with api.lock, game.turn_channel(Timing()) as ch:
            return await api.resume_interrupted(ch, snap["snapshot_id"])

    with pytest.raises(Unconfirmed):
        helpers.run(resume())
    assert not frames and not game.ends and not game.commands


def test_sustained_idle_polls_slow_down_but_reset_after_progress(sim, monkeypatch):
    from civ_mcp.turns import engine

    game, api = sim
    sleeps = []
    old = game.request
    game.s.records["unit"][0]["ready"] = False

    async def delay(seconds):
        sleeps.append(seconds)

    async def reply(code, *args, **kwargs):
        if "ACTION_ENDTURN" in code:
            return await old(code)
        if kwargs.get("report"):
            assert kwargs["report"] == "wonder"
            return ["closed"]
        if len(sleeps) <= 60:
            return ["wait|10"]
        if len(sleeps) == 61:
            return ["wait|11"]
        if len(sleeps) == 62:
            return ["wonder|11"]
        return await old(code)

    monkeypatch.setattr(game, "request", reply)
    monkeypatch.setattr(engine.asyncio, "sleep", delay)
    snap = helpers.run(api.call("get_turn_snapshot"))
    result = helpers.advance(api, snap, limit=1)
    assert game.ends == 1 and result["advanced"] == 1 and result["ok"]
    assert sleeps[:4] == pytest.approx([0.08, 0.12, 0.18, 0.23])
    assert all(v == 0.23 for v in sleeps[3:54])
    assert sleeps[59:] == pytest.approx([0.5, 0.5, 0.23, 0.08, 0.12])
