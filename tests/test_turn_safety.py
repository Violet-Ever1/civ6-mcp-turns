"""Offline regressions for event boundaries, recovery and model telemetry."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
import test_fast_turns as helpers
from lupa import lua51

from civ_mcp.turns import engine
from civ_mcp.turns.client import TurnClient
from civ_mcp.turns.plan import Command, Plan, Task, waves
from civ_mcp.turns.state import snapshot_chunks
from civ_mcp.turns.wire import frame

# Share the in-memory SQLite store and async UI simulator with the turn tests.
sim = helpers.sim


def snapshot(api, **options):
    return helpers.run(api.call("get_turn_snapshot", **options))


def test_replacing_a_hostile_with_another_stops_dependent_actions(sim, monkeypatch):
    game, api = sim
    # Keep both possible hostile positions visible and clear of the builder.
    for x in (0, 3):
        game.s.tiles[x] = {**game.s.tiles[1], "index": x, "x": x}
    game.s.records["map"]["count"] = len(game.s.tiles)
    scout = {
        "owner": 63,
        "id": 77,
        "type": "UNIT_SCOUT",
        "x": 0,
        "y": 0,
        "hp": 100,
        "hostile": True,
        "combat": 10,
        "ranged": 0,
        "bombard": 0,
    }
    game.s.records["contact"] = [scout]
    request = game.request

    async def swap_contact(code, **kwargs):
        reply = await request(code, **kwargs)
        if 'action="move"' in code:
            game.s.records["contact"] = [
                {**scout, "id": 78, "type": "UNIT_ARCHER", "x": 3, "ranged": 25}
            ]
        return reply

    monkeypatch.setattr(game, "request", swap_contact)
    before = snapshot(api)
    result = helpers.execute(api, helpers.repair_plan(), before)
    assert len(before["threats"]) == len(snapshot(api)["threats"]) == 1
    assert not result["ok"] and result["needs_replan"]
    assert [r["id"] for r in result["results"] if r["verified"]] == ["go"]
    assert "fix" in result["not_run"] and len(game.commands) == 1
    assert game.s.tiles[2]["pillaged"]


def test_an_unrelated_dependency_cannot_order_two_commands_for_one_actor():
    go = Command(id="go", action="move", unit_id=65537, x=2, y=0)
    science = Command(id="science", action="research", item="TECH_WRITING")
    fix = Command(id="fix", action="repair", unit_id=65537, depends_on=["science"])
    # These commands fall in different layers but have no graph path from go to fix.
    with pytest.raises(ValueError):
        waves([go, science, fix])
    after_move = science.model_copy(update={"depends_on": ["go"]})
    assert waves([fix, after_move, go]) == [[go], [after_move], [fix]]


def test_uncertain_write_requires_a_new_snapshot_for_acknowledgement(sim):
    game, api = sim
    initial = snapshot(api)
    game.mode = "disconnect"
    failure = helpers.execute(api, helpers.repair_plan(), initial)
    assert failure["pending"]["request_id"] == "repair"
    game.mode = ""
    stale = Plan(plan_id="stale", acknowledge="repair")
    assert not helpers.execute(api, stale, initial)["ok"]
    current = snapshot(api)
    assert current["state_hash"] == initial["state_hash"]
    assert current["snapshot_id"] != initial["snapshot_id"]
    assert current["pending"]["request_id"] == "repair"
    reconciled = Plan(plan_id="reviewed", acknowledge="repair")
    assert helpers.execute(api, reconciled, current)["ok"]
    assert snapshot(api)["pending"] is None and len(game.commands) == 1


@pytest.mark.parametrize("charges", [1, 2])
def test_only_last_charge_consumption_is_an_expected_builder_loss(
    sim, monkeypatch, charges
):
    game, api = sim
    game.s.records["unit"][0]["charges"] = charges
    request = game.request

    async def complete_improvement(code, **kwargs):
        reply = await request(code, **kwargs)
        if 'action="improve"' in code:
            game.s.tiles[1]["improvement"] = "IMPROVEMENT_FARM"
            game.s.records["unit"].clear()
        return reply

    monkeypatch.setattr(game, "request", complete_improvement)
    plan = Plan(
        plan_id="farm",
        commands=[
            Command(
                id="build",
                action="improve",
                unit_id=65537,
                x=1,
                y=0,
                item="IMPROVEMENT_FARM",
            )
        ],
        memory={"last_build": "farm"},
    )
    result = helpers.execute(api, plan, snapshot(api))
    loss = any(event["type"] == "unit_lost" for event in result["events"])
    if charges == 1:
        assert result["ok"] and result["results"][0]["verified"]
        assert not loss and snapshot(api)["memory"] == plan.memory
    else:
        assert loss and result["needs_replan"]


def test_damage_survives_reads_and_rejected_plans_until_reviewed(sim):
    game, api = sim
    unit = game.s.records["unit"][0]
    unit["ready"] = False
    snapshot(api)
    unit["hp"] -= 10
    damage = {"type": "damage", "unit_id": unit["id"], "loss": 10}
    for mode in ("summary", "full", "summary"):
        current = snapshot(api, map_mode=mode)
        assert current["events"].count(damage) == 1 and current["needs_replan"]
    blocked = helpers.advance(api, current)
    assert blocked["advanced"] == 0 and damage in blocked["events"]
    invalid = Plan(
        plan_id="missing", commands=[Command(id="skip", action="skip", unit_id=99999)]
    )
    assert not helpers.execute(api, invalid, snapshot(api))["ok"]
    current = snapshot(api)
    assert damage in current["events"]
    reviewed = Plan(plan_id="protect", memory={"priority": "recover the injured unit"})
    assert helpers.execute(api, reviewed, current)["ok"]
    assert damage not in snapshot(api)["events"]
    assert game.ends == 0 and not game.commands


def test_execute_reports_the_uncovered_decision(sim):
    game, api = sim
    plan = Plan(plan_id="strategy", memory={"goal": "culture"})
    result = helpers.execute(api, plan, snapshot(api))
    assert result["ok"] and result["needs_replan"]
    assert {"type": "unit_orders", "actor": "unit:65537"} in result["events"]
    assert not game.commands


def test_review_is_unavailable_with_scheduled_actions_still_due(sim):
    game, api = sim
    game.s.records["diplo"][0]["war"] = True
    guard = Task(id="guard", action="skip", unit_id=65537)
    plan = Plan(plan_id="schedule", tasks=[guard])
    assert helpers.execute(api, plan, snapshot(api))["ok"]
    status = snapshot(api)
    assert status["needs_replan"] and status["review_token"] is None
    result = helpers.advance(api, status)
    assert any(e["type"] == "war" for e in result["events"])
    assert not game.commands and game.ends == 0


def test_full_audit_is_independent_of_the_previous_map_ticket(sim, monkeypatch):
    game, api = sim
    bases = []

    async def track_read(ch, previous=None):
        bases.append(previous)
        return await game.read(ch, previous)

    monkeypatch.setattr(engine, "read_state", track_read)
    initial = snapshot(api)
    audit = snapshot(api, map_mode="full")
    assert audit["map"]["full"] and audit["state_hash"] == initial["state_hash"]
    assert bases == [None, None]


@pytest.mark.parametrize("mode", ["cinematic", "report"])
def test_cold_reader_refuses_temporary_visibility_without_lua_error(mode):
    # Cold connection: there is no _CivMcpFast table to populate yet.
    setup = """
    local log={}
    function print(x) table.insert(log,x) end
    local function zero() return 0 end
    local function no() return false end
    local function forbidden() error("plot read during a cinematic") end
    Game={GetLocalPlayer=zero,GetCurrentGameTurn=zero}
    GameConfiguration={IsAnyMultiplayer=no}
    PlayersVisibility={[0]={IsVisible=forbidden}}
    Players={[0]={GetTechs=no,GetCulture=no,GetResources=no,GetDiplomacy=no}}
    Map={GetGridSize=function() return 2,2 end, GetPlot=forbidden}
    UI={GetInterfaceMode=zero}
    InterfaceModeTypes={CINEMATIC=0}
    ContextPtr={LookUpControl=function(self,path)
        if path=="/InGame/NaturalDisasterPopup" then return {IsHidden=no} end
    end}
    """
    if mode == "report":
        setup += "InterfaceModeTypes.CINEMATIC=1\n"
    else:
        setup += "ContextPtr.LookUpControl=no\n"
    request = frame(snapshot_chunks("abc")[0], "test:")
    lines = lua51.LuaRuntime().execute(
        setup + request + "\nreturn table.concat(log,'\\n')"
    )
    assert lines.splitlines() == ["test:1:cinematic", "test:end:1:-1"]


def test_declining_planner_writes_a_separate_inference_sample(sim, tmp_path):
    game, api = sim

    class Session:
        async def call_tool(self, tool, args):
            assert tool == "get_turn_snapshot"
            return SimpleNamespace(
                is_error=False, structured_content=await api.call(tool, **args)
            )

    async def decline(current):
        assert current["needs_replan"]
        await asyncio.sleep(0.002)

    path = tmp_path / "measurements.jsonl"
    client = TurnClient(Session(), path)
    result = helpers.run(client.play(decline, max_turns=1))
    assert result["turn"] == 10 and game.ends == 0
    samples = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(samples) == 2 and samples[0]["model_ms"] is None
    assert samples[1]["tool"] != "get_turn_snapshot" and samples[1]["model_ms"] > 0
    assert samples[1].get("mcp_rtt_ms") in (None, 0)
    helpers.run(client.call("get_turn_snapshot"))
    assert client.samples[-1]["model_ms"] is None
