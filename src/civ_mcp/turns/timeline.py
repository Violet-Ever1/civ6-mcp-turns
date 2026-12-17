"""Optional low-volume, local turn boundaries, including intermediate batch turns.

The observer cannot issue game requests. A failed log must never change order
semantics. Wall and tool intervals are measured on a monotonic clock. Epoch
times allow an independent forecaster to prove a prediction was made in time.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state import State
    from .store import Store
    from .wire import Timing

from .pace import Pace, configured, incomplete_timing

log = logging.getLogger(__name__)


class TurnTimeline:
    """One observer per serialized Turns instance and per output file."""

    def __init__(self):
        name = os.getenv("CIV_MCP_TURN_TRACE")
        self.path = Path(name).expanduser() if name else None
        self.current: dict | None = None
        self.identity = None
        self._busy: float | None = None
        self._settling: float | None = None
        self._settled_ms = 0.0
        self._start_ts: float | None = None
        self._begin = 0.0
        self._server_ms = 0.0
        self._interrupted = False
        self._calls = 0
        self.failed = False
        self.limit = configured()
        self.pace: Pace | None = None
        self.pause: dict | None = None
        self._wire: Timing | None = None
        self._firetuner_ms = self._lua_ms = 0.0
        self._requests = self._timed = 0

    @asynccontextmanager
    async def tool(self, wire: Timing | None = None):
        """Use only while holding the turn lock. Exclude other callers' waits."""
        if not self.path:
            yield
            return
        if self._busy is not None:
            raise RuntimeError("nested turn trace")
        self._busy = time.monotonic()
        self._wire = wire
        self._wire_base = self._meter()
        self._calls += 1
        try:
            yield
        finally:
            self._charge(time.monotonic())
            self._busy = None
            self._wire = None

    def _meter(self):
        w = self._wire
        if w is None:
            return 0.0, 0.0, 0, 0
        return w.wire_ms, w.lua_ms, w.requests, w.timed

    def _charge(self, now: float):
        if self._busy is not None:
            self._server_ms += 1000 * max(0.0, now - self._busy)
            self._busy = now
            current = self._meter()
            self._firetuner_ms += current[0] - self._wire_base[0]
            self._lua_ms += current[1] - self._wire_base[1]
            self._requests += current[2] - self._wire_base[2]
            self._timed += current[3] - self._wire_base[3]
            self._wire_base = current

    def _write(self, event):
        path = self.path
        if not path:
            return
        try:
            if path.suffix.lower() != ".jsonl" or path.is_symlink():
                raise ValueError("use a regular JSONL file")
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(
                    json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n"
                )
        except (OSError, ValueError):
            self._fail()

    def _fail(self):
        log.warning("Turn timeline unavailable")
        self.failed = True
        if self.limit:
            self.pause = {"type": "performance_pause", "reason": "monitor_unavailable"}
        self.path = None

    def interruption(self, reason: str):
        """Emit only the timing and kind of a verified, player-visible interruption."""
        if (
            self.current
            and self.path
            and reason
            in {
                "diplomacy",
                "disaster",
                "wonder",
                "natural",
                "project",
                "world_congress",
                "turn_blocked",
            }
        ):
            self._write(
                {
                    **self.current,
                    "kind": "interruption",
                    "ts": time.time(),
                    "reason": reason,
                }
            )

    def start_settlement(self):
        if self.path:
            self._settling = time.monotonic()
            if self._start_ts is None:
                self._start_ts = time.time()

    def finish_settlement(self, interrupted: bool):
        if self._settling is not None:
            self._settled_ms += 1000 * max(0.0, time.monotonic() - self._settling)
            self._interrupted |= interrupted
            self._settling = None

    def observe(self, s: State, store: Store, *, settled: bool = False):
        """Only stable, adopted UI states reach here, never speculative polls."""
        if not self.path or self._settling is not None:
            return
        try:
            if self.limit and self.pace is None:
                self.pace = Pace(store.db, self.limit)
            self._boundary(s, store, settled)
            if self.pace and not self.failed:
                self.pause = self.pace.event(s.scope)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, RuntimeError):
            # This optional observer must never transform a successful write
            # into an ambiguous result (including after database failures).
            self._fail()

    def _boundary(self, s: State, store: Store, settled: bool):
        key = (s.scope, s.session, s.turn)
        terminal = bool(s.game["outcome"])
        unavailable = s.game["multiplayer"] or not s.game["active"]
        if (
            not terminal
            and self.identity is not None
            and key[0] == self.identity[0]
            and key[2] == self.identity[2]
            and key[1] != self.identity[1]
        ):
            # Store.observe retained this scope only after an exact reload.
            # Do not emit a spurious turn_end or reset a delay budget.
            self.identity = key
            self._interrupted = True
            if self.current:
                self.current.update(partial=True, recovered=True)
        if not terminal and (unavailable or key == self.identity):
            if unavailable:
                self._interrupted = True
            return
        now = time.monotonic()
        ts = time.time()
        self._charge(now)
        if self.identity is not None and key[0] != self.identity[0]:
            # Switching games or forking a divergent save is not a completion.
            # Leave the old trace open for an exact reattachment.
            self.current = None
            self.identity = None
        if self.pace and self.identity is None and not terminal:
            recovered = self.pace.recover_previous(s.scope, s.session, s.turn, ts)
            if recovered is not None:
                self._write(recovered)
        prev = self.identity
        continuous = (
            prev is not None
            and key[:2] == prev[:2]
            and key[2] == prev[2] + 1
            and settled
        )
        if self.current is not None:
            wall = max(0.0, 1000 * (now - self._begin))
            measured = min(self._server_ms, wall)
            abnormal = self._interrupted or not continuous or self._start_ts is None
            end = {
                **self.current,
                "kind": "turn_end",
                "ts": ts,
                "wall_ms": round(wall, 3),
                "settlement_begin_ts": self._start_ts,
                "settlement_ms": round(self._settled_ms, 3)
                if self._start_ts is not None
                else None,
                "server_ms": round(measured, 3),
                "firetuner_ms": round(self._firetuner_ms, 3),
                "firetuner_calls": self._requests,
                "lua_ms": round(self._lua_ms, 3)
                if self._requests and self._requests == self._timed
                else None,
                "mcp_rtt_ms": None,
                "other_wait_ms": round(wall - measured, 3),
                "tool_calls": self._calls,
                "interrupted": abnormal,
                "terminal": terminal,
            }
            if self.current.get("recovered"):
                end.update(incomplete_timing())
            if self.pace:
                following = (
                    prev is not None and key[:2] == prev[:2] and key[2] == prev[2] + 1
                )
                self.pace.finish(prev[0], end, continued=following or terminal)
            self._write(end)
        self.current = None
        self.identity = None
        if terminal or unavailable or not self.path:
            return
        from .plan import decide

        tasks = store.tasks(s.scope)
        picked, decisions = decide(s, tasks)
        self.current = {"id": secrets.token_hex(12), "turn": s.turn, "replay": False}
        self.identity = key
        self._begin = now
        self._firetuner_ms = self._lua_ms = 0.0
        self._requests = self._timed = 0
        self._server_ms = 0.0
        self._calls = int(self._busy is not None)
        self._settled_ms = 0.0
        self._start_ts = None
        # The first observation or a loaded game may begin partway through
        # the turn. Report its measurements but exclude it from prediction scores.
        self._interrupted = not continuous
        begin = {
            **self.current,
            "kind": "turn_begin",
            "ts": ts,
            "cities": len(s.records["city"]),
            "units": len(s.records["unit"]),
            "ready_units": sum(bool(u["ready"]) for u in s.records["unit"]),
            "tasks": len(tasks),
            "due": len(picked),
            "decisions": len(s.events) + len(decisions),
            "threats": len(s.threats),
            "partial": not continuous,
        }
        if self.pace:
            ident, started, budget = self.pace.begin(s.scope, s.session, begin)
            if ident != begin["id"]:
                # Rejoin the original interval without writing a second start
                # or counting time spent stopped as game settlement.
                if ts < started:
                    raise ValueError("invalid clock on restart")
                self.current.update(id=ident, partial=True, recovered=True)
                self._begin = now - (ts - started)
                self._interrupted = True
                return
            begin["delay_budget_ms"] = budget
        self._write(begin)
