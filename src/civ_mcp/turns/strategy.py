"""Compile a reviewed single-player brief into ordinary, non-replacing FIFO tasks.

Pure client-side code. It never calls a tool or opens a database. The server
persists the returned Plan and rechecks each order against the live game.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .events import _ROUTINE, critical
from .orders import validate
from .plan import Coord, Entity, Identifier, Key, Plan, Task, Turn, decide, queue_after
from .state import State, digest, encode, unpack_panels


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class Production(_Strict):
    city_id: Entity
    items: list[Identifier] = Field(min_length=1, max_length=128)
    if_unavailable: Identifier | None = None


class Guard(_Strict):
    unit_id: Entity
    x: Coord
    y: Coord
    until: Turn


class Target(_Strict):
    metric: Literal["cities", "population", "gold", "science", "culture", "faith"]
    at_least: float = Field(ge=0, allow_inf_nan=False)


class Strategy(_Strict):
    id: Key
    approved: bool
    goal: str = Field(min_length=1, max_length=300)
    until: Turn
    target: Target | None = None
    production: list[Production] = Field(default_factory=list, max_length=128)
    guards: list[Guard] = Field(default_factory=list, max_length=128)
    research: list[Identifier] = Field(default_factory=list, max_length=128)
    civics: list[Identifier] = Field(default_factory=list, max_length=128)


class _Review(Exception):
    def __init__(self, reason, expected, actual, actor=None):
        self.detail = {
            "reason": reason,
            "actor": actor,
            "expected": expected,
            "actual": actual,
        }


def _view(s: dict) -> State:
    """Reuse the server's critical-event and dispatch checks on visible panels."""
    records = {
        "game": {**s["game"], "turn": s["turn"]},
        "city": s["cities"],
        "unit": s["units"],
        "contact": s["contacts"],
        "research": s["research"],
        "tech": s["research"]["available_techs"],
        "civic": s["research"]["available_civics"],
        "diplo": s["diplomacy"],
        "notice": s["notifications"],
        "status": s["status"],
        "economy": s["economy"],
    }
    tiles = {t["index"]: t for t in s["map"].get("tiles", [])}
    return State(
        records, tiles, {}, set(), "", s["state_hash"], snapshot_id=s["snapshot_id"]
    )


def _progress(s, target):
    if not target:
        return None
    k = target.metric
    if k == "cities":
        actual = len(s["cities"])
    elif k == "population":
        actual = sum(c["population"] for c in s["cities"])
    else:
        actual = s["economy"][k]
    return {**target.model_dump(), "actual": actual, "met": actual >= target.at_least}


def _compile(s, brief, builds, result):
    if not brief.approved:
        raise _Review("approval_required", True, brief.approved)
    if s["ok"] is not True or s.get("replayed") or not s["snapshot_id"]:
        raise _Review("snapshot_required", "fresh", "failed_or_replayed")
    if s["pending"] is not None:
        raise _Review("pending", None, s["pending"].get("request_id"))
    view = _view(s)
    progress = result["progress"] = _progress(s, brief.target)
    turn = view.turn
    if turn > brief.until:
        raise _Review("expired", brief.until, turn)
    if s["threats"]:
        raise _Review("threat", [], [u["id"] for u in s["threats"]])
    for blocker in [*s["blockers"], *view.blockers]:
        if blocker not in _ROUTINE:
            raise _Review("blocker", None, blocker)
    for event in [*s["events"], *critical(view)]:
        if event["type"] not in {"unit_orders", "production_choice", "research_choice"}:
            raise _Review("event", None, event, event.get("actor"))
    if s["status"]["sent"]:
        raise _Review("turn_sent", False, True)

    key = "strategy_" + digest(brief.id)[:20]
    signature = digest(brief.model_dump())
    old = s["memory"].get(key)
    prior = json.loads(old) if old is not None else None
    if old is not None and (
        not isinstance(prior, dict) or prior.get("hash") != signature
    ):
        raise _Review("strategy_id_reused", "new id for changed instructions", brief.id)
    pending = [Task.model_validate(t) for t in s["tasks"]]
    if progress and progress["met"]:
        remaining = [t.id for t in pending if t.id.startswith(key + "_")]
        if remaining:
            raise _Review("target_met_with_pending_tasks", [], remaining)
        result["status"] = "complete"
        return

    cities = {c["id"]: c for c in s["cities"]}
    units = {u["id"]: u for u in s["units"]}
    if len(cities) != len(s["cities"]) or len(units) != len(s["units"]):
        raise _Review("ambiguous_actor", "unique ids", "duplicates")
    if not (brief.guards or brief.production or brief.research or brief.civics):
        raise _Review("no_orders", "explicit instructions", [])
    additions = []
    actors = set()
    alternate = set(prior["alternate"] if prior else [])

    def task_id(actor, item):
        return key + "_" + digest([actor, item])[:16]

    def check(actor, tasks, *, idle=False):
        if actor in actors:
            raise _Review("duplicate_actor", "one sequence", actor, actor)
        actors.add(actor)
        existing = [t for t in pending if t.actor == actor]
        if prior and idle and existing:
            # FIFO may have consumed an earlier prefix between observations.
            tasks = tasks[-len(existing) :]
        if prior:
            if existing != tasks:
                raise _Review(
                    "queue_changed",
                    [t.id for t in tasks],
                    [t.id for t in existing],
                    actor,
                )
        elif existing:
            raise _Review("actor_reserved", [], [t.id for t in existing], actor)
        else:
            additions.extend(tasks)
        return existing

    def sequence(action, items, active, city_id=None):
        actor = action if city_id is None else f"city:{city_id}"
        if len(set(items)) != len(items):
            raise _Review("duplicate_item", "distinct items", items, actor)
        requested = items
        if active:
            if active not in items or (not prior and items[0] != active):
                raise _Review(
                    "unexpected_current", items if prior else items[0], active, actor
                )
            items = items[items.index(active) + 1 :]
        tasks = [
            Task(
                id=task_id(actor, item),
                action=action,
                city_id=city_id,
                item=item,
                deadline=brief.until,
            )
            for item in items
        ]
        existing = check(actor, tasks, idle=not active)
        if prior and action in {"research", "civic"}:
            # The snapshot lists only unfinished technologies and civics.
            # A shorter FIFO alone cannot distinguish cancellation from completion.
            panel = "tech" if action == "research" else "civic"
            available = {row["type"] for row in view.records[panel]}
            remaining = {t.item for t in existing}
            skipped = [
                item
                for item in requested
                if item != active and item not in remaining and item in available
            ]
            if skipped:
                raise _Review("queue_changed", [], skipped, actor)

    for order in brief.production:
        cid = order.city_id
        actor = f"city:{cid}"
        if cid not in cities:
            raise _Review("missing_actor", cid, None, actor)
        city = cities[cid]
        active = city["building"]
        if city["queue"] != int(bool(active)):
            raise _Review("unobserved_queue", int(bool(active)), city["queue"], actor)
        allowed = builds.get(cid)
        items = order.items.copy()
        backup = order.if_unavailable
        for item in [*items, *([backup] if backup else [])]:
            if not item.startswith(("UNIT_", "PROJECT_", "BUILDING_")):
                raise _Review(
                    "manual_production", "ordinary non-placement item", item, actor
                )
        if backup and backup in items:
            raise _Review("duplicate_item", "distinct fallback", backup, actor)
        if (
            not prior
            and not active
            and backup
            and allowed is not None
            and items[0] not in allowed
        ):
            alternate.add(cid)
        if cid in alternate:
            if not backup:
                raise _Review("invalid_memory", "approved fallback", None, actor)
            items[0] = backup
        sequence("production", items, active, cid)
        planned = [t for t in (pending if prior else additions) if t.city_id == cid]
        if planned and (not prior or not active):
            if not isinstance(allowed, (list, set, tuple, frozenset)) or not all(
                type(x) is str for x in allowed
            ):
                raise _Review(
                    "build_options_required", "current eligible builds", None, actor
                )
            for task in planned:
                if task.item not in allowed:
                    raise _Review(
                        "production_unavailable", task.item, sorted(allowed), actor
                    )

    for action, items, active in (
        ("research", brief.research, s["research"]["tech"]),
        ("civic", brief.civics, s["research"]["civic"]),
    ):
        if items:
            sequence(action, items, active)
    for guard in brief.guards:
        uid = guard.unit_id
        actor = f"unit:{uid}"
        if guard.until > brief.until or (not prior and guard.until < turn):
            raise _Review("guard_deadline", [turn, brief.until], guard.until, actor)
        if guard.until < turn:
            continue
        unit = units.get(uid)
        if not unit or max(unit["combat"], unit["ranged"]) <= 0:
            raise _Review("guard_unavailable", "owned military unit", uid, actor)
        if (unit["x"], unit["y"]) != (guard.x, guard.y):
            raise _Review(
                "guard_displaced", [guard.x, guard.y], [unit["x"], unit["y"]], actor
            )
        tasks = []
        if guard.until > turn or unit["ready"]:
            tasks = [
                Task(
                    id=task_id(actor, "hold"),
                    action="skip",
                    unit_id=uid,
                    guard_x=guard.x,
                    guard_y=guard.y,
                    deadline=guard.until,
                    repeat_until=guard.until,
                )
            ]
        check(actor, tasks)

    if len(additions) + len(pending) > 128:
        raise _Review("queue_capacity", 128, len(additions) + len(pending))
    note = encode(
        {
            "id": brief.id,
            "goal": brief.goal,
            "until": brief.until,
            "hash": signature,
            "alternate": sorted(alternate),
        }
    )
    if prior and old != note:
        raise _Review("invalid_memory", "original strategy note", brief.id)
    plan = Plan(
        plan_id="apply_" + digest([s["snapshot_id"], note]),
        tasks=additions,
        memory={key: note},
    )
    queue = queue_after(plan, pending, turn)
    picked, choices = decide(view, queue)
    if choices:
        raise _Review("unresolved_decisions", [], choices)
    if not picked and not s["status"]["can_end"]:
        raise _Review("cannot_end", True, False)
    result.update(
        status="waiting" if prior else "ready",
        max_advance=min(1 if brief.target else 20, brief.until - turn + 1),
        plan=None if prior else plan.model_dump(exclude_defaults=True),
        alternatives=sorted(alternate),
    )


def compile_strategy(
    snapshot: dict,
    strategy: dict,
    *,
    available_builds: dict[int, list[str]] | None = None,
) -> dict:
    """Return a candidate Plan or a fail-closed decision without changing the inputs."""
    result = {
        "snapshot_id": None,
        "status": "review",
        "plan": None,
        "review": [],
        "needs_review": False,
        "progress": None,
        "max_advance": 0,
        "alternatives": [],
    }
    try:
        s = unpack_panels(snapshot)
        result["snapshot_id"] = s["snapshot_id"]
        brief = Strategy.model_validate(strategy)
        _compile(s, brief, available_builds or {}, result)
    except _Review as problem:
        if problem.detail["reason"] == "expired":
            result["status"] = "expired"
        result["review"].append(problem.detail)
    except (AttributeError, KeyError, ValueError, TypeError) as exc:
        error = (
            exc.errors(include_input=False)[0]["msg"]
            if isinstance(exc, ValidationError)
            else type(exc).__name__
        )
        result["review"].append(
            _Review("invalid_input", "complete snapshot and valid brief", error).detail
        )
    result["needs_review"] = bool(result["review"])
    return result


def quiet_handoff(result: dict, original_turn: int) -> bool:
    """Allow a *new*, unreviewed batch after one verified turn only.

    Never carry a risk approval forward. A false return requires inspection.
    Check the inline snapshot before considering any follow-on request.
    """
    s = result.get("snapshot") or {}
    game = s.get("game") or {}
    return (
        result.get("ok") is True
        and not result.get("replayed")
        and not result.get("error")
        and result.get("stop") == "limit"
        and result.get("events") == []
        and result.get("needs_replan") is False
        and result.get("advanced") == 1
        and result.get("from_turn") == original_turn
        and result.get("turn") == s.get("turn") == original_turn + 1
        and s.get("ok") is True
        and bool(s.get("snapshot_id") and s.get("state_hash"))
        and all(s[k] == result.get(k) for k in ("snapshot_id", "state_hash"))
        and game.get("active") is True
        and game.get("multiplayer") is False
        and game.get("outcome") == ""
        and s.get("events") == []
        and s.get("threats") == []
        and s.get("needs_replan") is False
        and not s.get("review_token")
        and "pending" in s
        and s["pending"] is None
        and "tasks" in s
    )


def _incoming_rows(
    rows: list[str], expected_mode: str
) -> tuple[list[list[str]], str, str] | None:
    """Validate the single incoming UI session before interpreting its choices."""
    if type(rows) is not list:
        return None
    if any(
        type(line) is not str or re.search(r"[\x00-\x1f\x7f]", line) for line in rows
    ):
        return None
    fields = [line.split("|") for line in rows]
    dialogs = [row for row in fields if row[0] == "dialog"]
    if len(dialogs) != 1 or len(dialogs[0]) != 6:
        return None
    _, player, session, source, civ, mode = dialogs[0]
    if (
        mode != expected_mode
        or source != player
        or not re.fullmatch(r"[1-9][0-9]?", player)
        or int(player) > 62
        or not re.fullmatch(r"0|[1-9][0-9]{0,9}", session)
        or int(session) > 2**31 - 1
        or not re.fullmatch(r"CIVILIZATION_[A-Z0-9_]+", civ)
    ):
        return None

    return fields, player, session


def routine_reply(
    rows: list[str],
    *,
    welcome: bool = False,
    delegation: bool = False,
    embassy: bool = False,
) -> dict | None:
    """Suggest one visible reply in a single incoming conversation, or defer.

    Pass all rows from the same fresh UI read. The caller must recheck the
    session and enabled buttons before acting. No UI or risk approval here.
    """
    if any(type(flag) is not bool for flag in (welcome, delegation, embassy)):
        return None
    incoming = _incoming_rows(rows, "conversation")
    if incoming is None:
        return None
    fields, player, session = incoming
    buttons = set()
    choices = {}
    message_seen = False
    for row in fields:
        match row:
            case ["dialog", *_]:
                continue
            case ["message", text] if text.strip() and not message_seen:
                message_seen = True
            case ["button", title] if title.strip() and title not in buttons:
                buttons.add(title)
            case ["choice", other, sid, kind, response, title]:
                key = (kind, response)
                if (other, sid) != (player, session) or key in choices:
                    return None
                choices[key] = title
            case _:
                return None
    if len(buttons) != len(choices) or buttons != set(choices.values()):
        return None

    keys = choices.keys()
    goodbye = ("GOODBYE", "EXIT")
    accept = ("DELEGATION_FROM_AI", "POSITIVE")
    decline = ("DELEGATION_FROM_AI", "NEGATIVE")
    selected = None
    if keys == {goodbye}:
        selected = goodbye
    elif delegation and keys in (
        {accept},
        {accept, decline},
        {accept, decline, goodbye},
    ):
        selected = accept
    elif embassy and keys == {
        ("EMBASSY_FROM_AI", "POSITIVE"),
        ("EMBASSY_FROM_AI", "NEGATIVE"),
        goodbye,
    }:
        selected = ("EMBASSY_FROM_AI", "POSITIVE")
    elif welcome:
        for state in ("FIRST_MEET_GREETING", "FIRST_MEET_VISIT_RECIPIENT"):
            greet = (state, "POSITIVE")
            if keys in ({greet}, {greet, (state, "EXIT")}):
                selected = greet
                break
    if selected is None:
        return None
    return {
        "player_id": int(player),
        "session_id": int(session),
        "state": selected[0],
        "response": selected[1],
    }


def decline_reserve_offer(
    rows: list[str], reserves: dict[str, int], stock: dict[str, int]
) -> dict | None:
    """Suggest declining a sale below player 0's explicit reserve. Never accept.

    The caller must recheck the exact terms, parties, ordinary deal controls
    and current stock at dispatch. None always means defer to the player.
    """
    incoming = _incoming_rows(rows, "deal")
    if incoming is None or len(rows) != 3:
        return None
    fields, player, session = incoming
    parts = {row[0]: row for row in fields}
    offer, choice = parts.get("offer", []), parts.get("choice", [])
    if (
        len(offer) != 4
        or offer[3] != "true"
        or len(choice) != 6
        or choice[1:5] != [player, session, "INCOMING_DEAL", "NEGATIVE"]
        or (offer[2], choice[5])
        not in {("成交", "拒绝交易"), ("Accept Deal", "Refuse Deal")}
    ):
        return None
    # Match the adapter's complete sorted signature without rewriting any terms.
    terms = offer[1]
    match = re.fullmatch(
        r"0_(RESOURCE_(?:IRON|HORSES|COAL|ALUMINUM|OIL))_([1-9][0-9]{0,9})_0,"
        rf"(?:{player}_borders_0_30,)?{player}_gold_"
        r"([1-9][0-9]{0,9})_(0|30)"
        rf"(?:,{player}_gold_([1-9][0-9]{{0,9}})_(0|30))?",
        terms,
    )
    if not match:
        return None
    resource, quantity, gold, period, second, period2 = match.groups()
    if second and (period == period2 or terms.split(",") != sorted(terms.split(","))):
        return None
    if max(int(gold), int(second or 0)) > 2**31 - 1:
        return None
    for balances in (stock, reserves):
        if type(balances) is not dict or resource not in balances:
            return None
        n = balances[resource]
        if type(n) is not int or not 0 <= n <= 2**31 - 1:
            return None
    remaining = stock[resource] - int(quantity)
    if not 0 <= remaining < reserves[resource]:
        return None
    return {"player_id": int(player), "session_id": int(session), "terms": terms}


def _hex_steps(a, b, game):
    """Civ's odd-row offsets, including the horizontal map seam."""
    dx = a[0] - a[1] // 2 - b[0] + b[1] // 2
    dy = a[1] - b[1]
    w = game["width"]
    return min(
        max(abs(x), abs(dy), abs(x + dy))
        for x in ((dx - w, dx, dx + w) if game["wrap_x"] else (dx,))
    )


def builder_waypoint(
    result: dict, fresh: dict, rows: list[str], *, allow_short_wait: bool = False
) -> dict | None:
    """Suggest one guarded waypoint after a verified, incomplete builder move.

    Pass the interrupted advance, a fresh full visible map, then the player's
    reachable hexes at that snapshot. Never infer reachability from terrain.
    A single immediate move leaves the approved FIFO goal in place. The caller
    must submit through execute_turn_plan using the fresh handle, so the engine
    rechecks the entire visible path and confirms the actual destination.
    """
    try:
        s = unpack_panels(fresh)
        g = s["game"]
        events = result["events"]
        if (
            result["ok"] is not True
            or result.get("error")
            or result.get("replayed")
            or result["stop"] != "event"
            or len(events) != 1
            or events[0]["type"] != "movement_review"
            or result["turn"] != s["turn"]
            or result["state_hash"] != s["state_hash"]
            or not s["snapshot_id"]
            or s["ok"] is not True
            or s.get("replayed")
            or s["events"]
            or s["needs_replan"] is not False
            or s["pending"] is not None
            or s.get("review_token")
            or s["threats"]
            or s["status"]["sent"]
            or s["map"]["full"] is not True
            or critical(_view(s))
            or any(b not in _ROUTINE for b in s["blockers"])
        ):
            return None
        event = events[0]
        uid = event["unit_id"]
        (unit,) = [u for u in s["units"] if u["id"] == uid]
        here = unit["x"], unit["y"]
        head = next(
            Task.model_validate(t) for t in s["tasks"] if t.get("unit_id") == uid
        )
        goal = head.x, head.y
        if (
            unit["type"] != "UNIT_BUILDER"
            or unit["ready"] is not True
            or unit["hp"] != unit["max_hp"]
            or unit["charges"] <= 0
            or not unit["moves"] > 0
            or unit["moves"] != event["moves"]
            or list(here) != event["at"]
            or list(goal) != event["target"]
            or head.id != event["task"]
            or head.action != "move"
            or (head.start_turn is not None and head.start_turn > s["turn"])
            or (head.deadline is not None and head.deadline < s["turn"])
        ):
            return None
        prefix = f"unit|{uid}|{here[0]}|{here[1]}|"
        if type(rows) is not list or not rows[0].startswith(prefix):
            return None
        moves, ready = rows[0][len(prefix) :].split("|")
        if ready != "true" or float(moves) != unit["moves"]:
            return None
        reachable = set()
        short = rows[-1] == f"short|{goal[0]}|{goal[1]}"
        for row in rows[1:-1] if short else rows[1:]:
            if not re.fullmatch(r"hex\|[0-9]{1,4}\|[0-9]{1,4}", row):
                return None
            _, x, y = row.split("|")
            reachable.add((int(x), int(y)))
        # A reachable goal should have been dispatched already. Don't try twice.
        if goal in reachable or here in reachable:
            return None
        tiles = s["map"]["tiles"]
        owned = {
            (t["x"], t["y"]): t
            for t in tiles
            if t["owner"] == g["player"] and not t["water"] and not t["impassable"]
        }
        if here not in owned or goal not in owned:
            return None
        occupied = {(u["x"], u["y"]) for u in s["units"] + s["contacts"]}
        if goal in occupied:
            return None
        dist = _hex_steps(here, goal, g)
        if short:
            # Require an affirmative direct-path check and the original work
            # item. Absence from a filtered reachability list is insufficient.
            jobs = [
                Task.model_validate(t) for t in s["tasks"] if t.get("unit_id") == uid
            ]
            if (
                allow_short_wait is True
                and dist == 1
                and unit["moves"] < unit["max_moves"]
                and len(jobs) > 1
                and jobs[1].action in {"repair", "improve"}
                and (jobs[1].x, jobs[1].y) == goal
                and all(t.deadline is None or t.deadline > s["turn"] for t in jobs[:2])
            ):
                return {"id": "builder_wait", "action": "skip", "unit_id": uid}
            return None
        # A road or river may put the closest reachable tile one step off
        # the geometric shortest line. Every waypoint must still be closer.
        options = []
        for pos in (reachable & owned.keys()) - occupied:
            remain = _hex_steps(pos, goal, g)
            if 0 < remain < dist and remain + _hex_steps(here, pos, g) <= dist + 1:
                options.append(
                    (remain, _hex_steps(here, pos, g), -owned[pos]["road"], pos)
                )
        if not options:
            return None
        _, _, _, (x, y) = min(options)
        return {"id": "waypoint", "action": "move", "unit_id": uid, "x": x, "y": y}
    except (AttributeError, IndexError, KeyError, ValueError, TypeError, StopIteration):
        return None


class Arrival(_Strict):
    """A single explicitly authorized, charge-pinned use of an owned great person."""

    approved: bool
    unit_id: Entity
    individual_id: int = Field(ge=0, le=2**31 - 1)
    individual: Identifier
    x: Coord
    y: Coord
    charges: int = Field(ge=1, le=128)
    until: Turn


def activation_on_arrival(snapshot: dict, rows: list[str], order: dict) -> dict | None:
    """Match one pending unit decision to a live activation menu. Pure, no dispatch."""
    try:
        s = unpack_panels(snapshot)
        a = Arrival.model_validate(order)
        if (
            not a.approved
            or s["turn"] > a.until
            or s["ok"] is not True
            or not s["snapshot_id"]
            or s.get("replayed")
            or s.get("review_token")
            or s["pending"] is not None
            or s["status"]["sent"]
            or s["threats"]
            or s["events"] != [{"type": "unit_orders", "actor": f"unit:{a.unit_id}"}]
            or any(x.get("unit_id") == a.unit_id for x in s["tasks"])
            or any(x not in _ROUTINE for x in s["blockers"])
            or critical(_view(s))
            or type(rows) is not list
            or rows[:1] != [f"great_people|{s['turn']}"]
            or not a.individual.startswith("GREAT_PERSON_INDIVIDUAL_")
        ):
            return None
        (u,) = [u for u in s["units"] if u["id"] == a.unit_id]
        if (
            u["type"]
            not in {
                "UNIT_GREAT_ENGINEER",
                "UNIT_GREAT_MERCHANT",
                "UNIT_GREAT_SCIENTIST",
            }
            or u["ready"] is not True
            or u["moves"] <= 0
            or (u["x"], u["y"]) != (a.x, a.y)
            or u["hp"] != u["max_hp"]
        ):
            return None
        expected = f"person|{a.unit_id}|{a.individual_id}|{a.individual}|{a.x}|{a.y}|{a.charges}|true|activate"
        if any(
            type(line) is not str
            or not line.startswith(("candidate|", "person|"))
            or re.search(r"[\x00-\x1f\x7f]", line)
            for line in rows[1:]
        ):
            return None
        if [line for line in rows if line.startswith(f"person|{a.unit_id}|")] != [
            expected
        ]:
            return None
        return {
            "unit_id": a.unit_id,
            "individual_id": a.individual_id,
            "from_x": a.x,
            "from_y": a.y,
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def stage_standing_orders(
    previous: dict, current: dict, *, approved: bool = False
) -> dict | None:
    """Prepare ordinary orders, never a turn end, after a reviewed risky turn.

    Require the same queue and war roster. Any new enemy, unit loss, proximity
    alarm, state ambiguity or unresolved choice defers the whole batch.
    Callers still review the resulting board before each risky turn end.
    """
    try:
        last = unpack_panels(previous)
        s = unpack_panels(current)
        if (
            approved is not True
            or not last["review_token"]
            or s.get("review_token")
            or s["turn"] != last["turn"] + 1
            or s["snapshot_id"] == last["snapshot_id"]
            or not s["tasks"]
            or s["tasks"] != last["tasks"]
            or s["state_hash"] == last["state_hash"]
        ):
            return None
        for snap in (last, s):
            if (
                snap["ok"] is not True
                or snap.get("replayed")
                or not snap["snapshot_id"]
                or not snap["state_hash"]
                or snap["pending"] is not None
                or snap["status"]["sent"]
                or snap["game"]["multiplayer"]
                or not snap["game"]["active"]
                or snap["game"]["outcome"]
                or not snap["events"]
                or any(b not in _ROUTINE for b in snap["blockers"])
            ):
                return None
            view = _view(snap)
            if view.threats != snap["threats"]:
                return None
            for event in (*snap["events"], *critical(view)):
                if event["type"] not in {"war", "hostile_units"}:
                    return None
        for key in ("leader", "civ", "player", "width", "height", "wrap_x"):
            if s["game"][key] != last["game"][key]:
                return None
        # A new campaign can have the same civilization, dimensions and actor
        # IDs. The public map cursor also carries the store's campaign scope.
        cursor = re.compile(r"([0-9a-f]{24})\.(0|[1-9][0-9]{0,18})")
        old = cursor.fullmatch(last["map"]["cursor"])
        new = cursor.fullmatch(s["map"]["cursor"])
        if not old or not new or old[1] != new[1] or int(new[2]) < int(old[2]):
            return None

        def wars(snap):
            return {(d["id"], d["civ"]) for d in snap["diplomacy"] if d["war"]}

        if wars(last) != wars(s) or not (wars(s) or s["threats"]):
            return None
        for group in ("cities", "units"):
            if {v["id"] for v in last[group]} != {v["id"] for v in s[group]}:
                return None
            if len({v["id"] for v in s[group]}) != len(s[group]):
                return None
        units = {u["id"]: u for u in s["units"]}
        if any(u["hp"] < u["max_hp"] for u in s["units"]):
            return None
        if any(v not in last["threats"] for v in s["threats"]):
            return None
        if any(v.get("hostile") and v not in s["threats"] for v in s["contacts"]):
            return None
        for enemy in s["threats"]:
            if not enemy["hostile"] or enemy["owner"] != 63:
                return None
            for v in s["cities"] + s["units"]:
                if (
                    _hex_steps((v["x"], v["y"]), (enemy["x"], enemy["y"]), s["game"])
                    <= 4
                ):
                    return None
        tasks = [Task.model_validate(t) for t in s["tasks"]]
        chosen, events = decide(_view(s), tasks)
        if not chosen or events or any(t.depends_on for t in tasks):
            return None
        commands = []
        cancel = []
        for t in chosen:
            if t.action == "skip":
                u = units[t.unit_id]
                if (t.guard_x, t.guard_y) != (u["x"], u["y"]) or t.repeat_until is None:
                    return None
            elif t.action == "production":
                if t.x is not None or not t.item.startswith(("BUILDING_", "PROJECT_")):
                    return None
            elif t.action not in {"research", "civic"}:
                return None
            if t.repeat_until is None or t.repeat_until == s["turn"]:
                cancel.append(t.id)
            commands.append(
                {
                    k: v
                    for k, v in t.model_dump(exclude_defaults=True).items()
                    if k in {"id", "action", "unit_id", "city_id", "item"}
                }
            )
        return Plan(
            plan_id="stage_" + digest([s["snapshot_id"], commands]),
            commands=commands,
            cancel=cancel,
        ).model_dump(exclude_defaults=True)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def reviewed_settlement(
    snapshot: dict, *, reviewed_wars: list[int] | None = None
) -> bool:
    """Match a previously reviewed war roster during a submitted turn only."""
    try:
        if (
            type(reviewed_wars) is not list
            or not reviewed_wars
            or any(type(i) is not int or not 0 <= i <= 62 for i in reviewed_wars)
            or len(set(reviewed_wars)) != len(reviewed_wars)
        ):
            return False
        s = unpack_panels(snapshot)
        game, status = s["game"], s["status"]
        if (
            s["ok"] is not True
            or s.get("replayed")
            or s.get("error")
            or not s["snapshot_id"]
            or not s["state_hash"]
            or s["pending"] is not None
            or game["multiplayer"] is not False
            or game["outcome"] != ""
            or game["active"] is not False
            or game["player"] in reviewed_wars
            or status["sent"] is not True
            or status["congress"] is not False
            or type(status["diplomacy"]) is not bool
        ):
            return False
        players = s["diplomacy"]
        if any(type(d["war"]) is not bool or type(d["id"]) is not int for d in players):
            return False
        if len({d["id"] for d in players}) != len(players):
            return False
        if set(reviewed_wars) != {d["id"] for d in players if d["war"]}:
            return False
        wars = []
        for event in s["events"]:
            if event["type"] == "war":
                ids = event["players"]
                if type(ids) is not list or any(type(i) is not int for i in ids):
                    return False
                wars.append(sorted(ids))
            elif event["type"] not in {"inactive_turn", "diplomacy", "hostile_units"}:
                return False
        return wars == [sorted(reviewed_wars)]
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def reviewed_goodbye(
    snapshot: dict, rows: list[str], *, reviewed_wars: list[int] | None = None
) -> dict | None:
    """Acknowledge only a third-party single-exit greeting. Never choose a deal."""
    if not reviewed_settlement(snapshot, reviewed_wars=reviewed_wars):
        return None
    reply = routine_reply(rows)
    if not reply or reply["state"] != "GOODBYE" or reply["response"] != "EXIT":
        return None
    s = unpack_panels(snapshot)
    if not s["status"]["diplomacy"] or not any(
        e["type"] == "diplomacy" for e in s["events"]
    ):
        return None
    for d in s["diplomacy"]:
        if (
            d["id"] == reply["player_id"]
            and d["id"] != s["game"]["player"]
            and d["war"] is False
            and d.get("major") is True
            and d.get("session") is True
            and f"dialog|{d['id']}|{reply['session_id']}|{d['id']}|{d.get('civ')}|conversation"
            in rows
        ):
            return reply
    return None


def decision_brief(snapshot: dict) -> dict:
    """Explain a stopped queue without issuing commands or granting approval.

    A summary may omit map rows. Preserve all server events and distinguish
    missing local evidence from a failed visibility check on a full snapshot.
    Menu names are hints for a read-only client, never dispatch instructions.
    """
    s = unpack_panels(snapshot)
    events = list(s.get("events", []))
    result = {"due": [], "events": events, "map_checks": [], "menus": []}
    if (
        s.get("ok") is not True
        or s.get("replayed")
        or s.get("error")
        or s.get("pending", True) is not None
        or not s.get("snapshot_id")
        or s["game"]["multiplayer"] is not False
        or s["game"]["outcome"]
        or s["status"]["congress"] is not False
        or any(e["type"] == "performance_pause" for e in events)
    ):
        return result
    active, sent = s["game"]["active"], s["status"]["sent"]
    if s["status"]["diplomacy"] is True:
        # A live dialog can interrupt either the player's turn or settlement.
        if (active is True and sent is False) or (active is False and sent is True):
            result["menus"].append("dialogs")
        return result
    if active is not True or sent is not False or s["status"]["diplomacy"] is not False:
        return result
    view = _view(s)
    chosen, issues = decide(view, [Task.model_validate(t) for t in s["tasks"]])
    result["due"] = [v.id for v in chosen]
    if s["map"].get("full") is not True:
        result["map_checks"] = [
            v.id for v in chosen if v.x is not None and not view.at(v.x, v.y)
        ]
    unknown = {f"{tid}:not_visible" for tid in result["map_checks"]}
    # The server validates a batch only up to its first error. A summary can
    # stop at a missing tile before a later, independently invalid order.
    if unknown:
        for task in chosen[1:]:
            if reason := validate(view, [task]):
                issues.append({"type": "plan_invalid", "reason": reason})
    for issue in issues:
        if issue["type"] == "plan_invalid" and issue.get("reason") in unknown:
            continue
        if issue not in events:
            events.append(issue)
    reasons = set(s["blockers"]) | {s["status"]["first"]}
    reasons.update(
        e.get("reason") for e in events if e["type"] in {"notification", "blocker"}
    )
    if s["threats"]:
        result["menus"].append("defense_ui")
    for code, name in (
        ("COMMEMORATION_AVAILABLE", "dedications"),
        ("CLAIM_GREAT_PERSON", "great_people"),
        ("GIVE_INFLUENCE_TOKEN", "envoys"),
        ("FILL_CIVIC_SLOT", "policies"),
    ):
        if reasons.intersection({f"ENDTURN_BLOCKING_{code}", f"NOTIFICATION_{code}"}):
            result["menus"].append(name)
    return result
