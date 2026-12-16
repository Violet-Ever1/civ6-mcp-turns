"""An event-driven local player. All mutations require a fresh game snapshot."""

from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
import time
from typing import Literal

from civ_mcp.connection import GameConnection, LuaError

from .events import critical
from .orders import end_code, order_code, poll_code, receipts, validate, verify
from .plan import Command, Plan, complete_tasks, decide, queue_after, waves
from .state import Cinematic, State, digest, pack_panels, read_state, script
from .store import Store
from .wire import Channel, Timing

log = logging.getLogger(__name__)
MapMode = Literal["summary", "delta", "full"]


class Unconfirmed(Exception):
    """Some requests may already have taken effect. Do not replay them."""


_MILITARY_NOTICES = frozenset(
    {
        "NOTIFICATION_BARBARIANS_SIGHTED",
        "NOTIFICATION_CITY_UNDER_ATTACK",
        "NOTIFICATION_DECLARATION_OF_WAR",
        "NOTIFICATION_WAR_DECLARED",
    }
)


def reviewable(s: State) -> str | None:
    """Authorize exactly one deliberate manual end after a player reviewed risk."""
    if not s.events or s.blockers:
        return None
    for event in s.events:
        if event["type"] in {"war", "hostile_units", "barbarian_camp"}:
            continue
        # The UI may retain a non-blocking military alert for a second turn
        # after the observed threat is gone. Never dismiss it or match by
        # substring. The complete current state still binds the one-turn token.
        if event["type"] == "notification" and event.get("reason") in _MILITARY_NOTICES:
            continue
        return None
    return digest(["review", s.snapshot_id, s.events])


class Turns:
    def __init__(self, conn: GameConnection, store: Store):
        self.conn = conn
        self.store = store
        self.state: State | None = None
        self.lock = asyncio.Lock()

    async def call(self, tool: str, **kwargs) -> dict:
        """Public entry point. Lock the whole read/plan/verify interval."""
        started = time.perf_counter()
        trace = secrets.token_hex(12)
        timing = Timing()
        async with self.lock:
            try:
                async with self.conn.turn_channel(timing) as ch:
                    if tool == "get_turn_snapshot":
                        result = await self.snapshot(ch, **kwargs)
                    elif tool == "execute_turn_plan":
                        result = await self.execute(ch, **kwargs)
                    elif tool == "advance_until_event":
                        result = await self.advance(ch, **kwargs)
                    else:
                        raise ValueError("unknown tool")
            except (
                Cinematic,
                Unconfirmed,
                ValueError,
                LuaError,
                sqlite3.Error,
                OSError,
                EOFError,
            ) as exc:
                # In particular, there is NO automatic resend on timeout.
                pending = None
                if self.state:
                    try:
                        pending = self.store.pending(self.state.scope)
                    except sqlite3.Error:
                        pass
                result = {
                    "ok": False,
                    "needs_replan": True,
                    "error": str(exc) or type(exc).__name__,
                    "pending": pending,
                    "turn": self.state.turn if self.state else None,
                    "recovery": "Read get_turn_snapshot. Reconcile pending orders before acknowledging a request id in a new plan.",
                }
            info = {
                "server_ms": round(1000 * (time.perf_counter() - started), 3),
                **timing.report(),
                "ok": result["ok"],
                "model_ms": None,
                "mcp_ms": None,
            }
            try:
                self.store.sample(trace, tool, self.state, info)
            except sqlite3.Error:
                log.warning("Turn sample not recorded", exc_info=True)
                result["metrics_write_failed"] = True
            return {**result, "metrics": {"trace": trace, **info}}

    async def _read(self, ch: Channel) -> State:
        try:
            s = await read_state(ch, self.state)
        except (ValueError, ConnectionError, EOFError, TimeoutError):
            # Invalidate the delta ticket. No writes in this recovery path.
            if not self.conn.is_connected:
                raise
            s = await read_state(ch)
        return self._adopt(s)

    def _adopt(self, s: State) -> State:
        s.events = self.store.observe(s) + critical(s)
        self.state = s
        return s

    def describe(
        self,
        s: State,
        mode: MapMode = "summary",
        since: str | None = None,
        *,
        finishing: str | None = None,
    ):
        queue = self.store.tasks(s.scope)
        pending = self.store.pending(s.scope)
        if pending and pending["request_id"] == finishing:
            # Only this very request will close in the same journal commit.
            # A failed commit raises and the snapshot is never returned.
            pending = None
        picked, choices = decide(s, queue)
        events = s.events + choices
        return {
            **s.render(),
            "map": self.store.map_view(s, mode, since),
            "review_token": reviewable(s)
            if not choices and not picked and not pending and not s.blockers
            else None,
            "memory": self.store.memory(s.scope),
            "tasks": [t.model_dump(exclude_defaults=True) for t in queue],
            "pending": pending,
            "events": events,
            "needs_replan": bool(events or pending),
        }

    async def snapshot(
        self,
        ch: Channel,
        map_mode: MapMode = "summary",
        since: str | None = None,
        tabular: bool = False,
    ) -> dict:
        state = (
            self._adopt(await read_state(ch))
            if map_mode == "full"
            else await self._read(ch)
        )
        snapshot = self.describe(state, map_mode, since)
        return {"ok": True, **(pack_panels(snapshot) if tabular else snapshot)}

    def _start(
        self, s: State, snapshot_id: str, request_id: str, signature: str
    ) -> dict | None:
        replay = self.store.result(s.scope, request_id, signature)
        if replay is not None:
            return replay
        if s.snapshot_id != snapshot_id:
            return {
                "ok": False,
                "error": "stale_snapshot",
                "needs_replan": True,
                "snapshot": self.describe(s),
            }
        if s.game["multiplayer"] or s.game["outcome"] or not s.game["active"]:
            raise ValueError("single-player active turn required")
        return None

    async def _issue(
        self,
        ch: Channel,
        s: State,
        request: str,
        wave: list[Command],
        results: list[dict],
    ) -> tuple[State, str | None]:
        invalid = validate(s, wave)
        if invalid:
            return s, invalid
        code = order_code(s, wave)
        intents = [c.model_dump(exclude_defaults=True) for c in wave]
        self.store.mark(s, request, intents, results)
        sent = receipts(wave, await ch.request(code))
        if isinstance(sent, str):
            return s, sent
        deadline = time.perf_counter() + 2.0
        previous = s
        while True:
            after = await read_state(ch, previous)
            if (
                after.game_key != s.game_key
                or after.turn != s.turn
                or after.session != s.session
            ):
                raise Unconfirmed("game changed while verifying orders")
            checks = [verify(c, s, after, sent) for c in wave]
            if all(checks) or time.perf_counter() >= deadline:
                break
            previous = after
            await asyncio.sleep(0.04)
        for c, ok in zip(wave, checks, strict=True):
            results.append(
                {
                    "turn": s.turn,
                    "id": c.id,
                    "action": c.action,
                    "verified": ok,
                    **({"arrived_at": list(sent[c.id])} if c.id in sent else {}),
                }
            )
        if not all(checks):
            self.store.mark(
                s,
                request,
                [
                    {**intent, **status}
                    for intent, status in zip(
                        intents, results[-len(wave) :], strict=True
                    )
                ],
                results[: -len(wave)],
            )
            raise Unconfirmed("order did not reach its expected postcondition")
        if previous is not s:
            after.rebase(s)
        for c in wave:
            if (
                c.action == "improve"
                and any(
                    u["id"] == c.unit_id
                    and u["type"] == "UNIT_BUILDER"
                    and u["charges"] == 1
                    for u in s.records["unit"]
                )
                and all(u["id"] != c.unit_id for u in after.records["unit"])
            ):
                after.consumed.add(c.unit_id)
        return self._adopt(after), None

    async def execute(self, ch: Channel, snapshot_id: str, plan: Plan) -> dict:
        s = await self._read(ch)
        key = plan.plan_id
        signature = digest(["plan", snapshot_id, plan.model_dump()])
        if cached := self._start(s, snapshot_id, key, signature):
            return cached
        queue = queue_after(plan, self.store.tasks(s.scope), s.turn)
        layers = waves(plan.commands)
        self.store.begin(s, key, signature, plan.acknowledge)
        results = []
        error = None
        for wave in layers:
            before = s
            s, error = await self._issue(ch, s, key, wave, results)
            if error:
                break
            if any(e not in before.events for e in s.events) or any(
                threat not in before.threats for threat in s.threats
            ):
                error = "event_during_plan"
                break
        verified = {r["id"] for r in results if r["verified"]}
        if not error:
            s.events = critical(s)
        reported = (
            s.events + decide(s, queue if not error else self.store.tasks(s.scope))[1]
        )
        result = {
            "ok": error is None,
            "results": results,
            "events": reported,
            "not_run": [c.id for c in plan.commands if c.id not in verified],
            "needs_replan": bool(error or reported),
        }
        if error:
            result["error"] = error
            self.store.finish(s, key, result)
        else:
            result["queued"] = [t.id for t in queue]
            self.store.finish(s, key, result, queue, plan)
        return result

    async def _settle(
        self, ch: Channel, s: State, request: str, timeout_s: float, results: list[dict]
    ) -> tuple[State, list[dict]]:
        self.store.mark(s, request, [{"action": "end_turn", "from": s.turn}], results)
        started = time.perf_counter()
        ch.timing.settlement_attempts += 1
        try:
            async with asyncio.timeout(timeout_s):
                after, events = await self._wait_for_turn(ch, s)
        except TimeoutError as exc:
            raise Unconfirmed("settlement timed out") from exc
        finally:
            ch.timing.settlement_ms += 1000 * (time.perf_counter() - started)
        if not events:
            ch.timing.settled += 1
        return after, events

    async def _wait_for_turn(self, ch: Channel, s: State) -> tuple[State, list[dict]]:
        response = await ch.request(end_code(s))
        if len(response) == 1 and response[0].startswith("blocked|"):
            return s, [{"type": "turn_blocked", "reason": response[0].split("|")[1]}]
        if response != [f"end|{s.turn}"]:
            raise Unconfirmed("missing end-turn acknowledgement")
        delay = 0.08
        poll = poll_code(s)
        reports = 0
        while True:
            await asyncio.sleep(delay)
            delay = min(0.23, delay * 1.5)
            reply = await ch.request(poll)
            if len(reply) != 1:
                raise Unconfirmed("invalid settlement response")
            status, _, value = reply[0].partition("|")
            if status == "wait":
                continue
            if status == "report" and value in {str(s.turn), str(s.turn + 1)}:
                reports += 1
                if reports > 8:
                    raise Unconfirmed("Repeated disaster reports")
                button = (
                    f"local expectedTurn={s.turn} local expectedPlayer={s.game['player']}\n"
                    + script("report")
                )
                closed = await ch.request(button, report=True)
                if closed == ["closed"]:
                    ch.timing.reports += 1
                elif closed != ["gone"]:
                    raise Unconfirmed("Review the disaster report in game")
                continue
            if status == "stop":
                if value not in (
                    "diplomacy",
                    "world_congress",
                    "turn_blocked",
                    "victory",
                    "defeat",
                    "game_over",
                    "eliminated",
                ):
                    raise Unconfirmed(value)
                interrupted = await read_state(ch, s)
                if (
                    interrupted.game_key != s.game_key
                    or interrupted.session != s.session
                    or interrupted.turn not in (s.turn, s.turn + 1)
                ):
                    raise Unconfirmed("campaign changed during settlement")
                return self._adopt(interrupted), [
                    {"type": value, "during_settlement": True}
                ]
            if status != "active" or value != str(s.turn + 1):
                raise Unconfirmed("unexpected settlement response")
            break
        # Never commit a partial refresh to SQLite. On a live game the UI
        # can report active while yields, promotions and ready units still lag.
        previous = s
        while True:
            after = await read_state(ch, previous)
            if (
                after.turn != s.turn + 1
                or after.game_key != s.game_key
                or after.session != s.session
            ):
                raise Unconfirmed("unexpected campaign after ending turn")
            contradictory = (
                "ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT" in after.blockers
                and not after.records["economy"]["governor_titles"]
            )
            if (
                after.game["active"]
                and not contradictory
                and previous.fingerprint == after.fingerprint
            ):
                # The last delta is relative to a provisional read, while
                # SQLite still reflects the last *committed* turn.
                after.rebase(s)
                return self._adopt(after), []
            previous = after
            await asyncio.sleep(0.12)

    async def advance(
        self,
        ch: Channel,
        snapshot_id: str,
        request_id: str,
        max_turns: int = 5,
        timeout_s: float = 45,
        reviewed_risk: str | None = None,
        decision_snapshot: bool = False,
    ) -> dict:
        if not 1 <= max_turns <= 20 or not 1 <= timeout_s <= 120:
            raise ValueError("turn or timeout limit out of range")
        s = await self._read(ch)
        identity = ["advance", snapshot_id, max_turns, timeout_s, reviewed_risk]
        if decision_snapshot:  # Preserve pre-existing replay signatures.
            identity.append("decision_snapshot")
        signature = digest(identity)
        if cached := self._start(s, snapshot_id, request_id, signature):
            return cached
        queue = self.store.tasks(s.scope)
        if reviewed_risk is not None:
            picked, choices = decide(s, queue)
            if max_turns != 1 or picked or choices or reviewed_risk != reviewable(s):
                raise ValueError(
                    "Review the current threat and finish all orders before a one-turn confirmation"
                )
        self.store.begin(s, request_id, signature)
        start = s.turn
        results = []
        events = []
        while True:
            picked, choices = decide(s, queue)
            events = s.events + choices
            if reviewed_risk is not None and s.turn == start:
                # No local unit/production actions, no unknown blockers and
                # no follow-on turns are allowed on this single-use decision.
                events = []
                reviewed_risk = None
            if events or s.turn - start >= max_turns:
                break
            if len(results) + len(picked) > 256:
                events = [{"type": "order_limit"}]
                break
            if len(picked) > 64:
                picked = picked[:64]
            if picked:
                s, error = await self._issue(ch, s, request_id, picked, results)
                if error:
                    events = [{"type": "plan_invalid", "reason": error}]
                    break
                done = set()
                for t in picked:
                    if t.action == "move":
                        u = next(u for u in s.records["unit"] if u["id"] == t.unit_id)
                        if (u["x"], u["y"]) != (t.x, t.y):
                            continue
                    if t.repeat_until is None or t.repeat_until <= s.turn:
                        done.add(t.id)
                queue = complete_tasks(queue, done)
                self.store.checkpoint(s, request_id, queue, results)
                continue
            if s.blockers or not s.records["status"]["can_end"]:
                events = [{"type": "turn_blocked", "reasons": s.blockers}]
                break
            s, events = await self._settle(ch, s, request_id, timeout_s, results)
            if events:
                break
            self.store.checkpoint(s, request_id, queue, results)

        result = {
            "ok": not any(
                e["type"] in ("plan_invalid", "turn_blocked") for e in events
            ),
            "from_turn": start,
            "advanced": s.turn - start,
            "results": results,
            "events": events,
            "state_hash": s.fingerprint,
            "needs_replan": bool(events),
            "stop": "event" if events else "limit",
            "remaining": [t.id for t in queue],
        }
        if events and decision_snapshot:
            # Use the freshly verified state. The next plan still carries its
            # handle and is independently re-read before any action.
            snapshot = self.describe(s, finishing=request_id)
            snapshot["events"].extend(e for e in events if e not in snapshot["events"])
            result["snapshot"] = {**snapshot, "ok": result["ok"], "needs_replan": True}
        elif events:
            result["snapshot"] = {**s.render(), "memory": self.store.memory(s.scope)}
        self.store.finish(s, request_id, result)
        return result
