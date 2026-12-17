"""Correlated InGame frames. A broken reply is never a reason to resend an order."""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from civ_mcp import tuner_client
from civ_mcp.connection import LuaError, _parse_output

if TYPE_CHECKING:
    from civ_mcp.connection import GameConnection


@dataclass
class Timing:
    requests: int = 0
    wire_ms: float = 0
    lua_ms: float = 0
    timed: int = 0
    settlement_ms: float = 0
    settled: int = 0
    settlement_attempts: int = 0
    reports: int = 0
    wonders: int = 0
    natural_wonders: int = 0
    projects: int = 0
    bytes_in: int = 0
    bytes_out: int = 0

    def report(self) -> dict:
        return {
            "firetuner_calls": self.requests,
            "firetuner_ms": round(self.wire_ms, 3),
            "lua_ms": round(self.lua_ms, 3)
            if self.timed == self.requests and self.timed
            else None,
            "lua_samples": self.timed,
            "settlement_ms": round(self.settlement_ms, 3)
            if self.settlement_attempts
            else None,
            "settlement_attempts": self.settlement_attempts,
            "disaster_reports": self.reports,
            "wonder_reports": self.wonders,
            "natural_wonder_reports": self.natural_wonders,
            "project_reports": self.projects,
            "settled_turns": self.settled,
            "bytes_sent": self.bytes_out,
            "bytes_received": self.bytes_in,
        }


def frame(body: str, token: str) -> str:
    # GetTickCount is the UI profiler's 100 ns clock. Not UI.GetElapsedTime,
    # which is constant for a whole frame. Some builds do not expose a clock.
    return f"""
local prefix="{token}"
local seq=0
local startTick=GetTickCount and GetTickCount()
local function emit(line)
    seq=seq+1
    print(prefix .. seq .. ":" .. line)
end
local ok,problem=pcall(function()
{body}
end)
local elapsed=-1
if startTick then elapsed=((GetTickCount()-startTick)%4294967296)*0.0001 end
if not ok then print(prefix .. "error:" .. tostring(problem)) end
print(prefix .. "end:" .. seq .. ":" .. tostring(elapsed))
"""


class Channel:
    """Used only inside GameConnection.turn_channel, with the stream lock held."""

    def __init__(self, conn: GameConnection, timing: Timing):
        self.conn = conn
        self.timing = timing

    def target(self, report: bool | str = False) -> int:
        if report is not False:
            if report is True:
                expected = "NaturalDisasterPopup"
            elif report == "wonder":
                expected = "WonderBuiltPopup"
            elif report == "natural":
                expected = "NaturalWonderPopup"
            elif report == "project":
                expected = "ProjectBuiltPopup"
            else:
                raise ValueError("unknown information screen")
            found = [i for i, name in self.conn.lua_states.items() if name == expected]
            if len(found) != 1:
                raise ConnectionError(f"{expected} UI is unavailable")
            return found[0]
        if self.conn.ingame_index is None:
            raise ConnectionError("InGame is unavailable")
        return self.conn.ingame_index

    async def request(
        self, body: str, timeout: float = 6.0, *, report: bool | str = False
    ) -> list[str]:
        conn = self.conn
        if conn.ingame_index is None or not conn._reader or not conn._writer:
            raise ConnectionError("InGame is unavailable")
        token = "CT" + secrets.token_hex(10) + ":"
        payload = f"CMD:{self.target(report)}:{frame(body, token)}"
        timing = self.timing
        lines: list[str] = []
        error = None
        timing.requests += 1
        timing.bytes_out += len(payload.encode()) + 9
        t0 = time.perf_counter()
        try:
            async with asyncio.timeout(timeout):
                await tuner_client.send_message(
                    conn._writer, tuner_client.TAG_COMMAND, payload
                )
                while True:
                    msg = await tuner_client.recv_message(conn._reader)
                    timing.bytes_in += len(msg.payload.encode()) + 9
                    if msg.payload.startswith("ERR:"):
                        raise LuaError(msg.payload)
                    text = _parse_output(msg.payload)
                    if text is None or not text.startswith(token):
                        continue  # Unsolicited output, stale response or trailing ACK.
                    label, sep, value = text[len(token) :].partition(":")
                    if not sep or "\ufffd" in value:
                        raise ConnectionError("Damaged FireTuner frame")
                    if label == "error":
                        error = value
                    elif label == "end":
                        count, _, ms = value.partition(":")
                        if count != str(len(lines)):
                            raise ConnectionError("Incomplete FireTuner frame")
                        if error is not None:
                            raise LuaError(error)
                        elapsed = float(ms)
                        if elapsed >= 0:
                            timing.lua_ms += elapsed
                            timing.timed += 1
                        return lines
                    elif label == str(len(lines) + 1):
                        lines.append(value)
                    else:
                        raise ConnectionError("Unexpected FireTuner sequence")
        except BaseException:
            # A cancelled read may have consumed a partial header. Discard the
            # entire socket and discover the current Lua states on the next call.
            conn._writer.close()
            conn._writer = conn._reader = None
            raise
        finally:
            timing.wire_ms += (time.perf_counter() - t0) * 1000
