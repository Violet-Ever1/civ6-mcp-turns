"""Event-loop, recovery and correctness tests without a game or model API."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from civ_mcp.turns import engine
from civ_mcp.turns.client import TurnClient
from civ_mcp.turns.engine import Turns
from civ_mcp.turns.events import critical
from civ_mcp.turns.orders import receipts, validate, verify
from civ_mcp.turns.plan import (
    Command,
    Plan,
    Task,
    complete_tasks,
    decide,
    queue_after,
    waves,
)
from civ_mcp.turns.state import digest, encode, pack_panels, parse, unpack_panels
from civ_mcp.turns.store import Store

BASE = [
    "game|alpha|CIVILIZATION_TEST|LEADER_TEST|123|0|10|4|2|true|false|true||40",
    "economy|110|3|7|5|20|0|0|0|1",
    "city|65536|北京|1|0|4|12|9|10|5|2|1|6|2|9|4|100|20|BUILDING_MONUMENT|6|1|0||0",
    "unit|65537|UNIT_BUILDER|1|0|2|2|100|100|3|0|0|0|FORMATION_CLASS_CIVILIAN|true|ACTIVITY_AWAKE",
    "resource|RESOURCE_HORSES|RESOURCECLASS_STRATEGIC|20|50|1|0",
    "research|TECH_THE_WHEEL|5|CIVIC_EARLY_EMPIRE|1",
    "tech|TECH_WRITING|50|0|true",
    "civic|CIVIC_STATE_WORKFORCE|70|0|false",
    "diplo|3|CIVILIZATION_ZULU|true|false|false|DIPLO_STATE_FRIENDLY",
    "status|true||false|false|false",
    "tile|1|1|0|TERRAIN_GRASS||||false|0|-1|false|false|1|false|2|0|0",
    "tile|2|2|0|TERRAIN_GRASS||RESOURCE_HORSES|IMPROVEMENT_PASTURE|true|0|-1|false|false|1|true|3|1|2",
    "map|abc|false|2",
]


def state():
    return parse(BASE, "abc")


def run(coro):
    return asyncio.run(coro)


def test_delta_visibility_and_reopen(tmp_path):
    path = tmp_path / "turn.db"
    store = Store(path)
    s = state()
    store.observe(s)
    view = store.map_view(s, "full", None)
    assert view["visible_count"] == 2
    assert store.map_view(s, "delta", view["cursor"])["tiles"] == []
    rows = BASE[:-3] + ["hidden|2", "map|def|true|1"]
    new = parse(rows, "def", s)
    store.observe(new)
    delta = store.map_view(new, "delta", view["cursor"])
    assert delta["hidden"] == [2] and not delta["tiles"]
    assert not new.at(2, 0)
    assert not store.map_view(new, "summary", None)["repairs"]
    store.close()
    store = Store(path)
    reloaded = parse(BASE[:-2] + ["map|new|false|1"], "new")
    store.observe(reloaded)
    assert reloaded.revision == new.revision
    assert store.map_view(reloaded, "delta", view["cursor"])["hidden"] == [2]
    assert store.map_view(reloaded, "delta", "other.1")["full"]
    store.close()


def test_snapshot_corruption_fails_closed():
    for rows in (
        BASE[1:],
        BASE + BASE[:1],
        BASE[:-1],
        BASE[:-2] + BASE[-1:],
        BASE + ["error|bad"],
        BASE + ["contact|63|23|UNIT_SCOUT|0|1|100|10|0|0|true"],
    ):
        with pytest.raises(ValueError):
            parse(rows, "abc")
    with pytest.raises(ValueError):
        parse(BASE, "other")
    with pytest.raises(ValueError):
        parse(BASE[:-3] + ["map|abc|true|0"], "abc")


def test_memory_queue_fork_and_replay(tmp_path):
    path = tmp_path / "x.db"
    s = state()
    db = Store(path)
    db.observe(s)
    plan = Plan(
        plan_id="one",
        memory={"goal": "科学胜利"},
        tasks=[Task(id="hold", action="skip", unit_id=65537)],
    )
    db.begin(s, "one", "sig")
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        db.begin(s, "another", "sig")
    db.finish(s, "one", {"ok": True}, plan.tasks, plan)
    db.close()
    db = Store(path)
    same = state()
    db.observe(same)
    assert same.snapshot_id == s.snapshot_id
    assert db.tasks(same.scope) == plan.tasks and db.memory(same.scope) == plan.memory
    assert db.result(s.scope, "one", "sig")["replayed"]
    with pytest.raises(ValueError):
        db.result(s.scope, "one", "wrong")
    rollback = state()
    rollback.game["turn"] -= 1
    assert db.observe(rollback)[0]["type"] == "new_timeline"
    assert not db.tasks(rollback.scope) and not db.memory(rollback.scope)
    assert db.memory(s.scope) == plan.memory
    db.close()


@pytest.mark.parametrize(
    "bad",
    [
        {"action": "run_lua", "item": "print(123)"},
        {"action": "move", "unit_id": 1, "x": 3},
        {"action": "move", "unit_id": True, "x": 1, "y": 0},
        {"action": "skip", "unit_id": "1"},
        {"action": "skip", "unit_id": 1, "y": 1, "x": 2},
        {"action": "skip", "unit_id": 1, "raw": "ignored"},
        {"action": "improve", "unit_id": 1, "item": "IMPROVEMENT_FARM');end--"},
        {"action": "production", "city_id": 1, "item": "DISTRICT_CAMPUS"},
        {"action": "research", "item": "CIVIC_STATE_WORKFORCE"},
        {"action": "civic", "item": "CIVIC_X\n"},
        {"action": "research", "item": "TECH_WRITING", "city_id": 1},
        {"action": "research", "item": "TECH_WRITING", "unit_id": 1},
        {"action": "move", "unit_id": 1, "x": -1, "y": 0},
    ],
)
def test_reject_bad_command(bad):
    with pytest.raises(ValidationError):
        Command(id="c", **bad)


def test_dependency_layers_and_queue_cycle():
    go = Command(id="go", action="move", unit_id=65537, x=2, y=0)
    fix = Command(id="fix", action="repair", unit_id=65537, depends_on=["go"])
    choose = Command(id="science", action="research", item="TECH_WRITING")
    assert waves([fix, go, choose]) == [[go, choose], [fix]]
    for bad in (
        [go, go],
        [fix],
        [go, fix.model_copy(update={"depends_on": []})],
        [go.model_copy(update={"depends_on": ["fix"]}), fix],
    ):
        with pytest.raises(ValueError):
            waves(bad)
    with pytest.raises(ValueError):
        queue_after(
            Plan(
                plan_id="cycle",
                tasks=[
                    Task(id="one", action="skip", unit_id=1, depends_on=["two"]),
                    Task(id="two", action="skip", unit_id=1, depends_on=["one"]),
                ],
            ),
            [],
            10,
        )
    with pytest.raises(ValueError):
        queue_after(
            Plan(
                plan_id="overdue",
                tasks=[Task(id="a", action="skip", unit_id=1, deadline=3)],
            ),
            [],
            10,
        )


def test_schedule_cannot_overwrite_choices_or_skip_unassigned_units():
    s = state()
    hold = Task(id="hold", action="skip", unit_id=65537)
    start = Task(id="science", action="research", item="TECH_WRITING")
    choose = Task(id="city", action="production", city_id=65536, item="UNIT_SCOUT")
    assert decide(s, [start, choose])[1] == [
        {"type": "unit_orders", "actor": "unit:65537"}
    ]
    assert decide(s, [hold, start, choose]) == ([hold], [])
    s.records["city"][0].update(building="", queue=0)
    s.records["research"]["tech"] = ""
    assert decide(s, [hold, start, choose]) == ([hold, start, choose], [])
    assert decide(s, [hold, start])[1][0]["type"] == "production_choice"
    assert decide(s, [hold, choose])[1][0]["type"] == "research_choice"
    assert (
        decide(s, [hold.model_copy(update={"deadline": 8})])[1][0]["type"]
        == "plan_invalid"
    )
    later = start.model_copy(update={"depends_on": ["hold"]})
    assert complete_tasks([hold, later], {"hold"}) == [start]


def test_order_receipts_are_not_confirmation():
    before = state()
    cmd = Command(id="go", action="move", unit_id=65537, x=2, y=0)
    dest = receipts([cmd], ["sent|go|2|0"])
    assert not verify(cmd, before, before, dest)
    after = copy.deepcopy(before)
    after.records["unit"][0]["x"] = 2
    assert verify(cmd, before, after, dest)
    after.game["turn"] += 1
    assert not verify(cmd, before, after, dest)
    with pytest.raises(ValueError):
        receipts([cmd], ["sent|different|2|0"])
    with pytest.raises(ValueError):
        receipts([cmd], [])
    assert validate(before, [cmd.model_copy(update={"x": 0})]) == "go:not_visible"
    assert (
        validate(before, [cmd.model_copy(update={"unit_id": 1})])
        == "go:unit_unavailable"
    )


@pytest.mark.parametrize(
    ("field", "change", "kind"),
    [
        ("game", {"outcome": "defeat"}, "game_over"),
        ("game", {"multiplayer": True}, "multiplayer_unsupported"),
        ("game", {"active": False}, "inactive_turn"),
        ("economy", {"governor_titles": 1}, "governor"),
        ("economy", {"gold": 0, "gold_per_turn": -3}, "deficit"),
        ("status", {"first": "UNKNOWN_100"}, "blocker"),
        ("status", {"congress": True}, "world_congress"),
        ("status", {"diplomacy": True}, "diplomacy"),
        ("diplo", {"war": True}, "war"),
        ("city", {"damage": 10}, "city_at_risk"),
        ("city", {"loyalty": 8, "loyalty_delta": -3}, "city_at_risk"),
    ],
)
def test_critical_interrupts(field, change, kind):
    s = state()
    assert not critical(s)
    rows = s.records[field]
    (rows[0] if isinstance(rows, list) else rows).update(change)
    assert critical(s)[0]["type"] == kind


class Sim:
    """Only models the asynchronous UI acceptance contract."""

    def __init__(self):
        self.s = state()
        self.commands = []
        self.is_connected = True
        self.mode = ""
        self.ends = 0

    @asynccontextmanager
    async def turn_channel(self, timing):
        self.timing = timing
        yield self

    async def read(self, ch, previous=None):
        s = copy.deepcopy(self.s)
        s.fingerprint = digest(s.records)
        return s

    async def request(self, code, timeout=6):
        self.timing.requests += 1
        if "local commands={" in code:
            rows = code.split("local commands={", 1)[1].split("\n", 1)[0]
            self.commands.append(rows)
            if self.mode == "disconnect":
                raise ConnectionError("disconnected")
            if self.mode == "illegal":
                return ["reject|go|no_path"]
            who = re.search(r'id="([^"]+)"', rows)[1]
            u = self.s.records["unit"][0]
            if 'action="move"' in rows:
                u.update(x=2, moves=1)
                if self.mode == "threat":
                    self.s.records["contact"].append(
                        {"hostile": True, "combat": 3, "ranged": 0, "bombard": 0}
                    )
                return [f"sent|{who}|2|0"]
            if 'action="repair"' in rows:
                self.s.tiles[2]["pillaged"] = False
                u.update(ready=False, moves=0)
            else:
                u.update(ready=False, activity="ACTIVITY_HOLD")
            return [f"sent|{who}||"]
        if "ACTION_ENDTURN" in code:
            self.ends += 1
            return [f"end|{self.s.turn}"]
        if self.mode == "diplomacy":
            return ["stop|diplomacy"]
        if self.mode == "poll_error":
            raise TimeoutError("tuner unavailable")
        self.s.game["turn"] += 1
        self.s.records["unit"][0].update(ready=True, activity="ACTIVITY_AWAKE", moves=2)
        if self.s.turn == 13:
            self.s.records["diplo"][0]["war"] = True
        return [f"active|{self.s.turn}"]


@pytest.fixture
def sim(monkeypatch):
    game = Sim()
    monkeypatch.setattr(engine, "read_state", game.read)
    db = Store(":memory:")
    yield game, Turns(game, db)
    db.close()


def execute(api, plan, snapshot):
    return run(
        api.call("execute_turn_plan", plan=plan, snapshot_id=snapshot["snapshot_id"])
    )


def advance(api, snapshot, token="advance", limit=5):
    return run(
        api.call(
            "advance_until_event",
            request_id=token,
            snapshot_id=snapshot["snapshot_id"],
            max_turns=limit,
        )
    )


def repair_plan():
    return Plan(
        plan_id="repair",
        commands=[
            Command(id="fix", action="repair", unit_id=65537, depends_on=["go"]),
            Command(id="go", action="move", unit_id=65537, x=2, y=0),
        ],
    )


def test_plan_runs_once(sim):
    game, api = sim
    snap = run(api.call("get_turn_snapshot"))
    result = execute(api, repair_plan(), snap)
    assert result["ok"] and [v["id"] for v in result["results"]] == ["go", "fix"]
    assert execute(api, repair_plan(), snap)["replayed"]
    assert len(game.commands) == 2
    stale = execute(api, Plan(plan_id="other", memory={"goal": "x"}), snap)
    assert stale["error"] == "stale_snapshot"


@pytest.mark.parametrize("mode", ["illegal", "threat"])
def test_no_dependent_after_failure_or_discovery(sim, mode):
    game, api = sim
    game.mode = mode
    result = execute(api, repair_plan(), run(api.call("get_turn_snapshot")))
    assert not result["ok"] and result["needs_replan"]
    assert "fix" in result["not_run"] and len(game.commands) == 1


def test_disconnect_fences_subsequent_writes(sim):
    game, api = sim
    game.mode = "disconnect"
    snap = run(api.call("get_turn_snapshot"))
    result = execute(api, repair_plan(), snap)
    assert result["pending"]["request_id"] == "repair"
    assert not execute(api, repair_plan(), snap)["ok"]
    assert not advance(api, snap)["ok"]
    assert len(game.commands) == 1
    snap = run(api.call("get_turn_snapshot"))
    acknowledged = execute(api, Plan(plan_id="replan", acknowledge="repair"), snap)
    assert acknowledged["ok"] and not api.store.pending(api.state.scope)


def test_disconnect_on_second_wave_preserves_confirmed_prefix(sim, monkeypatch):
    game, api = sim
    original = game.request

    async def disconnect_after_move(code, **kwargs):
        if 'action="repair"' in code:
            game.mode = "disconnect"
        return await original(code, **kwargs)

    monkeypatch.setattr(game, "request", disconnect_after_move)
    snap = run(api.call("get_turn_snapshot"))
    failed = execute(api, repair_plan(), snap)
    assert not failed["ok"]
    pending = run(api.call("get_turn_snapshot"))["pending"]
    assert [r["id"] for r in pending["verified"]] == ["go"]
    assert pending["verified"][0]["arrived_at"] == [2, 0]
    assert [r["id"] for r in pending["unconfirmed"]] == ["fix"]
    assert len(game.commands) == 2


def test_three_turn_hold_interrupts_at_war(sim):
    game, api = sim
    snap = run(api.call("get_turn_snapshot"))
    plan = Plan(
        plan_id="watch",
        tasks=[Task(id="guard", action="skip", unit_id=65537, repeat_until=15)],
    )
    start = execute(api, plan, snap)
    r = advance(api, start)
    assert r["ok"] and r["advanced"] == 3 and r["needs_replan"]
    assert r["events"] == [{"type": "war", "players": [3]}]
    assert game.ends == len(game.commands) == 3
    assert advance(api, start)["replayed"]
    assert game.ends == 3


def test_no_implicit_skip_and_no_resend(sim):
    game, api = sim
    snap = run(api.call("get_turn_snapshot"))
    result = advance(api, snap)
    assert result["advanced"] == 0 and result["events"][0]["type"] == "unit_orders"
    assert game.ends == 0 and not game.commands
    game.mode = "poll_error"
    r = execute(api, repair_plan(), snap)
    assert not advance(api, r, "advance2")["ok"]
    assert not advance(api, r, "advance3")["ok"]
    assert game.ends == 1


def test_waits_for_local_turn_data_without_committing_incomplete_reads(
    sim, monkeypatch
):
    game, api = sim
    game.s.records["unit"][0]["ready"] = False
    snap = run(api.call("get_turn_snapshot"))
    observations = []
    observe = api.store.observe

    def audit(s):
        observations.append((s.turn, s.records["economy"]["governor_titles"]))
        return observe(s)

    monkeypatch.setattr(api.store, "observe", audit)
    seq = []

    async def lagged(ch, previous=None):
        if game.s.turn == 11:
            seq.append(11)
            game.s.records["status"]["first"] = "ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT"
            if len(seq) >= 3:
                game.s.records["economy"]["governor_titles"] = 1
                game.s.tiles[2]["pillaged"] = False
        return await game.read(ch, previous)

    monkeypatch.setattr(engine, "read_state", lagged)
    result = advance(api, snap)
    assert result["ok"] and result["advanced"] == 1
    assert "governor" in [e["type"] for e in result["events"]]
    assert observations == [(10, 0), (11, 1)] and len(seq) == 4
    assert result["metrics"]["settlement_ms"] >= 360
    delta = api.store.map_view(api.state, "delta", snap["map"]["cursor"])
    assert len(delta["tiles"]) == 1 and not delta["tiles"][0]["pillaged"]


def test_interrupted_settlement_does_not_reissue_or_count_the_turn(sim):
    game, api = sim
    game.s.records["unit"][0]["ready"] = False
    game.mode = "diplomacy"
    snap = run(api.call("get_turn_snapshot"))
    result = advance(api, snap)
    assert result["events"] == [{"type": "diplomacy", "during_settlement": True}]
    assert result["needs_replan"] and result["advanced"] == 0 and game.ends == 1
    assert result["metrics"]["settled_turns"] == 0
    assert advance(api, snap)["replayed"] and game.ends == 1


def test_review_is_tied_to_one_finished_turn_and_cannot_clear_blockers(sim):
    game, api = sim
    game.s.records["diplo"][0]["war"] = True
    game.s.records["unit"][0]["ready"] = False
    snap = run(api.call("get_turn_snapshot"))
    token = snap["review_token"]
    assert token and advance(api, snap)["advanced"] == 0
    for key, n, risk in (("too-many", 2, token), ("bad-token", 1, "other")):
        refused = run(
            api.call(
                "advance_until_event",
                snapshot_id=snap["snapshot_id"],
                request_id=key,
                max_turns=n,
                reviewed_risk=risk,
            )
        )
        assert not refused["ok"] and not game.ends
    r = run(
        api.call(
            "advance_until_event",
            snapshot_id=snap["snapshot_id"],
            request_id="confirmed",
            max_turns=1,
            reviewed_risk=token,
        )
    )
    assert r["ok"] and r["advanced"] == 1 and r["needs_replan"] and game.ends == 1
    assert not any(game.commands)
    game.s.records["status"]["first"] = "ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT"
    fresh = run(api.call("get_turn_snapshot"))
    assert not fresh["review_token"]
    assert not run(
        api.call(
            "advance_until_event",
            snapshot_id=fresh["snapshot_id"],
            request_id="stale",
            max_turns=1,
            reviewed_risk=token,
        )
    )["ok"]
    assert game.ends == 1


@pytest.mark.parametrize("also_hostile", [False, True])
def test_review_of_visible_sighting_never_dismisses_or_auto_advances(sim, also_hostile):
    game, api = sim
    game.s.records["unit"][0]["ready"] = False
    notice = {
        "type": "NOTIFICATION_BARBARIANS_SIGHTED",
        "blocking": "",
        "turn": 10,
        "message": "sighting",
    }
    game.s.records["notice"].append(notice)
    if also_hostile:
        game.s.records["diplo"][0]["war"] = True
    snap = run(api.call("get_turn_snapshot"))
    assert snap["needs_replan"] and snap["review_token"]
    assert advance(api, snap)["advanced"] == 0 and not game.ends
    result = run(
        api.call(
            "advance_until_event",
            snapshot_id=snap["snapshot_id"],
            request_id="read-sighting",
            max_turns=1,
            reviewed_risk=snap["review_token"],
        )
    )
    assert result["advanced"] == 1 and game.ends == 1
    assert game.s.records["notice"] == [notice] and not game.commands


@pytest.mark.parametrize(
    "reason,blocker",
    [
        ("NOTIFICATION_BARBARIANS_SIGHTED", "ENDTURN_BLOCKING_PRODUCTION"),
        ("NOTIFICATION_BARBARIANS_SIGHTED_OTHER", ""),
        ("NOTIFICATION_UNIT_PROMOTION_AVAILABLE", ""),
        ("NOTIFICATION_CHOOSE_PANTHEON", ""),
    ],
)
def test_review_forbids_unfinished_or_unrecognized_decisions(sim, reason, blocker):
    game, api = sim
    game.s.records["unit"][0]["ready"] = False
    game.s.records["diplo"][0]["war"] = True
    game.s.records["notice"].append(
        {"type": reason, "blocking": blocker, "turn": 10, "message": "alert"}
    )
    snap = run(api.call("get_turn_snapshot"))
    assert not snap["review_token"] and not engine.reviewable(api.state)
    assert snap["needs_replan"] and not game.ends


def test_cold_reader_reload_recovers_without_sending_orders():
    from civ_mcp.turns.state import read_state

    sent = []

    class Cold:
        async def request(self, body):
            sent.append(body)
            if "emit('cache_miss')" in body:
                return ["cache_miss"]
            nonce = re.search(r'readSnapshot\(emit,"([a-f0-9]+)",""\)', body)[1]
            return [*BASE[:-1], f"map|{nonce}|false|2"]

    s = run(read_state(Cold(), state()))
    assert len(sent) == 2 and s.turn == 10
    assert all("RequestOperation" not in part for part in sent)


def test_client_measures_real_boundary_and_preserves_missing_times(tmp_path):
    class Session:
        async def call_tool(self, tool, args):
            return SimpleNamespace(
                is_error=False,
                structured_content={
                    "turn": 10,
                    "metrics": {"trace": "a", "server_ms": 0, "model_ms": None},
                },
            )

    p = tmp_path / "spans.jsonl"
    client = TurnClient(Session(), p)
    run(client.call("snapshot"))
    run(client.infer(asyncio.sleep(0.002)))
    run(client.call("plan"))
    rows = list(map(json.loads, p.read_text(encoding="utf8").splitlines()))
    assert rows[0]["model_ms"] is None
    assert rows[1]["model_ms"] > 0 and rows[1]["mcp_ms"] >= 0


def test_client_only_invokes_model_on_decisions_across_batch_boundaries(sim):
    game, api = sim

    class Session:
        async def call_tool(self, tool, args):
            if "plan" in args:
                args["plan"] = Plan.model_validate(args["plan"])
            body = await api.call(tool, **args)
            return SimpleNamespace(is_error=False, structured_content=body)

    asked = []

    async def planner(snapshot):
        asked.append((snapshot["turn"], snapshot["events"][0]["type"]))
        if snapshot["turn"] == 10:
            return {
                "plan_id": "orders",
                "tasks": [
                    {
                        "id": "hold",
                        "unit_id": 65537,
                        "action": "skip",
                        "repeat_until": 18,
                    }
                ],
            }
        return None

    client = TurnClient(Session())
    result = run(client.play(planner, 10, batch=2))
    assert game.ends == 3 and result["turn"] == 13
    assert asked == [(10, "unit_orders"), (13, "war")]
    assert [r["tool"] for r in client.samples].count("get_turn_snapshot") == 1
    assert sum(r["settled_turns"] for r in client.samples) == 3
    assert [r["tool"] for r in client.samples if r["model_ms"] is not None] == [
        "execute_turn_plan",
        "planner",
    ]


def test_lossless_panels_preserve_safety_fields_and_column_alignment(sim):
    game, api = sim
    game.s.records["diplo"][0]["war"] = True
    u = game.s.records["unit"][0]
    other = dict(reversed(list(u.items())))
    other.update(id=123, hp=72, x=2, ready=False)
    game.s.records["unit"].append(other)
    plain = run(api.call("get_turn_snapshot", map_mode="full"))
    packed = run(api.call("get_turn_snapshot", map_mode="full", tabular=True))
    plain.pop("metrics")
    packed.pop("metrics")
    assert packed["events"] == plain["events"] and plain["events"][0]["type"] == "war"
    assert packed["map"]["tiles"]["columns"][0] == "index"
    assert packed["units"]["rows"][1][packed["units"]["columns"].index("hp")] == 72
    assert len(encode(packed)) < len(encode(plain))
    assert encode(unpack_panels(json.loads(encode(packed)))) == encode(plain)
    assert pack_panels(packed) == packed and unpack_panels(plain) == plain
    assert isinstance(game.s.records["unit"], list)


def test_panel_encoding_never_rewrites_notes_or_sparse_records():
    mixed = {
        "cities": [{"id": 1, "damage": 0}, {"id": 2, "name": "边界城"}],
        "memory": {"cities": [{"id": 1}, {"id": 2}]},
        "pending": {"unconfirmed": [{"id": 1}, {"id": 2}]},
        "map": {"tiles": [], "hidden": [3]},
        "events": [{"type": "war"}, {"type": "first_contact"}],
    }
    assert pack_panels(mixed) == mixed


@pytest.mark.parametrize(
    ("columns", "rows"), [(["x", "x"], [[1, 2]]), (["x"], [[1, 2]]), ([], [[]])]
)
def test_panel_decoder_rejects_inconsistent_tables(columns, rows):
    with pytest.raises(ValueError):
        unpack_panels({"cities": {"columns": columns, "rows": rows}})


def test_inline_snapshot_excludes_only_this_request_and_cannot_authorize_stale_order(
    sim,
):
    game, api = sim
    original = run(api.call("get_turn_snapshot"))
    args = {
        "request_id": "stop-for-orders",
        "snapshot_id": original["snapshot_id"],
        "decision_snapshot": True,
    }
    response = run(api.call("advance_until_event", **args))
    inline = response["snapshot"]
    assert response["advanced"] == 0 and game.ends == 0
    assert inline["ok"] and inline["pending"] is None and inline["needs_replan"]
    assert {k: original[k] for k in inline} == inline
    replay = run(api.call("advance_until_event", **args))
    assert replay["replayed"] and replay["snapshot"] == inline
    args["decision_snapshot"] = False
    assert not run(api.call("advance_until_event", **args))["ok"]
    game.s.records["unit"][0]["hp"] = 60
    plan = Plan(
        plan_id="old", commands=[Command(id="hold", action="skip", unit_id=65537)]
    )
    assert execute(api, plan, inline)["error"] == "stale_snapshot"
    assert not game.commands


def test_inline_decision_cannot_leak_on_failed_journal_commit(sim, monkeypatch):
    _, api = sim
    original = run(api.call("get_turn_snapshot"))

    def fail(*args):
        raise sqlite3.OperationalError("test failed commit")

    monkeypatch.setattr(api.store, "finish", fail)
    response = run(
        api.call(
            "advance_until_event",
            snapshot_id=original["snapshot_id"],
            request_id="interrupted",
            decision_snapshot=True,
        )
    )
    assert not response["ok"] and "snapshot" not in response
    assert response["pending"]["request_id"] == "interrupted"
    assert run(api.call("get_turn_snapshot"))["pending"] == response["pending"]


def test_full_map_planner_always_gets_a_fresh_read_on_events(sim):
    _, api = sim
    calls = []

    class Session:
        async def call_tool(self, tool, args):
            calls.append(tool)
            if "plan" in args:
                args["plan"] = Plan.model_validate(args["plan"])
            return SimpleNamespace(
                is_error=False, structured_content=await api.call(tool, **args)
            )

    async def planner(s):
        assert "columns" in s["map"]["tiles"]
        if s["turn"] == 10:
            return {
                "plan_id": "hold",
                "commands": [{"id": "a", "unit_id": 65537, "action": "skip"}],
            }
        return None

    result = run(TurnClient(Session()).play(planner, 4, tabular=True, map_mode="full"))
    assert calls == [
        "get_turn_snapshot",
        "execute_turn_plan",
        "advance_until_event",
        "get_turn_snapshot",
    ]
    assert result["turn"] == 11 and len(result["map"]["tiles"]) == 2
