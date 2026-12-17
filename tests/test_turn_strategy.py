"""The strategy compiler runs against offline snapshots and the real SQLite queue."""

from copy import deepcopy

import pytest
import test_fast_turns as helpers

from civ_mcp.turns.plan import Plan, Task
from civ_mcp.turns.state import pack_panels
from civ_mcp.turns.strategy import (
    compile_strategy,
    decline_reserve_offer,
    routine_reply,
)

sim = helpers.sim

GUARD = {"unit_id": 65537, "x": 1, "y": 0, "until": 12}
BUILDS = {65536: ["BUILDING_GRANARY", "UNIT_ARCHER"]}
PRODUCTION = {
    "city_id": 65536,
    "items": ["BUILDING_MONUMENT", "BUILDING_GRANARY", "UNIT_ARCHER"],
}


def brief(**overrides):
    return {
        "id": "growth",
        "approved": True,
        "until": 14,
        "goal": "Protect the capital",
        "guards": [GUARD],
        **overrides,
    }


def read(api):
    return helpers.run(api.call("get_turn_snapshot"))


@pytest.fixture
def start(sim):
    game, api = sim
    game.s.records["unit"][0].update(type="UNIT_ARCHER", combat=15, ranged=25)
    return read(api)


def rejected(result, reason):
    assert result["status"] in {"review", "expired"}
    assert (
        result["needs_review"] and not result["max_advance"] and result["plan"] is None
    )
    assert result["review"][0]["reason"] == reason, result
    return result["review"][0]


def test_submission_is_pure_deterministic_and_persisted_once(start, sim):
    game, api = sim
    spec = brief(
        production=[PRODUCTION],
        research=["TECH_THE_WHEEL", "TECH_WRITING"],
        civics=["CIVIC_EARLY_EMPIRE", "CIVIC_STATE_WORKFORCE"],
    )
    baseline = deepcopy((start, spec, BUILDS))
    out = compile_strategy(start, spec, available_builds=BUILDS)
    assert out == compile_strategy(pack_panels(start), spec, available_builds=BUILDS)
    assert baseline == (start, spec, BUILDS)
    assert (
        out["status"] == "ready" and out["max_advance"] == 5 and not out["needs_review"]
    )
    plan = Plan.model_validate(out["plan"])
    assert not plan.commands and not plan.cancel and not plan.acknowledge
    assert [t.item for t in plan.tasks] == [
        "BUILDING_GRANARY",
        "UNIT_ARCHER",
        "TECH_WRITING",
        "CIVIC_STATE_WORKFORCE",
        None,
    ]
    assert all(not t.replace and t.deadline <= 14 for t in plan.tasks)
    guard = plan.tasks[-1]
    assert (
        guard.action,
        guard.guard_x,
        guard.guard_y,
        guard.repeat_until,
        guard.deadline,
    ) == ("skip", 1, 0, 12, 12)
    assert helpers.execute(api, plan, start)["ok"]
    assert helpers.execute(api, plan, start)["replayed"]
    latest = read(api)
    assert (
        api.store.tasks(api.state.scope) == plan.tasks
        and latest["memory"] == plan.memory
    )
    again = compile_strategy(latest, spec)
    assert again["status"] == "waiting" and again["plan"] is None
    rejected(compile_strategy(latest, {**spec, "until": 16}), "strategy_id_reused")
    latest["tasks"].pop()
    rejected(compile_strategy(latest, spec), "queue_changed")
    assert not game.ends and not game.commands


def test_guard_stops_if_displaced_after_submission(start, sim):
    game, api = sim
    out = compile_strategy(start, brief())
    helpers.execute(api, Plan.model_validate(out["plan"]), start)
    game.s.records["unit"][0]["x"] = 2
    now = read(api)
    assert "guard_displaced" in str(now["events"])
    stopped = helpers.advance(api, now)
    assert stopped["advanced"] == 0 and not game.ends and not game.commands
    rejected(compile_strategy(now, brief()), "event")


def test_guard_is_not_repeated_past_authorized_turn(start, sim):
    game, api = sim
    spec = brief(until=10, guards=[{**GUARD, "until": 10}])
    out = compile_strategy(start, spec)
    assert out["max_advance"] == 1
    result = helpers.execute(api, Plan.model_validate(out["plan"]), start)
    played = helpers.advance(api, result, limit=out["max_advance"])
    assert played["advanced"] == 1 and len(game.commands) == 1 and game.ends == 1
    assert not api.store.tasks(api.state.scope)
    expired = compile_strategy(read(api), spec)
    assert expired["status"] == "expired"
    rejected(expired, "expired")


def test_mismatched_guard_returns_expected_and_actual_without_moving(start):
    moved = brief(guards=[{**GUARD, "x": 2}])
    diff = rejected(compile_strategy(start, moved), "guard_displaced")
    assert diff == {
        "actor": "unit:65537",
        "reason": "guard_displaced",
        "expected": [2, 0],
        "actual": [1, 0],
    }
    start["units"][0].update(combat=0, ranged=0, type="UNIT_BUILDER")
    rejected(compile_strategy(start, brief()), "guard_unavailable")


def test_city_alternative_is_explicit_idle_only_and_pinned(start, sim):
    game, api = sim
    game.s.records["city"][0].update(queue=0, building="")
    now = read(api)
    order = {"city_id": 65536, "items": ["UNIT_SCOUT"]}
    rejected(compile_strategy(now, brief(production=[order])), "build_options_required")
    rejected(
        compile_strategy(now, brief(production=[order]), available_builds=BUILDS),
        "production_unavailable",
    )
    spec = brief(production=[{**order, "if_unavailable": "UNIT_ARCHER"}])
    out = compile_strategy(now, spec, available_builds=BUILDS)
    plan = Plan.model_validate(out["plan"])
    assert out["alternatives"] == [65536] and plan.tasks[0].item == "UNIT_ARCHER"
    assert helpers.execute(api, plan, now)["ok"]
    restored = compile_strategy(
        read(api), spec, available_builds={65536: ["UNIT_SCOUT", "UNIT_ARCHER"]}
    )
    assert restored["plan"] is None and restored["alternatives"] == [65536]
    rejected(
        compile_strategy(read(api), spec, available_builds={65536: ["UNIT_SCOUT"]}),
        "production_unavailable",
    )
    rejected(
        compile_strategy(start, spec, available_builds=BUILDS), "unexpected_current"
    )


def test_active_sequence_advances_without_recreating_finished_prefix(start, sim):
    game, api = sim
    spec = brief(production=[PRODUCTION])
    out = compile_strategy(start, spec, available_builds=BUILDS)
    helpers.execute(api, Plan.model_validate(out["plan"]), start)
    s = read(api)
    s["tasks"].pop(0)
    s["cities"][0]["building"] = "BUILDING_GRANARY"
    assert compile_strategy(s, spec)["status"] == "waiting"
    s["cities"][0]["building"] = "UNIT_SETTLER"
    rejected(compile_strategy(s, spec), "unexpected_current")
    assert not game.commands


def test_conditional_target_reached_never_cancels_pending_work(start, sim):
    _, api = sim
    spec = brief(target={"metric": "population", "at_least": 5})
    out = compile_strategy(start, spec)
    assert out["max_advance"] == 1 and out["progress"]["actual"] == 4
    helpers.execute(api, Plan.model_validate(out["plan"]), start)
    current = read(api)
    current["cities"][0]["population"] = 5
    rejected(compile_strategy(current, spec), "target_met_with_pending_tasks")
    current["tasks"] = []
    complete = compile_strategy(current, spec)
    assert complete["status"] == "complete" and complete["progress"]["met"]
    assert not complete["plan"] and not complete["max_advance"]
    assert (
        compile_strategy(start, brief(target={"metric": "cities", "at_least": 1}))[
            "status"
        ]
        == "complete"
    )


def test_preserve_foreign_sqlite_tasks_and_notes(start, sim):
    _, api = sim
    external = Task(id="external", action="research", item="TECH_WRITING")
    original = Plan(plan_id="manual", tasks=[external], memory={"goal": "other goal"})
    assert helpers.execute(api, original, start)["ok"]
    s = read(api)
    rejected(
        compile_strategy(s, brief(research=["TECH_THE_WHEEL", "TECH_WRITING"])),
        "actor_reserved",
    )
    out = compile_strategy(s, brief())
    plan = Plan.model_validate(out["plan"])
    assert len(plan.tasks) == 1 and plan.tasks[0].action == "skip"
    assert helpers.execute(api, plan, s)["ok"]
    assert api.store.tasks(api.state.scope) == [external, *plan.tasks]
    assert read(api)["memory"]["goal"] == "other goal"


def test_existing_tasks_count_toward_capacity(start):
    start["tasks"] = [
        {"id": f"e{i}", "action": "production", "city_id": 65536, "item": "UNIT_ARCHER"}
        for i in range(128)
    ]
    rejected(compile_strategy(start, brief()), "queue_capacity")
    start["tasks"].pop()
    assert compile_strategy(start, brief())["status"] == "ready"


@pytest.mark.parametrize(
    "reason,overrides",
    [
        ("approval_required", {"approved": False}),
        ("invalid_input", {"approved": 1}),
        ("invalid_input", {"reviewed_risk": "forbidden"}),
        ("invalid_input", {"guards": [{**GUARD, "x": False}]}),
        ("guard_deadline", {"guards": [{**GUARD, "until": 15}]}),
        ("guard_deadline", {"guards": [{**GUARD, "until": 9}]}),
        ("duplicate_actor", {"guards": [GUARD, GUARD]}),
        ("unresolved_decisions", {"guards": [], "research": ["TECH_THE_WHEEL"]}),
        ("unexpected_current", {"research": ["TECH_WRITING"]}),
        ("missing_actor", {"production": [{**PRODUCTION, "city_id": 13}]}),
        (
            "manual_production",
            {"production": [{**PRODUCTION, "items": ["DISTRICT_CAMPUS"]}]},
        ),
        (
            "duplicate_item",
            {"production": [{**PRODUCTION, "items": ["UNIT_WARRIOR", "UNIT_WARRIOR"]}]},
        ),
        ("invalid_input", {"research": ["TECH_THE_WHEEL", "CIVIC_WRITING"]}),
        ("invalid_input", {"production": [{**PRODUCTION, "replace": True}]}),
        ("invalid_input", {"goal": "  "}),
    ],
)
def test_invalid_approval_and_scope(start, reason, overrides):
    rejected(
        compile_strategy(start, brief(**overrides), available_builds=BUILDS), reason
    )


@pytest.mark.parametrize(
    "reason,change",
    [
        ("pending", lambda s: s.update(pending={"request_id": "other"})),
        ("snapshot_required", lambda s: s.update(replayed=True)),
        ("threat", lambda s: s.update(threats=[{"id": 77}])),
        ("event", lambda s: s["diplomacy"][0].update(war=True)),
        ("event", lambda s: s["status"].update(congress=True)),
        ("event", lambda s: s["game"].update(multiplayer=True)),
        ("event", lambda s: s["game"].update(active=False)),
        ("event", lambda s: s["game"].update(outcome="victory")),
        ("event", lambda s: s["cities"][0].update(damage=1)),
        ("event", lambda s: s.update(events=[{"type": "first_contact"}])),
        ("event", lambda s: s.update(events=[{"type": "unknown"}])),
        (
            "blocker",
            lambda s: s.update(blockers=["ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT"]),
        ),
        ("turn_sent", lambda s: s["status"].update(sent=True)),
        ("invalid_input", lambda s: s.pop("tasks")),
        ("unobserved_queue", lambda s: s["cities"][0].update(queue=2)),
    ],
)
def test_no_auto_review_or_silent_choice(start, reason, change):
    change(start)
    start["review_token"] = "not-for-automatic-play"
    rejected(
        compile_strategy(
            start, brief(production=[PRODUCTION]), available_builds=BUILDS
        ),
        reason,
    )


def test_sqlite_resume_does_not_requeue(tmp_path, monkeypatch):
    game = helpers.Sim()
    game.s.records["unit"][0].update(type="UNIT_ARCHER", combat=15, ranged=25)
    monkeypatch.setattr(helpers.engine, "read_state", game.read)
    path = tmp_path / "local.db"
    first = helpers.Turns(game, helpers.Store(path))
    try:
        snapshot = read(first)
        plan = Plan.model_validate(compile_strategy(snapshot, brief())["plan"])
        assert helpers.execute(first, plan, snapshot)["ok"]
    finally:
        first.store.close()
    reopened = helpers.Turns(game, helpers.Store(path))
    try:
        restored = read(reopened)
        result = compile_strategy(restored, brief())
        assert result["status"] == "waiting" and result["plan"] is None
        assert restored["tasks"] == [
            t.model_dump(exclude_defaults=True) for t in plan.tasks
        ]
        assert not game.commands and not game.ends
    finally:
        reopened.store.close()


def test_unknown_end_block_and_current_choices_are_distinct(start):
    start["status"]["can_end"] = False
    assert compile_strategy(start, brief())["status"] == "ready"
    start["units"][0]["ready"] = False
    start["events"] = []
    rejected(compile_strategy(start, brief()), "cannot_end")


def test_explicit_alternative_is_not_preferred_over_primary(start):
    start["cities"][0].update(queue=0, building="")
    order = {
        "city_id": 65536,
        "items": ["BUILDING_GRANARY"],
        "if_unavailable": "UNIT_ARCHER",
    }
    result = compile_strategy(start, brief(production=[order]), available_builds=BUILDS)
    assert result["plan"]["tasks"][0]["item"] == "BUILDING_GRANARY"
    assert result["alternatives"] == []


def test_changed_snapshot_before_submission_cannot_install_tasks(start, sim):
    game, api = sim
    candidate = compile_strategy(start, brief())
    game.s.records["diplo"][0]["war"] = True
    denied = helpers.execute(api, Plan.model_validate(candidate["plan"]), start)
    assert denied["error"] == "stale_snapshot"
    assert not api.store.tasks(api.state.scope) and not api.store.memory(
        api.state.scope
    )
    assert not game.commands and not game.ends


def test_idle_research_must_be_available_now(start):
    start["research"]["tech"] = ""
    start["events"] = [{"type": "research_choice", "actor": "research"}]
    rejected(
        compile_strategy(start, brief(research=["TECH_MASONRY"])),
        "unresolved_decisions",
    )
    planned = compile_strategy(start, brief(research=["TECH_WRITING", "TECH_MASONRY"]))
    assert planned["status"] == "ready"
    assert [t["item"] for t in planned["plan"]["tasks"][:2]] == [
        "TECH_WRITING",
        "TECH_MASONRY",
    ]


@pytest.mark.parametrize(
    "field,panel,skipped,later",
    [
        ("research", "tech", "TECH_WRITING", "TECH_MINING"),
        ("civics", "civic", "CIVIC_STATE_WORKFORCE", "CIVIC_MYSTICISM"),
    ],
)
@pytest.mark.parametrize("active", [False, True])
def test_cancelled_research_prefix_requires_review(
    start, sim, field, panel, skipped, later, active
):
    game, api = sim
    first = start["research"][panel]
    spec = brief(**{field: [first, skipped, later]})
    plan = Plan.model_validate(compile_strategy(start, spec)["plan"])
    assert helpers.execute(api, plan, start)["ok"]
    # Model a changed queue using only ordinary public plans and the real store.
    cancel = [
        t.id for t in plan.tasks if t.item == skipped or (active and t.item == later)
    ]
    assert helpers.execute(api, Plan(plan_id="change", cancel=cancel), read(api))["ok"]
    game.s.game["turn"] += 1
    game.s.records["research"][panel] = later if active else ""
    options = game.s.records[panel]
    options.append({**options[0], "type": later})
    snap = read(api)
    assert not snap["events"]
    for board in (snap, pack_panels(snap)):
        issue = rejected(compile_strategy(board, spec), "queue_changed")
        assert issue["actual"] == [skipped]
        assert issue["actor"] == ("research" if panel == "tech" else "civic")
    # The same suffix is consistent once the skipped item has left the menu.
    # The currently active item may still appear in the available list.
    options.pop(0)
    out = compile_strategy(read(api), spec)
    assert out["status"] == "waiting" and out["plan"] is None
    assert not game.ends and not game.commands


@pytest.mark.parametrize(
    "section,field,bad",
    [
        ("result", "replayed", True),
        ("result", "advanced", 0),
        ("result", "events", [{"type": "unit_lost"}]),
        ("result", "state_hash", "changed"),
        ("result", "snapshot_id", "stale"),
        ("result", "turn", 13),
        ("result", "stop", "event"),
        ("result", "error", "invalid"),
        ("snapshot", "events", [{"type": "performance_pause"}]),
        ("snapshot", "pending", {"request_id": "j"}),
        ("snapshot", "review_token", "risk"),
        ("snapshot", "threats", [{"id": 1}]),
        ("game", "active", False),
        ("game", "multiplayer", True),
        ("game", "outcome", "end"),
    ],
)
def test_quiet_handoff_requires_verified_safe_followup(section, field, bad):
    from civ_mcp.turns.strategy import quiet_handoff

    shared = {
        "ok": True,
        "events": [],
        "state_hash": "a",
        "snapshot_id": "b",
        "turn": 11,
        "needs_replan": False,
    }
    game = {"active": True, "multiplayer": False, "outcome": ""}
    snapshot = dict(**shared, game=game, threats=[], tasks=[], pending=None)
    result = dict(**shared, snapshot=snapshot, stop="limit", from_turn=10, advanced=1)
    assert quiet_handoff(result, 10)
    assert not quiet_handoff(result, 9)
    {"snapshot": snapshot, "result": result, "game": game}[section][field] = bad
    assert not quiet_handoff(result, 10)


DIALOG = "dialog|4|0|4|CIVILIZATION_CANADA|conversation"
EXIT = "choice|4|0|GOODBYE|EXIT|再见"
GOODBYE = ["message|下次再会。", "button|再见", DIALOG, EXIT]


def test_goodbye_is_a_unique_visible_choice_independent_of_row_order():
    expected = {"player_id": 4, "session_id": 0, "state": "GOODBYE", "response": "EXIT"}
    assert routine_reply(GOODBYE) == expected
    assert routine_reply(list(reversed(GOODBYE[1:]))) == expected
    assert routine_reply(GOODBYE, welcome=True, delegation=True) == expected


def test_routine_delegation_with_goodbye_requires_all_three_visible_choices():
    positive = ["button|欢迎", "choice|4|0|DELEGATION_FROM_AI|POSITIVE|欢迎"]
    negative = ["button|拒绝", "choice|4|0|DELEGATION_FROM_AI|NEGATIVE|拒绝"]
    rows = [*GOODBYE, *positive, *negative]
    assert routine_reply(rows) is None
    assert routine_reply(rows, welcome=True) is None
    assert routine_reply(rows, delegation=True) == {
        "player_id": 4,
        "session_id": 0,
        "state": "DELEGATION_FROM_AI",
        "response": "POSITIVE",
    }
    for incomplete in [
        GOODBYE + positive,
        GOODBYE + negative,
        rows[:-1],
        rows[:-2] + rows[-1:],
    ]:
        assert routine_reply(incomplete, delegation=True) is None
    assert (
        routine_reply(
            [*rows, "button|其他", "choice|4|0|DELEGATION_FROM_AI|EXIT|其他"],
            delegation=True,
        )
        is None
    )
    assert (
        routine_reply(
            [row.replace("DELEGATION_FROM_AI", "FIRST_MEET_GREETING") for row in rows],
            welcome=True,
            delegation=True,
        )
        is None
    )


@pytest.mark.parametrize(
    "state,option,decline",
    [
        ("FIRST_MEET_GREETING", "welcome", "EXIT"),
        ("FIRST_MEET_VISIT_RECIPIENT", "welcome", "EXIT"),
        ("DELEGATION_FROM_AI", "delegation", "NEGATIVE"),
    ],
)
def test_routine_positive_requires_explicit_permission_and_visible_button(
    state, option, decline
):
    rows = [
        DIALOG,
        "button|确认",
        "button|婉拒",
        f"choice|4|0|{state}|{decline}|婉拒",
        f"choice|4|0|{state}|POSITIVE|确认",
    ]
    before = deepcopy(rows)
    expected = {"player_id": 4, "session_id": 0, "state": state, "response": "POSITIVE"}
    assert routine_reply(rows) is None
    assert (
        routine_reply(
            rows, welcome=option != "welcome", delegation=option != "delegation"
        )
        is None
    )
    assert routine_reply(rows, **{option: True}) == expected
    assert rows == before
    for bad in (
        rows[:-1],
        rows[1:],
        [DIALOG, *rows[2:]],
        rows + ["button|未知"],
        rows + [rows[-1]],
        rows + ["offer|terms|yes|true"],
    ):
        assert routine_reply(bad, welcome=True, delegation=True) is None


@pytest.mark.parametrize(
    "rows",
    [
        [],
        None,
        tuple(GOODBYE),
        [None],
        ["dialog|none"],
        [*GOODBYE, DIALOG],
        [*GOODBYE, "dialog|2|9|2|CIVILIZATION_JAPAN|conversation"],
        [*GOODBYE, "button|再见"],
        [*GOODBYE, EXIT],
        [*GOODBYE, "message|another"],
        [*GOODBYE, "offer|terms|accept|true"],
        [*GOODBYE, "negotiation|active"],
        [*GOODBYE, "reject|multiple_sessions"],
        [*GOODBYE, "button|more"],
        [DIALOG, "button|再见"],
        [DIALOG, EXIT],
        [DIALOG, "button|再见 ", EXIT],
        [DIALOG, "button|再见", EXIT + "|extra"],
        [DIALOG, "button| ", "choice|4|0|GOODBYE|EXIT| "],
        [DIALOG, "button|再见\n", EXIT + "\n"],
        [DIALOG, "button|再见", EXIT.replace("4|0", "2|0")],
        [DIALOG, "button|再见", EXIT.replace("4|0", "4|1")],
        [DIALOG.replace("0|4|", "0|0|"), "button|再见", EXIT],
        [DIALOG.replace("conversation", "deal"), "button|再见", EXIT],
        [DIALOG.replace("conversation", "negotiation"), "button|再见", EXIT],
        [DIALOG.replace("CIVILIZATION_CANADA", ""), "button|再见", EXIT],
        [*GOODBYE, "button|yes", "choice|4|0|DELEGATION_FROM_AI|POSITIVE|yes"],
        [*GOODBYE, "button|yes", "choice|4|0|GOODBYE|POSITIVE|yes"],
        [
            DIALOG,
            "button|yes",
            "button|no",
            "choice|4|0|FIRST_MEET_GREETING|EXIT|yes",
            "choice|4|0|FIRST_MEET_GREETING|POSITIVE|yes",
        ],
    ],
)
def test_routine_rejects_ambiguous_incomplete_or_nonconversation_rows(rows):
    assert routine_reply(rows, welcome=True, delegation=True) is None


@pytest.mark.parametrize(
    "player,session",
    [
        ("0", "2"),
        ("63", "1"),
        ("04", "0"),
        ("４", "0"),
        ("+4", "0"),
        ("4", "-1"),
        ("4", "00"),
        ("4", "2147483648"),
        ("4", "1" * 5000),
    ],
)
def test_routine_rejects_noncanonical_ids_even_when_all_rows_match(player, session):
    rows = [
        f"dialog|{player}|{session}|{player}|CIVILIZATION_CANADA|conversation",
        "button|bye",
        f"choice|{player}|{session}|GOODBYE|EXIT|bye",
    ]
    assert routine_reply(rows) is None


@pytest.mark.parametrize(
    "state",
    [
        "GOODBYE",
        "DECLARE_FRIEND_FROM_AI",
        "EMBASSY_FROM_AI",
        "FIRST_MEET_NO_MANS_INFO_EXCHANGE",
        "FIRST_MEET_NEAR_RECIPIENT",
        "INCOMING_DEAL",
        "OUTGOING_DEAL",
        "NEGOTIATION",
        "UNKNOWN",
    ],
)
def test_routine_rejects_every_unapproved_positive(state):
    assert (
        routine_reply(
            [DIALOG, "button|yes", f"choice|4|0|{state}|POSITIVE|yes"],
            welcome=True,
            delegation=True,
        )
        is None
    )


@pytest.mark.parametrize("value", [1, "true", None])
def test_routine_permissions_are_real_booleans(value):
    assert routine_reply(GOODBYE, welcome=value) is None
    assert routine_reply(GOODBYE, delegation=value) is None


IRON = "RESOURCE_IRON"
HORSES = "RESOURCE_HORSES"
TERMS = "0_RESOURCE_IRON_20_0,7_borders_0_30,7_gold_4_30"
OFFER = [
    f"offer|{TERMS}|成交|true",
    "dialog|7|7|7|CIVILIZATION_GREECE|deal",
    "choice|7|7|INCOMING_DEAL|NEGATIVE|拒绝交易",
]


@pytest.mark.parametrize(
    "amount,decline", [(19, False), (20, True), (39, True), (40, False), (41, False)]
)
def test_reserve_compares_stock_after_sale_and_preserves_terms(amount, decline):
    reserves = {IRON: 20}
    stock = {IRON: amount}
    before = deepcopy((OFFER, reserves, stock))
    result = decline_reserve_offer(OFFER, reserves, stock)
    assert result == (
        {"player_id": 7, "session_id": 7, "terms": TERMS} if decline else None
    )
    assert before == (OFFER, reserves, stock)
    assert routine_reply(OFFER, welcome=True, delegation=True) is None


def test_horses_for_lump_sum_and_distinct_dialog_ids():
    terms = "0_RESOURCE_HORSES_5_0,12_gold_44_0"
    rows = [
        "choice|12|0|INCOMING_DEAL|NEGATIVE|Refuse Deal",
        f"offer|{terms}|Accept Deal|true",
        "dialog|12|0|12|CIVILIZATION_JAPAN|deal",
    ]
    assert decline_reserve_offer(rows, {HORSES: 8}, {HORSES: 12}) == {
        "player_id": 12,
        "session_id": 0,
        "terms": terms,
    }
    assert decline_reserve_offer(rows, {IRON: 20}, {HORSES: 12}) is None


@pytest.mark.parametrize(
    "bad",
    [
        "7_gold_1_0",
        "0_RESOURCE_IRON_20_0",
        "0_RESOURCE_IRON_20_0,7_borders_0_30",
        "7_RESOURCE_IRON_20_0,0_gold_20_0",
        "0_RESOURCE_IRON_20_0,0_borders_0_30,7_gold_1_0",
        "0_RESOURCE_HORSES_2_0," + TERMS,
        TERMS + ",7_gold_3_0",
        TERMS + ",7_favor_2_0",
        TERMS.replace(IRON, "RESOURCE_COAL"),
        TERMS.replace("20_0", "20_30"),
        TERMS.replace("20_0", "0_0"),
        TERMS.replace("20_0", "020_0"),
        TERMS.replace("20_0", "-3_0"),
        TERMS.replace("20_0", "2.5_0"),
        TERMS.replace("borders_0_30", "borders_1_30"),
        TERMS.replace("borders_0_30", "borders_0_60"),
        TERMS.replace("7_gold", "8_gold"),
        TERMS.replace("7_borders", "1_borders"),
        TERMS.replace("gold_4_30", "gold_0_30"),
        TERMS.replace("gold_4_30", "gold_4_31"),
        TERMS.replace("gold_4_30", "gold_2147483648_0"),
        TERMS.replace("gold_4_30", "gold_-1_0"),
        "0_RESOURCE_IRON_20_0,7_gold_4_30,7_borders_0_30",
        TERMS + ",",
        TERMS + "\n",
    ],
)
def test_reserve_requires_one_exact_supported_sale(bad):
    rows = [OFFER[0].replace(TERMS, bad), *OFFER[1:]]
    assert (
        decline_reserve_offer(rows, {IRON: 20, HORSES: 20}, {IRON: 20, HORSES: 20})
        is None
    )


@pytest.mark.parametrize(
    "rows",
    [
        OFFER[:-1],
        OFFER + ["message|extra"],
        OFFER + [OFFER[1]],
        OFFER + [OFFER[0]],
        [OFFER[0], OFFER[1], OFFER[1]],
        [OFFER[0], OFFER[1], OFFER[0]],
        [OFFER[0].replace("true", "false"), *OFFER[1:]],
        [
            OFFER[0].replace("成交", "接受馈赠"),
            OFFER[1],
            OFFER[2].replace("拒绝交易", "拒绝馈赠"),
        ],
        [
            OFFER[0].replace("成交", "接受索取"),
            OFFER[1],
            OFFER[2].replace("拒绝交易", "拒绝索取"),
        ],
        [OFFER[0], OFFER[1], OFFER[2].replace("拒绝交易", "拒绝索取")],
        [OFFER[0], OFFER[1].replace("7|7|7", "7|7|0"), OFFER[2]],
        [OFFER[0], OFFER[1].replace("deal", "conversation"), OFFER[2]],
        [*OFFER[:2], OFFER[2].replace("7|7", "7|8")],
        [*OFFER[:2], OFFER[2].replace("7|7", "8|7")],
        [*OFFER[:2], OFFER[2].replace("NEGATIVE", "POSITIVE")],
        [*OFFER[:2], OFFER[2].replace("INCOMING_DEAL", "OUTGOING_DEAL")],
        [OFFER[0].replace("成交", "Accept Deal"), *OFFER[1:]],
        None,
        [],
        GOODBYE,
    ],
)
def test_reserve_refuses_ambiguous_sessions_gifts_and_demands(rows):
    assert decline_reserve_offer(rows, {IRON: 20}, {IRON: 20}) is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {HORSES: 22},
        {IRON: True},
        {IRON: -1},
        {IRON: 20.0},
        {IRON: 2**31},
        {IRON: "20"},
        {IRON: None},
    ],
)
def test_reserve_requires_reliable_amounts(bad):
    assert decline_reserve_offer(OFFER, bad, {IRON: 20}) is None
    assert decline_reserve_offer(OFFER, {IRON: 20}, bad) is None


@pytest.fixture
def partial_builder(start):
    u = start["units"][0]
    u.update(
        id=44,
        type="UNIT_BUILDER",
        x=64,
        y=16,
        hp=100,
        max_hp=100,
        charges=2,
        moves=2,
        ready=True,
    )
    start["game"].update(width=96, height=60, wrap_x=True)
    start.update(
        events=[],
        needs_replan=False,
        review_token=None,
        threats=[],
        contacts=[],
        pending=None,
    )
    task = {"action": "move", "id": "repair_route", "x": 65, "y": 14, "unit_id": 44}
    start["tasks"] = [task]
    tiles = [
        {
            "x": x,
            "y": y,
            "index": x + y * 96,
            "owner": start["game"]["player"],
            "water": False,
            "impassable": False,
            "road": 2,
            "improvement": "",
        }
        for x, y in ((64, 16), (65, 14), (64, 14), (63, 15), (65, 16))
    ]
    start["map"].update(full=True, tiles=tiles)
    r = {
        "ok": True,
        "state_hash": start["state_hash"],
        "turn": start["turn"],
        "stop": "event",
        "events": [
            {
                "type": "movement_review",
                "at": [64, 16],
                "target": [65, 14],
                "task": task["id"],
                "unit_id": 44,
                "moves": 2,
            }
        ],
    }
    rows = ["unit|44|64|16|2|true", "hex|63|15", "hex|64|14", "hex|65|16"]
    return r, start, rows


def test_builder_waypoint_keeps_goal(partial_builder):
    from civ_mcp.turns.strategy import builder_waypoint

    r, s, rows = partial_builder
    old = deepcopy(s)
    move = builder_waypoint(r, s, rows)
    assert move == {"action": "move", "id": "waypoint", "x": 64, "y": 14, "unit_id": 44}
    assert s == old
    assert Plan.model_validate({"plan_id": "example", "commands": [move]}).tasks == []


@pytest.mark.parametrize(
    "bad",
    [
        "replay",
        "changed",
        "fog",
        "at_war",
        "threat",
        "occupied",
        "foreign",
        "goal",
        "unit",
        "missing",
        "mismatch",
        "queue",
        "events",
        "duplicate",
        "consumed",
        "pending",
        "hold",
        "partial",
        "water",
        "unreachable",
        "expired",
        "damaged",
        "wrong_unit",
        "impassable",
        "malformed",
        "cannot_improve",
    ],
)
def test_waypoint_rejects_ambiguity(partial_builder, bad):
    from civ_mcp.turns.strategy import builder_waypoint

    r, s, rows = partial_builder
    t = s["map"]["tiles"][2]
    u = s["units"][0]
    match bad:
        case "replay":
            r["replayed"] = True
        case "changed":
            r["state_hash"] = "other"
        case "fog":
            s["map"]["tiles"].pop(2)
        case "at_war":
            s["diplomacy"] = [{"session": False, "id": 2, "war": True}]
        case "threat":
            s["threats"] = [{"id": 1}]
        case "occupied":
            s["contacts"] = [{"x": 64, "y": 14, "hostile": False}]
        case "foreign":
            t["owner"] = -1
        case "goal":
            rows.append("hex|65|14")
        case "unit":
            u["type"] = "UNIT_SETTLER"
        case "missing":
            rows.clear()
        case "mismatch":
            rows[0] = "unit|44|64|16|1|true"
        case "queue":
            s["tasks"].clear()
        case "events":
            r["events"].append({"type": "war"})
        case "duplicate":
            s["units"].append(u)
        case "consumed":
            u["ready"] = False
        case "pending":
            s["pending"] = {"request_id": "p"}
        case "hold":
            s["events"] = [{"type": "performance_pause"}]
        case "partial":
            s["map"]["full"] = False
        case "water":
            t["water"] = True
        case "unreachable":
            rows.remove("hex|64|14")
        case "expired":
            s["tasks"][0]["deadline"] = s["turn"] - 1
        case "damaged":
            u["hp"] = 90
        case "wrong_unit":
            rows[0] = "unit|4|64|16|2|true"
        case "impassable":
            t["impassable"] = True
        case "malformed":
            rows.append("attack|65|14")
        case "cannot_improve":
            u["charges"] = 0
    assert builder_waypoint(r, s, rows) is None


def test_hex_seam_and_parity():
    from civ_mcp.turns.strategy import _hex_steps

    game = {"width": 96, "wrap_x": True}
    assert _hex_steps((0, 8), (95, 9), game) == 1
    assert _hex_steps((95, 9), (0, 8), game) == 1
    assert _hex_steps((95, 8), (0, 9), game) == 2
    assert _hex_steps((95, 8), (0, 9), {**game, "wrap_x": False}) == 95


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "not_opted_in",
        "ready_goal",
        "unconfirmed",
        "malformed",
        "full_moves",
        "deadline",
        "wrong_job",
        "no_work",
        "urgent",
    ],
)
def test_only_wait_for_verified_short_direct_builder_step(partial_builder, case):
    from civ_mcp.turns.strategy import builder_waypoint

    r, s, rows = partial_builder
    event = r["events"][0]
    event["target"] = [65, 16]
    u = s["units"][0]
    u.update(max_moves=4)
    s["tasks"][0].update(y=16)
    s["tasks"].append(
        {"id": "job", "unit_id": 44, "action": "repair", "x": 65, "y": 16}
    )
    rows.remove("hex|65|16")
    rows.append("short|65|16")
    match case:
        case "ready_goal":
            rows.insert(1, "hex|65|16")
        case "unconfirmed":
            rows.pop()
        case "malformed":
            rows[-1] = "short|65|14"
        case "full_moves":
            u["max_moves"] = 2
        case "deadline":
            s["tasks"][1]["deadline"] = s["turn"]
        case "wrong_job":
            s["tasks"][1]["x"] = 64
        case "no_work":
            s["tasks"].pop()
        case "urgent":
            s["events"] = [{"type": "performance_pause"}]
    choice = builder_waypoint(r, s, rows, allow_short_wait=case != "not_opted_in")
    assert choice == (
        {"id": "builder_wait", "action": "skip", "unit_id": 44}
        if case == "ok"
        else None
    )


def test_embassy_needs_separate_opt_in_and_full_choice_set():
    rows = GOODBYE + [
        "button|欢迎",
        "choice|4|0|EMBASSY_FROM_AI|POSITIVE|欢迎",
        "button|拒绝",
        "choice|4|0|EMBASSY_FROM_AI|NEGATIVE|拒绝",
    ]
    assert routine_reply(rows, welcome=True, delegation=True) is None
    assert routine_reply(rows, embassy=True) == {
        "player_id": 4,
        "session_id": 0,
        "state": "EMBASSY_FROM_AI",
        "response": "POSITIVE",
    }
    for variant in (
        rows[:-1],
        rows[:-2],
        rows[4:],
        rows + ["offer|unrelated"],
        rows + rows,
    ):
        assert routine_reply(variant, embassy=True) is None
    assert routine_reply(rows, embassy=1) is None


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "duplicate",
        "replayed",
        "hold",
        "deadline",
        "unapproved",
        "blocked",
        "wrong_location",
        "wrong_person",
        "type",
        "spent",
        "stale",
        "pending",
        "threat",
        "no_move",
        "ambiguous",
        "queued",
        "declaration",
        "disabled",
        "hidden",
        "wrong_turn",
        "prophet",
    ],
)
def test_arrival_must_match_order_and_enabled_choice(start, case):
    from civ_mcp.turns.strategy import activation_on_arrival

    s = start
    u = s["units"][0]
    u.update(
        id=144,
        type="UNIT_GREAT_ENGINEER",
        x=54,
        y=14,
        hp=100,
        max_hp=100,
        moves=1,
        ready=True,
    )
    s.update(
        events=[{"type": "unit_orders", "actor": "unit:144"}],
        threats=[],
        pending=None,
        tasks=[],
        review_token=None,
    )
    order = {
        "unit_id": 144,
        "individual_id": 40,
        "individual": "GREAT_PERSON_INDIVIDUAL_JAMES_OF_ST_GEORGE",
        "charges": 1,
        "x": 54,
        "y": 14,
        "until": s["turn"],
        "approved": True,
    }
    rows = [
        f"great_people|{s['turn']}",
        "person|144|40|GREAT_PERSON_INDIVIDUAL_JAMES_OF_ST_GEORGE|54|14|1|true|activate",
    ]
    match case:
        case "duplicate":
            rows.append(rows[-1])
        case "replayed":
            s["replayed"] = True
        case "hold":
            s["events"].append({"type": "performance_pause"})
        case "deadline":
            order["until"] -= 1
        case "unapproved":
            order["approved"] = False
        case "blocked":
            s["blockers"] = ["unknown"]
        case "wrong_location":
            order["x"] -= 1
        case "wrong_person":
            order["individual_id"] += 1
        case "type":
            u["type"] = "UNIT_SETTLER"
        case "spent":
            order["charges"] = 2
        case "stale":
            u["x"] = 53
        case "pending":
            s["pending"] = {"request_id": "x"}
        case "threat":
            s["threats"] = [{"id": 3}]
        case "no_move":
            u["moves"] = 0
        case "ambiguous":
            rows.append("button|other")
        case "queued":
            s["tasks"] = [{"unit_id": 144, "action": "move"}]
        case "declaration":
            s["diplomacy"] = [{"id": 2, "war": True, "session": False}]
        case "disabled":
            rows[1] = rows[1].replace("true", "false")
        case "hidden":
            rows.pop()
        case "wrong_turn":
            rows[0] = "great_people|12"
        case "prophet":
            rows[1] = rows[1].replace("activate", "found_religion")
    assert activation_on_arrival(s, rows, order) == (
        {"unit_id": 144, "individual_id": 40, "from_x": 54, "from_y": 14}
        if case == "ok"
        else None
    )


@pytest.fixture
def reviewed_boundary(start):
    start.update(
        pending=None,
        events=[{"type": "war", "players": [3]}],
        review_token="previous",
        threats=[],
        contacts=[],
    )
    start["game"].update(width=96, height=60)
    start["diplomacy"][0]["war"] = True
    start["units"][0]["ready"] = False
    start["tasks"] = [
        {
            "id": "guard",
            "action": "skip",
            "unit_id": 65537,
            "guard_x": 1,
            "guard_y": 0,
            "repeat_until": 12,
        },
        {
            "id": "build",
            "action": "production",
            "city_id": 65536,
            "item": "BUILDING_GRANARY",
        },
        {"id": "civic", "action": "civic", "item": "CIVIC_STATE_WORKFORCE"},
    ]
    s = deepcopy(start)
    s.update(snapshot_id="fresh", state_hash="current", turn=11, review_token=None)
    s["units"][0]["ready"] = True
    s["cities"][0].update(queue=0, building="")
    s["research"]["civic"] = ""
    return start, s


def test_staging_only_uses_queue_and_does_not_end(reviewed_boundary):
    from civ_mcp.turns.strategy import stage_standing_orders

    old, s = reviewed_boundary
    original = deepcopy((old, s))
    assert stage_standing_orders(old, s) is None
    result = stage_standing_orders(old, s, approved=True)
    p = Plan.model_validate(result)
    assert not p.tasks and not p.memory and not p.acknowledge
    assert [c.action for c in p.commands] == ["skip", "production", "civic"]
    assert p.cancel == ["build", "civic"]
    assert not any(c.replace for c in p.commands)
    assert original == (old, s)
    assert (
        stage_standing_orders(pack_panels(old), pack_panels(s), approved=True) == result
    )


@pytest.mark.parametrize(
    "current,allowed",
    [
        ("a" * 24 + ".9", True),
        ("a" * 24 + ".10", True),
        ("a" * 24 + ".8", False),
        ("b" * 24 + ".9", False),
        ("a" * 24 + ".09", False),
        ("a" * 24 + ".-1", False),
        ("a" * 24 + ".10.1", False),
        ("", False),
        (None, False),
    ],
)
def test_stage_binds_the_review_to_one_campaign(reviewed_boundary, current, allowed):
    from civ_mcp.turns.strategy import stage_standing_orders

    old, s = reviewed_boundary
    old["map"]["cursor"] = "a" * 24 + ".9"
    s["map"]["cursor"] = current
    assert bool(stage_standing_orders(old, s, approved=True)) == allowed
    old["map"].pop("cursor")
    assert stage_standing_orders(old, s, approved=True) is None


@pytest.mark.parametrize(
    "reason",
    [
        "city",
        "queue",
        "new_war",
        "review",
        "hold",
        "damage",
        "moved",
        "unguarded",
        "turn",
        "freshness",
        "replay",
        "stale",
        "pending",
        "threat",
        "nearby",
        "foreign",
        "distant",
        "empty",
        "deadline",
        "unplanned",
        "diplomacy",
        "expired",
        "game",
        "multiplayer",
        "loss",
        "placement",
        "move",
    ],
)
def test_stage_guards_reject_change(reviewed_boundary, reason):
    from civ_mcp.turns.strategy import stage_standing_orders

    old, s = reviewed_boundary
    if reason in {"nearby", "distant", "foreign", "threat"}:
        e = {
            "hostile": True,
            "owner": 5 if reason == "foreign" else 63,
            "combat": 20,
            "ranged": 0,
            "bombard": 0,
            "x": 3 if reason == "nearby" else 22,
            "y": 1,
            "id": 33,
        }
        for snap in (old, s):
            if snap is old and reason == "threat":
                continue
            snap["contacts"] = [e]
            snap["threats"] = [e]
            snap["events"].append({"type": "hostile_units", "count": 1})
    match reason:
        case "city":
            s["cities"][0]["damage"] = 1
        case "queue":
            s["tasks"].pop()
        case "new_war":
            old["diplomacy"][0]["war"] = False
        case "review":
            old["review_token"] = None
        case "hold":
            s["events"].append({"type": "performance_pause"})
        case "damage":
            s["units"][0]["hp"] -= 1
        case "moved":
            s["units"][0]["x"] = 5
        case "unguarded":
            for snap in (old, s):
                snap["tasks"][0].pop("guard_x")
                snap["tasks"][0].pop("guard_y")
        case "turn":
            s["turn"] += 1
        case "freshness":
            s["snapshot_id"] = old["snapshot_id"]
        case "replay":
            s["replayed"] = True
        case "stale":
            s["state_hash"] = old["state_hash"]
        case "pending":
            s["pending"] = {"request_id": "q"}
        case "empty":
            s["events"] = []
        case "deadline":
            for snap in (old, s):
                snap["tasks"][0]["deadline"] = 10
        case "unplanned":
            s["research"]["tech"] = ""
        case "diplomacy":
            s["status"]["diplomacy"] = True
        case "expired":
            for snap in (old, s):
                snap["tasks"][0]["repeat_until"] = 10
        case "game":
            s["game"]["leader"] = "wrong"
        case "multiplayer":
            s["game"]["multiplayer"] = True
        case "loss":
            s["units"].clear()
        case "placement":
            for snap in (old, s):
                snap["tasks"][1].update(x=1, y=0, item="DISTRICT_CAMPUS")
        case "move":
            for snap in (old, s):
                snap["tasks"][0] = {
                    "action": "move",
                    "unit_id": 65537,
                    "x": 2,
                    "y": 0,
                    "id": "guard",
                }
    assert bool(stage_standing_orders(old, s, approved=True)) == (reason == "distant")


def at_intermission():
    return {
        "ok": True,
        "snapshot_id": "submitted",
        "state_hash": "fresh",
        "pending": None,
        "game": {"active": False, "player": 0, "multiplayer": False, "outcome": ""},
        "status": {"sent": True, "congress": False, "diplomacy": True},
        "events": [
            {"type": "inactive_turn"},
            {"type": "diplomacy"},
            {"type": "war", "players": [1, 2]},
            {"type": "hostile_units", "count": 3},
        ],
        "diplomacy": [
            {
                "id": 4,
                "civ": "CIVILIZATION_CANADA",
                "major": True,
                "session": True,
                "war": False,
            },
            {"id": 1, "war": True},
            {"id": 2, "war": True},
        ],
    }


def test_reviewed_third_party_single_exit_only():
    from civ_mcp.turns.strategy import reviewed_goodbye, reviewed_settlement

    s = at_intermission()
    for board in [s, pack_panels(s)]:
        assert reviewed_goodbye(board, GOODBYE, reviewed_wars=[2, 1]) == routine_reply(
            GOODBYE
        )
        assert not reviewed_goodbye(board, GOODBYE)
        assert not reviewed_goodbye(
            board,
            [*GOODBYE, "button|Yes", "choice|4|0|DELEGATION_FROM_AI|POSITIVE|Yes"],
            reviewed_wars=[1, 2],
        )
        assert not reviewed_goodbye(board, GOODBYE + [EXIT], reviewed_wars=[1, 2])
    s["status"]["diplomacy"] = False
    assert reviewed_settlement(s, reviewed_wars=[1, 2])
    assert not reviewed_goodbye(s, GOODBYE, reviewed_wars=[1, 2])


@pytest.mark.parametrize(
    "bad",
    [
        [1, 1, 2],
        [True, 2],
        [1],
        [1, 3],
        [1, 2, 4],
        [],
        {},
        None,
        True,
        "1,2",
        [1, 2, 63],
    ],
)
def test_reviewed_roster_fails_closed(bad):
    from civ_mcp.turns.strategy import reviewed_goodbye

    assert not reviewed_goodbye(at_intermission(), GOODBYE, reviewed_wars=bad)


@pytest.mark.parametrize(
    "section,patch",
    [
        ("game", {"active": True}),
        ("game", {"multiplayer": True}),
        ("game", {"outcome": "victory"}),
        ("status", {"sent": False}),
        ("status", {"congress": True}),
        ("status", {"diplomacy": False}),
        ("speaker", {"war": True}),
        ("speaker", {"session": False}),
        ("speaker", {"major": False}),
        ("speaker", {"civ": "CIVILIZATION_GREECE"}),
        ("speaker", {"id": 2}),
        ("root", {"replayed": True}),
        ("root", {"snapshot_id": ""}),
        ("root", {"pending": {"id": 1}}),
        ("root", {"events": []}),
        ("root", {"ok": False}),
        ("events", {"type": "performance_pause"}),
        ("events", {"type": "unit_lost"}),
        ("events", {"type": "war", "players": [1, 2]}),
        ("events", {"type": "new_timeline"}),
    ],
)
def test_war_does_not_mask_other_reasons_to_stop(section, patch):
    from civ_mcp.turns.strategy import reviewed_goodbye

    s = at_intermission()
    if section == "events":
        s["events"].append(patch)
    else:
        target = {"root": s, "speaker": s["diplomacy"][0]}.get(section, s.get(section))
        target.update(patch)
    assert not reviewed_goodbye(s, GOODBYE, reviewed_wars=[1, 2])


def test_brief_distinguishes_omitted_map_from_invisible_target(start):
    from civ_mcp.turns.strategy import decision_brief

    start["tasks"] = [
        {"id": "move1", "action": "move", "unit_id": 65537, "x": 3, "y": 2}
    ]
    start["map"] = {"full": False}
    expected = {"type": "plan_invalid", "reason": "move1:not_visible"}
    before = deepcopy(start)
    out = decision_brief(start)
    assert out == decision_brief(pack_panels(start)) and start == before
    assert (
        out["map_checks"] == out["due"] == ["move1"] and expected not in out["events"]
    )
    start["events"].append(expected)
    assert decision_brief(start)["events"].count(expected) == 1
    start["events"].remove(expected)
    start["map"]["full"] = True
    assert expected in decision_brief(start)["events"]


def test_brief_missing_map_does_not_mask_other_invalid_orders(start):
    from civ_mcp.turns.strategy import decision_brief

    start["research"].update(tech="", civic="")
    start["tasks"] = [
        {"id": "move", "action": "move", "unit_id": 65537, "x": 2, "y": 0},
        {"id": "tech", "action": "research", "item": "TECH_MINING"},
        {"id": "civic", "action": "civic", "item": "CIVIC_MYSTICISM"},
    ]
    notice = {"type": "war", "players": [3]}
    tech = {"type": "plan_invalid", "reason": "tech:invalid_research"}
    civic = {"type": "plan_invalid", "reason": "civic:invalid_research"}
    start["events"] = [notice, tech]
    before = deepcopy(start)
    out = decision_brief(start)
    assert out == decision_brief(pack_panels(start)) and start == before
    assert out["due"] == ["move", "tech", "civic"]
    assert out["map_checks"] == ["move"]
    assert out["events"] == [notice, tech, civic]
    start["events"] = [notice]
    assert decision_brief(start)["events"] == [notice, tech, civic]


@pytest.mark.parametrize("interturn", [False, True])
def test_brief_diplomacy_only_hints_at_reading_the_dialog(start, interturn):
    from civ_mcp.turns.strategy import decision_brief

    s = at_intermission() if interturn else start
    s["status"]["diplomacy"] = True
    if not interturn:
        s["events"].append({"type": "diplomacy"})
        s["blockers"] = ["ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN"]
    before = deepcopy(s)
    expected = {
        "due": [],
        "map_checks": [],
        "menus": ["dialogs"],
        "events": s["events"],
    }
    assert decision_brief(s) == decision_brief(pack_panels(s)) == expected
    assert s == before
    for change in (
        {"events": [*s["events"], {"type": "performance_pause"}]},
        {"pending": {"request_id": "unfinished"}},
        {"replayed": True},
        {"ok": False},
        {"game": {**s["game"], "multiplayer": True}},
        {"game": {**s["game"], "outcome": "victory"}},
        {"status": {**s["status"], "congress": True}},
        {"status": {**s["status"], "sent": not interturn}},
    ):
        board = {**s, **change}
        assert decision_brief(board) == {
            **expected,
            "events": board["events"],
            "menus": [],
        }


@pytest.mark.parametrize(
    "block,menu",
    [
        ("CLAIM_GREAT_PERSON", "great_people"),
        ("COMMEMORATION_AVAILABLE", "dedications"),
        ("GIVE_INFLUENCE_TOKEN", "envoys"),
        ("FILL_CIVIC_SLOT", "policies"),
    ],
)
def test_brief_only_previews_a_live_menu(start, block, menu):
    from civ_mcp.turns.strategy import decision_brief

    start["blockers"] = [f"ENDTURN_BLOCKING_{block}"]
    assert decision_brief(start)["menus"] == [menu]
    for field, value in (
        ("pending", {"request_id": "unknown"}),
        ("replayed", True),
        ("events", [{"type": "performance_pause"}]),
    ):
        assert decision_brief({**start, field: value})["menus"] == []


@pytest.mark.parametrize(
    "uid,reason", [(65537, "guard_displaced"), (12345, "missing_actor")]
)
def test_brief_keeps_unit_alerts_even_without_tiles(start, uid, reason):
    from civ_mcp.turns.strategy import decision_brief

    start["tasks"] = [
        {
            "id": "sentinel",
            "action": "skip",
            "unit_id": uid,
            "guard_x": 5,
            "guard_y": 1,
            "repeat_until": 12,
        }
    ]
    assert any(e.get("reason") == reason for e in decision_brief(start)["events"])


@pytest.mark.parametrize(
    "resource", ["RESOURCE_COAL", "RESOURCE_OIL", "RESOURCE_ALUMINUM"]
)
@pytest.mark.parametrize(
    "price", ["7_gold_1_0,7_gold_3_30", "7_gold_20_30,7_gold_5_0", "7_gold_2_30"]
)
def test_protect_resource_chain_with_explicit_limits_only(resource, price):
    terms = f"0_{resource}_3_0,7_borders_0_30,{price}"
    rows = [OFFER[0].replace(TERMS, terms), *OFFER[1:]]
    assert decline_reserve_offer(rows, {resource: 15}, {resource: 3}) == {
        "player_id": 7,
        "session_id": 7,
        "terms": terms,
    }
    assert decline_reserve_offer(rows, {resource: 15}, {resource: 18}) is None
    assert decline_reserve_offer(rows, {}, {resource: 3}) is None


@pytest.mark.parametrize(
    "price",
    [
        "7_gold_1_0,7_gold_3_0",
        "7_gold_2_30,7_gold_3_30",
        "7_gold_4_30,7_gold_3_0",
        "7_gold_2_0,7_gold_3_30,7_gold_4_0",
        "7_gold_2_0,7_gold_2147483648_30",
        "7_gold_1_0,6_gold_3_30",
        "7_gold_1_0,7_other_0_0",
    ],
)
def test_ambiguous_power_trade_needs_review(price):
    terms = f"0_RESOURCE_COAL_3_0,7_borders_0_30,{price}"
    rows = [OFFER[0].replace(TERMS, terms), *OFFER[1:]]
    assert (
        decline_reserve_offer(rows, {"RESOURCE_COAL": 15}, {"RESOURCE_COAL": 3}) is None
    )
