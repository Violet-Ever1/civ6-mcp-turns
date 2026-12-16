"""Paired single-player benchmark with the same commands and UI observation budget.

Run from a source checkout. See docs/fast-turns.md before using --play.
The default is read-only. Never loads or deletes a save. Baseline runs use
the unmodified transport at b7b07ea, with the same fair-play adapter and
postconditions. This does NOT run the old omniscient diary/map dump.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import secrets
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from civ_mcp.turns.client import TurnClient
from civ_mcp.turns.state import digest, encode, read_state
from civ_mcp.turns.wire import Channel, frame


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reference_module(root: Path):
    import civ_mcp.tuner_client

    # Assert that neither the archived transport nor its imported helper has drifted.
    expected = {
        "connection": "f90d590baeb878685c6b0bf0f48f3a3daf412e25fb0debaf594072051d278718",
        "tuner_client": "54776d9bb32b81c38e1bbe4793bdeda768cdf956761fb4977c23e25d382bebef",
    }
    source = root / "civ_mcp" / "connection.py"
    for path in (source, Path(civ_mcp.tuner_client.__file__)):
        content = path.read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(content).hexdigest() != expected[path.stem]:
            raise ValueError(f"expected b7b07ea {path.name}")
    spec = importlib.util.spec_from_file_location("_civ_reference", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReferenceChannel(Channel):
    """Same framing, but time the old drain, send, read and drain sequence."""

    def __init__(self, conn, timing):
        self.conn = conn
        self.timing = timing

    async def request(self, body, timeout=6, *, report=False):
        token = "CT" + secrets.token_hex(10) + ":"
        cmd = frame(body, token) + '\nprint("---END---")'
        t0 = time.perf_counter()
        # Call the archived implementation without its automatic retry on
        # socket loss. It is unsafe to replay a potentially executed write.
        index = self.target(report)
        rows = await self.conn._locked_execute(index, cmd, timeout)
        m = self.timing
        m.requests += 1
        m.wire_ms += (time.perf_counter() - t0) * 1000
        m.bytes_out += len(f"CMD:{index}:{cmd}".encode()) + 9
        lines = []
        for line in rows:
            m.bytes_in += len(line.encode()) + len(b"O\0InGame: ") + 9
            if not line.startswith(token):
                continue
            label, _, value = line[len(token) :].partition(":")
            if label == "error":
                raise ValueError(value)
            if label == "end":
                count, _, ms = value.partition(":")
                if int(count) != len(lines):
                    raise ValueError("partial reference frame")
                if float(ms) >= 0:
                    m.timed += 1
                    m.lua_ms += float(ms)
                return lines
            if label != str(len(lines) + 1):
                raise ValueError("bad reference sequence")
            lines.append(value)
        raise ValueError("no reference end marker")


def serve(mode, root):
    from civ_mcp import server
    from civ_mcp.turns import engine

    if mode != "fast":
        original = reference_module(root)

        class ReferenceConnection(original.GameConnection):
            turn_mode = True

            @asynccontextmanager
            async def turn_channel(self, timing):
                async with self._lock:
                    await self._ensure_game_states()
                    yield ReferenceChannel(self, timing)

        server.GameConnection = ReferenceConnection
        if mode == "split":

            async def sections(channel, previous=None):
                return await read_state(channel, previous, split=True)

            engine.read_state = sections
    server.main()


def ensure(test: bool, message: str):
    if not test:
        raise ValueError(message)


async def _measure(args, client: TurnClient, data: dict) -> dict:
    scenario = (
        json.loads(args.scenario.read_text(encoding="utf-8-sig"))
        if args.scenario
        else {}
    )
    # Establish stdio, load Lua tables and prime the map delta in both arms.
    cold = await client.call("get_turn_snapshot")
    ensure(cold.get("ok"), str(cold.get("error")))
    data.update(
        start_hash=cold["state_hash"],
        turn=cold["turn"],
        cold=client.samples[0],
        save_sha256=scenario.get("save_sha256"),
    )
    if args.play:
        ensure(args.mode != "split", "split mode is a read-only microbenchmark")
        ensure(
            scenario.get("save_sha256") == file_hash(args.save), "save hash mismatch"
        )
        ensure(cold["state_hash"] == scenario["start_hash"], "wrong initial state")
        ensure(not cold["pending"] and not cold["tasks"], "pending work")
    t0 = time.perf_counter()
    start = await client.call(
        "get_turn_snapshot", map_mode="full" if args.planner else "summary"
    )
    ensure(
        start.get("state_hash") == cold["state_hash"], "snapshot changed during warmup"
    )
    if args.play:
        plan = scenario["plan"]
        data["plan_hash"] = digest(plan)
        if args.planner:
            from benchmark_planner import planner

            decision = await client.infer(
                planner(start, port=args.port, mode=args.planner, timeout=600)
            )
            data["decision"] = {k: v for k, v in decision.items() if k != "plan"}
            ensure(
                decision["plan"] == plan,
                "planner deviated from reference, no action sent",
            )
            plan = decision["plan"]
        result = await client.call(
            "execute_turn_plan", snapshot_id=start["snapshot_id"], plan=plan
        )
        data.update(orders=result.get("results", []), pending=result.get("pending"))
        ensure(
            result.get("ok") and not result.get("replayed"),
            str(result.get("error", "plan failed")),
        )
        ensure(not result.get("needs_replan"), "unexpected event during plan")
        after = await client.call(
            "advance_until_event",
            snapshot_id=result["snapshot_id"],
            request_id="end-" + secrets.token_hex(8),
            max_turns=scenario["max_turns"],
        )
        data["total_ms"] = round((time.perf_counter() - t0) * 1000, 3)
        data["samples"] = client.samples[1:].copy()
        data.update(
            returned_hash=after.get("state_hash"),
            pending=after.get("pending"),
            error=after.get("error"),
        )
        # Independent re-read after timing. Keep it out of both measurements.
        audit = await client.call("get_turn_snapshot", map_mode="full")
        ensure(audit.get("ok"), "post-play audit failed")
        orders = result["results"] + after.get("results", [])
        events = after.get("events", [])
        data.update(
            end_hash=audit.get("state_hash"),
            advanced=after.get("advanced"),
            orders=orders,
            events=events,
            score=audit["game"]["score"],
            units=[
                [u[k] for k in ("type", "x", "y", "hp", "charges", "activity")]
                for u in audit["units"]
            ],
            cities=[
                [c[k] for k in ("name", "population", "building", "turns")]
                for c in audit["cities"]
            ],
            research=[
                audit["research"][k]
                for k in ("tech", "tech_turns", "civic", "civic_turns")
            ],
            visible=audit["map"]["visible_count"],
            economy=audit["economy"],
            threats=audit["threats"],
            blockers=audit["blockers"],
        )
        checks = {
            "success": bool(
                after.get("ok") and audit.get("ok") and not audit["pending"]
            ),
            "orders": [r["id"] for r in orders] == scenario["expected_orders"]
            and all(r["verified"] for r in orders),
            "end_state": after.get("state_hash")
            == audit.get("state_hash")
            == scenario["end_hash"],
            "audit_turn": after.get("turn")
            == audit["turn"]
            == start["turn"] + scenario["expected_turns"],
            "turns": after.get("advanced") == scenario["expected_turns"],
            "events": set(scenario["expected_events"]) <= {e["type"] for e in events},
            "replan": after.get("needs_replan") == bool(scenario["expected_events"]),
        }
        data.update(checks=checks, passed=all(checks.values()))
    else:
        for _ in range(args.reads - 1):
            sample = await client.call("get_turn_snapshot")
            ensure(
                sample.get("state_hash") == cold["state_hash"],
                "state changed during reads",
            )
        data.update(samples=client.samples[1:], passed=True)
    return data


async def measure(args, client: TurnClient) -> dict:
    """Retain a diagnostic row even if setup, inference or the first wave fails."""
    data = {"mode": args.mode, "passed": False, "planner": args.planner}
    if args.play:
        data["total_ms"] = None
    try:
        return await _measure(args, client, data)
    except Exception as exc:  # noqa: BLE001 - record any failed trial, then fail the CLI
        client.flush_model(data.get("turn"), ok=False)
        data.update(
            passed=False,
            error=f"{type(exc).__name__}: {str(exc)[:250]}",
            samples=client.samples[1:],
            checks={"completed": False},
        )
        return data


async def main(args):
    with tempfile.TemporaryDirectory() as sandbox:
        env = {
            "CIV_MCP_TURN_DB": str(Path(sandbox) / "experiment.sqlite3"),
            "CIV_MCP_FAIR_PLAY": "1",
            "CIV_MCP_DISABLE_LUA": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
        stdio = StdioServerParameters(
            command=sys.executable,
            args=[
                str(Path(__file__).resolve()),
                "--serve",
                "--mode",
                args.mode,
                "--baseline-src",
                str(args.baseline_src.resolve()),
            ],
            env=env,
        )
        async with stdio_client(stdio) as io, ClientSession(*io) as session:
            await session.initialize()
            data = await measure(args, TurnClient(session))
            args.output.parent.mkdir(exist_ok=True, parents=True)
            with args.output.open("a", encoding="utf8") as f:
                print(encode(data), file=f)
            print(
                args.mode,
                data.get("total_ms"),
                data.get("checks"),
                data.get("start_hash"),
                data.get("end_hash"),
                data.get("error"),
                flush=True,
            )
            ensure(data["passed"], "end state mismatch, see raw record")


async def capture_observation(path: Path):
    """Explicitly export a single visible UI frame for local planner tests."""
    from civ_mcp.connection import GameConnection
    from civ_mcp.turns.state import parse, snapshot_chunks
    from civ_mcp.turns.wire import Timing

    conn = GameConnection()
    nonce = secrets.token_hex(12)
    try:
        async with conn.turn_channel(Timing()) as ch:
            rows = await ch.request(snapshot_chunks(nonce)[0])
        s = parse(rows, nonce)
        ensure(
            s.game["active"] and not s.game["multiplayer"],
            "active single-player turn required",
        )
        path.parent.mkdir(exist_ok=True, parents=True)
        with path.open("x", encoding="utf8") as target:
            print("\n".join(rows), file=target)
        print("visible UI capture", s.turn, s.fingerprint)
    finally:
        await conn.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("fast", "wire", "split"), default="fast")
    parser.add_argument("--baseline-src", type=Path, default=Path("../baseline/src"))
    parser.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--reads", type=int, default=5)
    parser.add_argument(
        "--play", action="store_true", help="mutates the already loaded TEST game"
    )
    parser.add_argument("--scenario", type=Path)
    parser.add_argument("--save", type=Path)
    parser.add_argument(
        "--capture",
        type=Path,
        help="Write a private full visible UI frame to a new local file, then exit",
    )
    parser.add_argument(
        "--planner",
        choices=("raw", "compact", "full", "tabular"),
        help="Include an actual constrained local model decision, only with --play",
    )
    parser.add_argument(
        "--port", type=int, default=18086, help="Local model on 127.0.0.1"
    )
    parser.add_argument("--output", type=Path, default=Path("turn-results.jsonl"))
    args = parser.parse_args()
    if args.serve:
        serve(args.mode, args.baseline_src)
    elif args.capture:
        if args.play or args.planner or args.mode != "fast":
            parser.error("capture is a separate read-only operation")
        asyncio.run(capture_observation(args.capture))
    else:
        if args.planner and not args.play:
            parser.error("--planner requires --play")
        if args.play and (not args.scenario or not args.save):
            parser.error("--play requires --scenario and --save")
        if args.reads < 1:
            parser.error("--reads must be positive")
        asyncio.run(main(args))
