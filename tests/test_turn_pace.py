"""Safe pacing tests. All game traffic uses offline synthetic frames."""

import json
import sqlite3
from types import SimpleNamespace

import pytest
import test_fast_turns as helpers
from pydantic import ValidationError

from civ_mcp.turns import pace, timeline
from civ_mcp.turns.plan import Plan, Task, decide

sim = helpers.sim


def row(p, turn, elapsed, auto=False, scope="one", ts=100, interrupted=False):
    start = {
        "turn": turn,
        "ts": ts,
        "id": f"k{turn}",
        "decisions": int(not auto),
        "threats": 0,
    }
    p.begin(scope, "A", start)
    end = {
        "id": start["id"],
        "turn": turn,
        "ts": ts + elapsed / 1000,
        "wall_ms": elapsed,
        "interrupted": interrupted,
    }
    p.finish(scope, end)
    return end


@pytest.fixture
def ledger():
    db = sqlite3.connect(":memory:")
    try:
        yield pace.Pace(db, 3)
    finally:
        db.close()


def test_nonconsecutive_overruns_are_durable_and_isolated(ledger):
    p = ledger
    assert not row(p, 1, 59999)["severe"]
    assert row(p, 2, 60000)["severe_count"] == 1
    assert not row(p, 3, 53000, interrupted=True)["severe"]
    assert row(p, 4, 61000, interrupted=True)["severe_count"] == 2
    assert not p.event("one")
    last = row(p, 5, 67000)
    p.finish("one", last)
    assert last["severe_count"] == 3 and p.strikes("one") == 3
    assert not p.event("two")
    prior = p.event("one")
    assert prior["after_turn"] == 5
    assert pace.Pace(p.db, 3).event("one") == prior
    ticket = prior["ticket"]
    for args in (
        ("wrong", "change", "tests"),
        (ticket, " ", "tests"),
        (ticket, "change", ""),
    ):
        with pytest.raises(ValueError):
            pace.resolve(p.db, *args)
        assert p.event("one") == prior
    pace.resolve(p.db, ticket, "change", "tests")
    assert not p.event("one") and p.strikes("one") == 0
    with pytest.raises(ValueError):
        pace.resolve(p.db, ticket, "again", "tests")
    assert row(p, 6, 64000, ts=1_000_000_000_000)["severe_count"] == 1


def test_automatic_uses_only_prior_comparable_turns(ledger):
    p = ledger
    assert not row(p, 1, 11000, True)["severe"]
    for turn in range(2, 23):
        assert not row(p, turn, 6000, True)["severe"]
    row(p, 23, 58000, False)
    assert not row(p, 24, 14999, True)["severe"]
    assert row(p, 25, 15001, True)["severe"]
    assert not row(p, 26, 15002, False)["severe"]
    assert row(p, 27, 15003, True)["delay_budget_ms"] == 15000


def test_maintenance_is_annotated_not_erased(ledger, monkeypatch):
    p = ledger
    for i in range(3):
        row(p, i, 60000, ts=100 + 60 * i)
    ticket = p.event("one")["ticket"]
    monkeypatch.setattr(pace, "time", SimpleNamespace(time=lambda: 400))
    pace.resolve(p.db, ticket, "batch orders", "replayed fixture")
    result = row(p, 3, 124000, ts=280)
    assert result["wall_ms"] == 124000 and result["maintenance_ms"] == 120000
    assert result["active_ms"] == 4000 and result["interrupted"]
    assert not result["severe"] and not p.event("one")


def test_restart_reattaches_open_trace_and_rejects_mismatch(ledger):
    begin = {"id": "first", "turn": 1, "ts": 2, "decisions": 1, "threats": 0}
    original = ledger.begin("c", "session", begin)
    assert ledger.begin("c", "session", {**begin, "ts": 3, "id": "new"}) == original
    with pytest.raises(ValueError):
        ledger.begin("c", "other", begin)
    with pytest.raises(ValueError):
        ledger.finish("c", {"turn": 1, "id": "not-the-same"})


def test_pause_stops_in_the_middle_of_one_batch_and_survives_restart(
    sim, tmp_path, monkeypatch
):
    game, api = sim
    path = tmp_path / "turns.jsonl"
    monkeypatch.setenv("CIV_MCP_TURN_TRACE", str(path))
    monkeypatch.setenv("CIV_MCP_DELAY_LIMIT", "3")
    elapsed = [0.0]
    clock = SimpleNamespace(
        time=lambda: 10000 + elapsed[0], monotonic=lambda: elapsed[0]
    )
    monkeypatch.setattr(timeline, "time", clock)
    monkeypatch.setattr(pace, "time", clock)
    api.timeline = timeline.TurnTimeline()
    old = game.request

    async def slow(code, *args, **kwargs):
        reply = await old(code, *args, **kwargs)
        if "ACTION_ENDTURN" in code:
            elapsed[0] += 65
        game.s.records["diplo"][0]["war"] = False
        return reply

    monkeypatch.setattr(game, "request", slow)
    snap = helpers.run(api.call("get_turn_snapshot"))
    plan = Plan(
        plan_id="g",
        tasks=[
            Task(
                id="h",
                action="skip",
                unit_id=65537,
                repeat_until=28,
                guard_x=1,
                guard_y=0,
            )
        ],
    )
    start = helpers.execute(api, plan, snap)
    result = helpers.advance(api, start, limit=10)
    assert game.ends == 3 and result["advanced"] == 3 and result["needs_replan"]
    event = result["events"][0]
    assert event["type"] == "performance_pause" and event["after_turn"] == 12
    assert helpers.advance(api, start, limit=10)["replayed"]
    api.timeline = timeline.TurnTimeline()
    paused = helpers.run(api.call("get_turn_snapshot"))
    assert event in paused["events"] and not paused["review_token"]
    assert not helpers.advance(api, paused, "again")["ok"]
    assert (
        helpers.execute(api, helpers.repair_plan(), paused)["error"]
        == "performance_pause"
    )
    assert game.ends == 3 and len(game.commands) == 3
    assert len(path.read_text().splitlines()) == 7
    elapsed[0] += 120
    pace.resolve(api.store.db, event["ticket"], "changed", "verified")
    fresh = helpers.run(api.call("get_turn_snapshot"))
    assert not fresh["events"]
    result = helpers.advance(api, fresh, "continue", 1)
    assert game.ends == 4 and result["advanced"] == 1
    last = json.loads(path.read_text().splitlines()[-2])
    assert last["maintenance_ms"] == 120000 and last["active_ms"] == 65000
    assert last["severe_count"] == 1 and last["wall_ms"] == 185000


def test_trace_failure_stops_only_when_opted_in(sim, tmp_path, monkeypatch):
    game, api = sim
    monkeypatch.setenv("CIV_MCP_TURN_TRACE", str(tmp_path / "oops.db"))
    monkeypatch.setenv("CIV_MCP_DELAY_LIMIT", "3")
    api.timeline = timeline.TurnTimeline()
    start = helpers.run(api.call("get_turn_snapshot"))
    assert start["ok"] and start["timeline_write_failed"]
    assert any(e.get("reason") == "monitor_unavailable" for e in start["events"])
    assert helpers.advance(api, start)["error"] == "performance_pause"
    assert not game.ends and not game.commands


@pytest.mark.parametrize("value", ["", "1.5", "-1", "999", "3x"])
def test_invalid_limit(monkeypatch, value):
    monkeypatch.setenv("CIV_MCP_DELAY_LIMIT", value)
    with pytest.raises(ValueError):
        pace.configured()


def test_limit_requires_trace(monkeypatch):
    monkeypatch.setenv("CIV_MCP_DELAY_LIMIT", "3")
    monkeypatch.delenv("CIV_MCP_TURN_TRACE", raising=False)
    with pytest.raises(ValueError):
        pace.configured()


def test_guard_displacement_and_schema():
    s = helpers.state()
    t = Task(
        id="watch", action="skip", unit_id=65537, guard_x=1, guard_y=0, repeat_until=20
    )
    assert decide(s, [t]) == ([t], [])
    s.records["unit"][0]["x"] = 2
    picked, events = decide(s, [t])
    assert not picked and events[0]["reason"] == "guard_displaced"
    args = t.model_dump()
    for change in ({"guard_x": None}, {"action": "heal", "repeat_until": None}):
        with pytest.raises(ValidationError):
            Task.model_validate({**args, **change})


def test_verified_plan_snapshot_does_not_add_a_game_read(sim, monkeypatch):
    from civ_mcp.turns import engine

    game, api = sim
    original = helpers.run(api.call("get_turn_snapshot"))
    reads = []

    async def meter(ch, previous=None):
        reads.append(1)
        return await game.read(ch, previous)

    monkeypatch.setattr(engine, "read_state", meter)
    plan = helpers.repair_plan()
    result = helpers.run(
        api.call(
            "execute_turn_plan",
            plan=plan,
            snapshot_id=original["snapshot_id"],
            decision_snapshot=True,
        )
    )
    assert result["ok"] and len(reads) == 3  # preflight and two verified layers
    snap = result["snapshot"]
    assert snap["snapshot_id"] == result["snapshot_id"] and not snap["pending"]
    actual = helpers.run(api.call("get_turn_snapshot"))
    assert all(snap[k] == actual[k] for k in snap)
    replay = helpers.execute(api, plan, original)
    assert replay["replayed"] and "snapshot" not in replay and len(game.commands) == 2


def test_missing_optional_snapshot_after_commit_is_never_a_failed_write(
    sim, monkeypatch
):
    game, api = sim
    original = helpers.run(api.call("get_turn_snapshot"))

    def fail(*a, **kw):
        raise sqlite3.OperationalError("sample error")

    monkeypatch.setattr(api, "describe", fail)
    result = helpers.run(
        api.call(
            "execute_turn_plan",
            plan=helpers.repair_plan(),
            snapshot_id=original["snapshot_id"],
            decision_snapshot=True,
        )
    )
    assert result["ok"] and result["snapshot_unavailable"] and len(game.commands) == 2
    assert not api.store.pending(api.state.scope)


def test_limit_snapshot_returns_a_fresh_handle(sim):
    _, api = sim
    start = helpers.run(api.call("get_turn_snapshot"))
    hold = Task(id="g", action="skip", unit_id=65537, repeat_until=12)
    ready = helpers.execute(api, Plan(plan_id="new", tasks=[hold]), start)
    result = helpers.run(
        api.call(
            "advance_until_event",
            request_id="step",
            max_turns=1,
            snapshot_id=ready["snapshot_id"],
            decision_snapshot=True,
        )
    )
    assert result["stop"] == "limit" and result["advanced"] == 1
    snap = result["snapshot"]
    assert snap["snapshot_id"] == result["snapshot_id"] and snap["turn"] == 11
    assert not snap["pending"] and snap["tasks"][0]["id"] == "g"


def test_delayed_turn_prevents_model_call(sim, monkeypatch):
    from civ_mcp.turns.client import TurnClient

    _, api = sim
    api.timeline.pause = {"type": "performance_pause"}

    class Session:
        async def call_tool(self, tool, args):
            assert tool == "get_turn_snapshot"
            return SimpleNamespace(
                is_error=False, structured_content=await api.call(tool, **args)
            )

    async def invalid(s):
        raise AssertionError("must not plan during maintenance")

    response = helpers.run(TurnClient(Session()).play(invalid, 3))
    assert response["events"][0]["type"] == "performance_pause"


def test_restart_during_settlement_preserves_elapsed_time_and_pause(ledger):
    for turn in (1, 2):
        row(ledger, turn, 60000, ts=turn * 80)
    ledger.begin(
        "one", "A", {"turn": 3, "ts": 260, "id": "last", "decisions": 1, "threats": 0}
    )
    restart = pace.Pace(ledger.db, 3)
    assert restart.recover_previous("one", "B", 4, 360) is None
    assert restart.recover_previous("two", "A", 4, 360) is None
    assert restart.recover_previous("one", "A", 5, 360) is None
    with pytest.raises(ValueError):
        restart.recover_previous("one", "A", 4, 250)
    end = restart.recover_previous("one", "A", 4, 360)
    assert end["wall_ms"] == 100000 and end["severe_count"] == 3
    assert end["id"] == "last" and end["interrupted"] and end["partial"]
    assert end["settlement_ms"] is None and end["server_ms"] is None
    assert restart.event("one")["after_turn"] == 3
    assert restart.recover_previous("one", "A", 4, 361) is None


@pytest.mark.parametrize("restart", [False, True])
def test_identical_reload_rebinds_one_clock_and_preserves_pending(
    tmp_path, monkeypatch, restart
):
    from civ_mcp.turns.store import Store

    path = tmp_path / "turns.jsonl"
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("CIV_MCP_TURN_TRACE", str(path))
    monkeypatch.setenv("CIV_MCP_DELAY_LIMIT", "3")
    ticks = [100.0]
    clock = SimpleNamespace(time=lambda: ticks[0], monotonic=lambda: ticks[0])
    monkeypatch.setattr(timeline, "time", clock)
    o = timeline.TurnTimeline()
    store = Store(db_path)
    try:
        old = helpers.state()
        store.observe(old)
        o.observe(old, store)
        store.begin(old, "outstanding", "sig")
        ident = o.current["id"]
        ticks[0] += 3
        o.start_settlement()
        ticks[0] += 1
        o.interruption("diplomacy")
        o.finish_settlement(True)
        if restart:
            store.close()
            store = Store(db_path)
            o = timeline.TurnTimeline()
        ticks[0] += 70
        reload = helpers.parse(
            [r.replace("|alpha|", "|beta|") for r in helpers.BASE], "abc"
        )
        assert reload.fingerprint == old.fingerprint and reload.session != old.session
        assert store.observe(reload) == []
        o.observe(reload, store)
        assert reload.scope == old.scope and reload.snapshot_id != old.snapshot_id
        assert not o.failed and not o.pause and o.current["id"] == ident
        assert store.pending(reload.scope)["request_id"] == "outstanding"
        assert len(path.read_text().splitlines()) == 2
        assert tuple(
            store.db.execute(
                "SELECT session,started,budget,trace,wall FROM pace_turns"
            ).fetchone()
        ) == ("beta", 100.0, 60000.0, ident, None)
        # The PACING change must not make an earlier action handle valid.
        with pytest.raises(ValueError, match="snapshot changed"):
            store.begin(old, "bad", "sig")
        o.start_settlement()
        ticks[0] += 1
        o.interruption("wonder")
        ticks[0] += 2
        o.finish_settlement(False)
        reload.game["turn"] += 1
        reload.fingerprint = "advanced"
        store.observe(reload)
        o.observe(reload, store, settled=True)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        assert [r["kind"] for r in rows] == [
            "turn_begin",
            "interruption",
            "interruption",
            "turn_end",
            "turn_begin",
        ]
        end = rows[-2]
        assert end["wall_ms"] == 77000 and end["severe_count"] == 1
        assert end["interrupted"] and end["recovered"] and end["partial"]
        assert (
            end["settlement_begin_ts"]
            is end["settlement_ms"]
            is end["server_ms"]
            is None
        )
        assert end["other_wait_ms"] is None and end["lua_ms"] is None
    finally:
        store.close()


def test_reload_branch_has_no_false_completion_or_inherited_orders(
    tmp_path, monkeypatch
):
    from civ_mcp.turns.store import Store

    path = tmp_path / "t.jsonl"
    monkeypatch.setenv("CIV_MCP_TURN_TRACE", str(path))
    monkeypatch.setenv("CIV_MCP_DELAY_LIMIT", "3")
    db = Store(":memory:")
    try:
        o = timeline.TurnTimeline()
        before = helpers.state()
        db.observe(before)
        o.observe(before, db)
        db.begin(before, "pending", "sig")
        changed = helpers.parse(
            [
                r.replace("|alpha|", "|beta|").replace("economy|110|", "economy|120|")
                for r in helpers.BASE
            ],
            "abc",
        )
        assert db.observe(changed)[0]["type"] == "new_timeline"
        o.observe(changed, db)
        assert changed.scope != before.scope and not o.failed
        assert not db.pending(changed.scope) and db.pending(before.scope)
        assert [json.loads(r)["kind"] for r in path.read_text().splitlines()] == [
            "turn_begin",
            "turn_begin",
        ]
        assert (
            db.db.execute(
                "SELECT count(*) FROM pace_turns WHERE wall IS NULL"
            ).fetchone()[0]
            == 2
        )
    finally:
        db.close()


def test_same_session_restart_preserves_pause_and_treats_partial_data_as_unknown(
    tmp_path, monkeypatch
):
    from civ_mcp.turns.store import Store

    trace = tmp_path / "live.jsonl"
    monkeypatch.setenv("CIV_MCP_TURN_TRACE", str(trace))
    monkeypatch.setenv("CIV_MCP_DELAY_LIMIT", "3")
    db = Store(":memory:")
    try:
        s = helpers.state()
        db.observe(s)
        o = timeline.TurnTimeline()
        o.observe(s, db)
        for n in range(3):
            row(o.pace, n, 61000, scope=s.scope)
        prior = o.pace.event(s.scope)
        assert prior
        other = timeline.TurnTimeline()
        db.observe(s)
        other.observe(s, db)
        assert (
            other.current["partial"]
            and other.current["recovered"]
            and other.pause == prior
        )
        assert not other.failed
        reloaded = helpers.parse(
            [r.replace("|alpha|", "|beta|") for r in helpers.BASE], "abc"
        )
        db.observe(reloaded)
        other.observe(reloaded, db)
        assert (
            other.pause == prior
            and not other.failed
            and len(trace.read_text().splitlines()) == 1
        )
    finally:
        db.close()


@pytest.mark.parametrize(
    "case", ["reload", "unchanged", "manual_progress", "different", "clock"]
)
def test_explicit_suspension_only_credits_exact_resumption(monkeypatch, case):
    from civ_mcp.turns.store import Store

    db = Store(":memory:")
    ticks = [100.0]
    monkeypatch.setattr(pace, "time", SimpleNamespace(time=lambda: ticks[0]))
    try:
        p = pace.Pace(db.db, 3)
        s = helpers.state()
        db.observe(s)
        b = {"turn": 10, "id": "k", "ts": 100, "decisions": 0, "threats": 0}
        p.begin(s.scope, s.session, b)
        ticks[0] = 103.0
        pace.suspend(db.db, "k")
        with pytest.raises(ValueError):
            pace.suspend(db.db, "k")
        if case == "manual_progress":
            end = p.recover_previous(s.scope, s.session, 11, 500.0)
            assert end["severe_count"] == 1 and end["user_pause_ms"] == 0
            return
        if case == "clock":
            with pytest.raises(ValueError):
                p.begin(s.scope, s.session, {**b, "ts": 102})
            return
        if case == "reload":
            s = helpers.parse(
                [r.replace("|alpha|", "|beta|") for r in helpers.BASE], "abc"
            )
        if case == "different":
            s.fingerprint = "progressed"
        db.observe(s)
        assert p.begin(s.scope, s.session, {**b, "ts": 500}) == ("k", 100, 12000.0)
        end = {"turn": 10, "id": "k", "ts": 504, "wall_ms": 404000, "interrupted": True}
        p.finish(s.scope, end)
        if case == "different":
            assert end["user_pause_ms"] == 0 and end["severe_count"] == 1
        else:
            assert end["user_pause_ms"] == 397000 and end["active_ms"] == 7000
            assert (
                not end["maintenance_ms"] and not end["severe"] and not p.event(s.scope)
            )
    finally:
        db.close()


@pytest.mark.parametrize(
    "case", ["pending", "maintenance", "wrong", "future", "completed"]
)
def test_suspension_cannot_erase_a_hold_or_a_pending_write(monkeypatch, case):
    from civ_mcp.turns.store import Store

    db = Store(":memory:")
    try:
        p = pace.Pace(db.db, 3)
        s = helpers.state()
        db.observe(s)
        monkeypatch.setattr(pace, "time", SimpleNamespace(time=lambda: 102.0))
        b = {
            "turn": 10,
            "id": "k",
            "ts": 110 if case == "future" else 100,
            "decisions": 0,
            "threats": 0,
        }
        p.begin(s.scope, s.session, b)
        if case == "pending":
            db.begin(s, "pending", "sig")
        if case == "maintenance":
            for i in range(3):
                row(p, i, 61000, scope=s.scope, ts=1)
        if case == "completed":
            p.finish(
                s.scope,
                {
                    "turn": 10,
                    "id": "k",
                    "ts": 101,
                    "wall_ms": 1000,
                    "interrupted": False,
                },
            )
        with pytest.raises(ValueError):
            pace.suspend(db.db, "wrong" if case == "wrong" else "k")
        assert db.db.execute("SELECT count(*) FROM pace_breaks").fetchone()[0] == 0
        if case == "maintenance":
            assert p.event(s.scope) and p.strikes(s.scope) == 3
    finally:
        db.close()


def test_first_cli_stop_upgrades_a_saved_ledger_transactionally(
    tmp_path, monkeypatch, capsys
):
    import sys

    from civ_mcp.turns.store import Store

    path = tmp_path / "legacy.db"
    db = Store(path)
    try:
        s = helpers.state()
        db.observe(s)
        db.db.executescript(pace._SCHEMA)
        db.db.execute(
            "INSERT INTO pace_turns (scope,turn,session,trace,started,automatic,budget) VALUES(?,?,?,?,?,?,?)",
            (s.scope, s.turn, s.session, "trace-a", 100, 0, 60000),
        )
        db.db.commit()
        monkeypatch.setattr(pace, "time", SimpleNamespace(time=lambda: 105.0))
        with pytest.raises(ValueError):
            pace.suspend(db.db, "different-trace")
        assert not db.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='pace_breaks'"
        ).fetchone()
        monkeypatch.setattr(
            sys, "argv", ["pace", "--db", str(path), "--suspend", "trace-a"]
        )
        pace.main()
        assert json.loads(capsys.readouterr().out) == {"suspended": True}
        assert db.db.execute("SELECT started FROM pace_breaks").fetchone()[0] == 105.0
        ledger = pace.Pace(db.db, 3)
        ledger.begin(s.scope, s.session, {"turn": s.turn, "ts": 510})
        end = {
            "turn": s.turn,
            "ts": 513,
            "wall_ms": 413000,
            "id": "trace-a",
            "interrupted": True,
        }
        ledger.finish(s.scope, end)
        assert (
            end["user_pause_ms"] == 405000
            and end["active_ms"] == 8000
            and not end["severe"]
        )
    finally:
        db.close()
