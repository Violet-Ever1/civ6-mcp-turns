"""Optional client-side instrumentation for inference and MCP round trips.

The MCP server cannot observe inference time. Measure an actual model awaitable
or leave model_ms null. Never infer that duration from inter-request idle time.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal, TypeVar

from .state import pack_panels

T = TypeVar("T")


def dialog_retry_delay(result: dict, misses: int) -> float | None:
    """Bound read-only polling when a known session has no visible choices.

    `misses` includes this observation. None means stop and inspect the UI.
    A caller must also enforce a wall-clock deadline, validate the live session
    on every probe and discard any prior confirmation after a missed read.
    """
    if (
        type(result) is not dict
        or type(misses) is not int
        or not 1 <= misses <= 64
        or result.get("read") is not True
        or result.get("sent") is not False
        or result.get("replayed")
        or result.get("pending")
        or result.get("events")
    ):
        return None
    rows = result.get("rows")
    if rows == ["dialog|none"]:
        if result.get("ok") is not True or result.get("error"):
            return None
    elif (
        rows
        not in (
            ["reject|diplomacy|conversation_not_visible"],
            ["reject|queued_dialog|conversation_not_visible"],
            ["reject|diplomacy|no_known_session"],
            ["reject|queued_dialog|no_known_session"],
        )
        or result.get("ok") is not False
        or result.get("error") != rows[0]
    ):
        return None
    # Keep the first ~12 seconds responsive even when replies are instant.
    # Only a long run of identical empty probes warrants a slower cadence.
    if misses > 55:
        return 0.34 if misses == 56 else 0.50
    return (0.08, 0.12, 0.18, 0.22)[min(misses - 1, 3)]


class TurnClient:
    def __init__(self, session, output: str | Path | None = None):
        self.session = session
        self.output = Path(output) if output else None
        self.samples: list[dict] = []
        self.model_ms: float | None = None

    async def infer(self, request: Awaitable[T]) -> T:
        started = time.perf_counter()
        try:
            return await request
        finally:
            self.model_ms = (self.model_ms or 0) + 1000 * (
                time.perf_counter() - started
            )

    def _record(self, sample: dict):
        self.samples.append(sample)
        if self.output:
            self.output.parent.mkdir(parents=True, exist_ok=True)
            with self.output.open("a", encoding="utf-8") as out:
                print(json.dumps(sample, separators=(",", ":")), file=out)

    def flush_model(self, turn: int | None = None, *, ok: bool = True):
        """Finish a measured decision when it has no following tool call."""
        if self.model_ms is not None:
            row = {
                "tool": "planner",
                "turn": turn,
                "trace": secrets.token_hex(12),
                "model_ms": round(self.model_ms, 3),
                "settled_turns": 0,
                "mcp_ms": None,
                "mcp_rtt_ms": None,
                "server_ms": None,
                "lua_ms": None,
                "settlement_ms": None,
                "ok": ok,
            }
            self.model_ms = None
            self._record(row)

    async def play(
        self,
        planner: Callable[[dict], Awaitable[dict | None]],
        max_turns: int,
        *,
        batch: int = 5,
        map_mode: Literal["summary", "full"] = "summary",
        tabular: bool = False,
    ) -> dict:
        """Call a model only at decision points. Return on an unresolved event.

        The planner may decline by returning None. It never sees a pending
        write as an invitation to retry. There is no implicit paid API call.
        """
        if not 1 <= batch <= 20 or max_turns < 1 or map_mode not in {"summary", "full"}:
            raise ValueError("invalid turn budget or snapshot mode")
        snapshot = await self.call("get_turn_snapshot", map_mode=map_mode)
        remaining = max_turns
        while snapshot.get("ok") and remaining:
            if (
                snapshot.get("pending")
                or any(
                    e.get("type") == "performance_pause"
                    for e in snapshot.get("events", [])
                )
                or snapshot["game"]["outcome"]
                or not snapshot["game"]["active"]
                or snapshot["game"]["multiplayer"]
            ):
                break
            if snapshot["needs_replan"]:
                try:
                    prompt = pack_panels(snapshot) if tabular else snapshot
                    plan = await self.infer(planner(prompt))
                except BaseException:
                    self.flush_model(snapshot.get("turn"), ok=False)
                    raise
                if plan is None:
                    self.flush_model(snapshot.get("turn"))
                    break
                result = await self.call(
                    "execute_turn_plan", snapshot_id=snapshot["snapshot_id"], plan=plan
                )
                if (
                    not result.get("ok")
                    or result.get("needs_replan")
                    or result.get("replayed")
                ):
                    return result
                key = result["snapshot_id"]
            else:
                key = snapshot["snapshot_id"]
            while remaining:
                result = await self.call(
                    "advance_until_event",
                    snapshot_id=key,
                    request_id=secrets.token_hex(12),
                    max_turns=min(remaining, batch),
                    decision_snapshot=map_mode == "summary",
                )
                if (
                    not result.get("ok")
                    or result.get("replayed")
                    or not result.get("advanced")
                ):
                    return result
                remaining -= result["advanced"]
                if remaining <= 0:
                    return result
                if result["needs_replan"]:
                    inline = result.get("snapshot") or {}
                    if (
                        map_mode == "summary"
                        and inline.get("ok")
                        and inline.get("snapshot_id") == result["snapshot_id"]
                        and inline.get("state_hash") == result["state_hash"]
                        and inline.get("turn") == result["turn"]
                        and {"map", "tasks", "pending", "memory"} <= inline.keys()
                    ):
                        snapshot = inline
                    else:
                        snapshot = await self.call(
                            "get_turn_snapshot", map_mode=map_mode
                        )
                    # Carry transient events such as first contact or damage
                    # across the refresh, even if the next read is quiet.
                    if snapshot.get("ok"):
                        snapshot["needs_replan"] = True
                        snapshot["events"].extend(
                            e for e in result["events"] if e not in snapshot["events"]
                        )
                    break
                key = result["snapshot_id"]
        return snapshot

    async def call(self, tool: str, **arguments: Any) -> dict:
        started = time.perf_counter()
        try:
            result = await self.session.call_tool(tool, arguments)
        except BaseException:
            self.flush_model(ok=False)
            raise
        elapsed = 1000 * (time.perf_counter() - started)
        if result.is_error:
            self.flush_model(ok=False)
            raise RuntimeError(result.content[0].text)
        body = result.structured_content
        if body is None:
            body = json.loads(result.content[0].text)
        if "metrics" in body:
            spans = body["metrics"]
            sample = {
                **spans,
                "tool": tool,
                "turn": body.get("turn"),
                "mcp_rtt_ms": round(elapsed, 3),
                "mcp_ms": round(max(0, elapsed - spans["server_ms"]), 3),
                "model_ms": round(self.model_ms, 3)
                if self.model_ms is not None
                else None,
            }
            self.model_ms = None
            self._record(sample)
        else:
            self.flush_model(body.get("turn"))
        return body
