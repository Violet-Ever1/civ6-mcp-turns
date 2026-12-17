"""Read local turn JSONL as an independent process. Never issue game orders.

See docs/MONITOR.md for live monitoring, input fields and timing boundaries.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import re
import stat
import statistics
import time
from collections import Counter, defaultdict, deque
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

TOOLS = {
    "get_turn_snapshot",
    "execute_turn_plan",
    "advance_until_event",
    "get_turn_metrics",
    "planner",
    "player_choice",
}
SPANS = (
    "model_ms",
    "mcp_rtt_ms",
    "mcp_ms",
    "server_ms",
    "firetuner_ms",
    "lua_ms",
    "settlement_ms",
)
COUNTS = (
    "turn",
    "advanced",
    "settled_turns",
    "firetuner_calls",
    "bytes_sent",
    "bytes_received",
)
EVENTS = {
    "war",
    "hostile_units",
    "governor",
    "plan_invalid",
    "turn_blocked",
    "unit_orders",
    "production_choice",
    "research_choice",
    "game_over",
    "new_timeline",
    "diplomacy",
    "world_congress",
}
ADVICE = {
    "normal": "继续观察同类请求的延迟分布。",
    "decision": "已到决策点，检查事件后再规划，保留阻塞条件。",
    "recover": "先查看最新快照和未确认请求，核对结果后再恢复，切勿自动重发。",
    "verify": "核对指令前置条件、执行结果、存档和状态一致性，暂停速度结论。",
    "model": "检查输入长度、生成长度和模型调用次数，保留威胁与决策信息。",
    "mcp": "对比同档精简响应与原响应，检查序列化和客户端排队时间。",
    "lua": "检查可见格查询量和重复计算，保留视野限制与结果复核。",
    "tuner": "检查 FireTuner 往返次数和重连，优先合并独立读取。",
    "settlement": "结算时间含轮询与稳定性复核。检查阻塞提示，保留新回合校验。",
    "server": "检查服务端锁等待、存储耗时和本地调度开销。",
}
MAX_LINE = 4 * 1024 * 1024
MAX_BATCH = 500


def _number(value, integer=False):
    if value is None:
        return None
    if (
        type(value) not in ((int,) if integer else (int, float))
        or not 0 <= value < 1e12
    ):
        raise ValueError("invalid metric")
    return value


def _decode(line: bytes) -> list[dict]:
    data = json.loads(line.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise TypeError("expected JSON object")
    rows = data.get("samples", [data])
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BATCH:
        raise ValueError("invalid trace batch")
    if not all(isinstance(r, dict) for r in rows):
        raise ValueError("invalid trace")
    # Preserve the scenario-level audit once, on the final sample only.
    if "samples" in data:
        for row in rows:
            row.setdefault("mode", data.get("mode"))
        rows[-1] = {
            **rows[-1],
            **{
                k: data[k]
                for k in ("checks", "passed", "events", "advanced")
                if k in data
            },
        }
    return rows


def _normalize(raw: dict) -> dict:
    data = raw.get("metrics", {})
    if not isinstance(data, dict):
        raise TypeError("invalid metrics")
    r = {**data, **raw}
    for key in ("ok", "verified", "passed", "needs_replan", "replayed"):
        if key in r and r[key] is not None and not isinstance(r[key], bool):
            raise TypeError("invalid boolean")
    if not isinstance(r.get("tool"), str) and not (data or "ok" in r or "error" in r):
        raise ValueError("unknown record")
    result = {key: _number(r.get(key), key in COUNTS) for key in (*SPANS, *COUNTS)}
    result["tool"] = (
        r["tool"] if isinstance(r.get("tool"), str) and r["tool"] in TOOLS else "other"
    )
    result["mode"] = (
        r.get("mode") if r.get("mode") in ("fast", "wire", "split") else "live"
    )
    trace = r.get("trace")
    if isinstance(trace, str) and trace:
        result["trace"] = (
            trace
            if re.fullmatch("[a-f0-9]{24}", trace)
            else hashlib.sha256(trace.encode()).hexdigest()[:24]
        )
    events = r.get("events") or []
    checks = r.get("checks") or {}
    orders = r.get("results") or []
    if (
        not isinstance(events, list)
        or not isinstance(checks, dict)
        or not isinstance(orders, list)
    ):
        raise TypeError("invalid outcome")
    labels = [e.get("type") if isinstance(e, dict) else e for e in events]
    if any(not isinstance(label, str) for label in labels):
        raise ValueError("invalid event")
    result["events"] = sorted({e if e in EVENTS else "other" for e in labels})
    if (
        "pending" in r
        and r["pending"] is not None
        and not isinstance(r["pending"], (bool, dict))
    ):
        raise TypeError("invalid pending state")
    result["pending"] = (
        (isinstance(r["pending"], dict) or r["pending"] is True)
        if "pending" in r
        else None
    )
    result["failed"] = bool(r.get("error")) or r.get("ok") is False
    result["invalid"] = (
        r.get("verified") is False
        or r.get("passed") is False
        or bool(r.get("not_run"))
        or any(v is False for v in checks.values())
        or any(isinstance(o, dict) and o.get("verified") is False for o in orders)
        or "plan_invalid" in labels
    )
    result["decision"] = bool(
        labels or r.get("needs_replan") or r.get("stop") == "event"
    )
    result["replayed"] = bool(r.get("replayed"))
    return result


def _profile(r: dict) -> str:
    rtt = r["mcp_rtt_ms"] or r["server_ms"] or 0
    if (r["model_ms"] or 0) >= max(100, rtt):
        return "model"
    # Durations overlap. Compare fractions instead of summing them.
    if rtt < 100:
        return "normal"
    if (r["mcp_ms"] or 0) >= 0.5 * rtt:
        return "mcp"
    if (r["settlement_ms"] or 0) >= 0.5 * rtt:
        return "settlement"
    if (r["lua_ms"] or 0) >= 0.5 * rtt:
        return "lua"
    if (r["firetuner_ms"] or 0) >= 0.5 * rtt:
        return "tuner"
    return "server" if r["server_ms"] is not None else "normal"


def _stats(xs) -> dict:
    xs = sorted(xs)
    return {
        "n": len(xs),
        "p50": round(statistics.median(xs), 3),
        "p95": xs[math.ceil(len(xs) * 0.95) - 1],
    }


class Rules:
    """Bounded rolling baselines per tool. No model output changes these."""

    def __init__(self, window=60):
        self.hist = defaultdict(lambda: deque(maxlen=window))
        self.spans = defaultdict(lambda: deque(maxlen=window))
        self.pending = False
        self.incidents = Counter()
        self.counts = Counter()
        self.tools = Counter()
        self.bottlenecks = Counter()
        self.empty = 0

    def inspect(self, r: dict) -> dict:
        self.counts["samples"] += 1
        tool = r["tool"]
        self.tools[tool] += 1
        flags = []
        for name in SPANS:
            if r[name] is not None:
                self.spans[(tool, name)].append(r[name])
        if r["pending"] is True:
            self.pending = True
        elif r["pending"] is False and not r["failed"] and self.pending:
            self.pending = False
            self.counts["pending_cleared"] += 1
        if self.pending:
            flags.append("unconfirmed")
        if r["failed"]:
            flags.append("request_failed")
        if r["invalid"]:
            flags.append("verification_failed")
        if r["decision"]:
            self.counts["decision_points"] += 1
        if r["replayed"]:
            self.counts["replays"] += 1
        if tool == "advance_until_event" and not r["replayed"]:
            if r["advanced"] == 0 and not r["decision"] and not flags:
                self.empty += 1
                if self.empty >= 2:
                    flags.append("no_progress")
            else:
                self.empty = 0
        problem = bool(flags)
        settled = r["settled_turns"] or 0
        if not r["replayed"]:
            self.counts["settled_turns"] += settled
        profile = _profile(r)
        self.bottlenecks[profile] += 1
        span = r["model_ms"] if tool == "planner" else r["mcp_rtt_ms"]
        if span is None:
            span = r["server_ms"]
        key = (r["mode"], tool, settled > 0)
        history = self.hist[key]
        ratio = None
        if span is not None and not r["replayed"] and not problem:
            unit = span / max(1, settled)
            if len(history) >= 5:
                baseline = max(1, statistics.median(history))
                ratio = round(unit / baseline, 2)
                if unit >= baseline * 2.5 and unit - baseline >= 200:
                    flags.append("latency_spike")
            history.append(unit)
        self.incidents.update(flags)
        severity = (
            "error"
            if problem
            else "warning"
            if flags
            else "decision"
            if r["decision"]
            else "ok"
        )
        self.counts[severity] += 1
        focus = (
            "recover"
            if self.pending or r["failed"]
            else "verify"
            if problem
            else "decision"
            if r["decision"]
            else profile
        )
        return {
            **r,
            "pending_active": self.pending,
            "severity": severity,
            "flags": flags,
            "baseline_ratio": ratio,
            "profile": profile,
            "focus": focus,
            "advice": ADVICE[focus],
        }

    def summary(self):
        return {
            "counts": dict(self.counts),
            "incidents": dict(self.incidents),
            "tools": dict(self.tools),
            "profiles": dict(self.bottlenecks),
            "pending_active": self.pending,
            "rolling_ms": {
                f"{tool}.{name}": _stats(xs) for (tool, name), xs in self.spans.items()
            },
        }


# Fixed synthetic examples teach priority without disclosing a real trace.
_EXAMPLES = [
    ("game settlement 4600ms; FireTuner 940ms", "settlement"),
    ("planner model 1523ms; server 780ms", "model"),
    ("FireTuner 380ms; server 201ms", "tuner"),
    ("MCP 500ms", "mcp"),
    ("Lua 630ms", "lua"),
    ("server 450ms", "server"),
    ("no problem", "normal"),
    ("request error", "recover"),
    ("pending unconfirmed request", "recover"),
    ("Lua 300ms; failed check", "verify"),
    ("failed check", "verify"),
    ("no progress", "verify"),
    ("unresolved choice", "decision"),
    ("server 450ms; request error; pending unconfirmed request", "recover"),
    ("FireTuner 109ms; unresolved choice", "decision"),
    ("game settlement 940ms; FireTuner 225ms", "settlement"),
    ("game settlement 2360ms; FireTuner 120ms; unresolved choice", "decision"),
    ("game settlement 1080ms; unresolved choice", "decision"),
]


def _evidence(r: dict) -> str:
    """Emit fixed observations and two timing magnitudes, never a rule label."""
    facts = []
    if r["failed"]:
        facts.append("request error")
    if r["pending_active"]:
        facts.append("pending unconfirmed request")
    if r["invalid"]:
        facts.append("failed check")
    if "no_progress" in r["flags"]:
        facts.append("no progress")
    if r["decision"]:
        facts.append("unresolved choice")
    # These are coarse hints. Lua is nested in the tuner interval. Settlement
    # overlaps it, so do not add these values or treat them as exclusive spans.
    stage = {
        label: round(r.get(key) or 0)
        for label, key in (
            ("planner model", "model_ms"),
            ("game settlement", "settlement_ms"),
            ("MCP", "mcp_ms"),
            ("Lua", "lua_ms"),
            ("FireTuner", "firetuner_ms"),
            ("server", "server_ms"),
        )
    }
    stage["server"] = max(
        0, stage["server"] - max(stage["FireTuner"], stage["game settlement"])
    )
    stage["FireTuner"] = max(0, stage["FireTuner"] - stage["Lua"])
    if max(r["mcp_rtt_ms"] or r["server_ms"] or 0, stage["planner model"]) >= 100:
        largest = sorted(stage.items(), key=lambda t: -t[1])[:2]
        facts = [f"{name} {ms}ms" for name, ms in largest if ms >= 50] + facts
    return "; ".join(facts) or "no problem"


def _request(r: dict) -> dict:
    messages = [
        {
            "role": "system",
            "content": "Which issue matters most? Errors first, then player decisions, then largest delay. Respond with one label.",
        }
    ]
    for prompt, label in _EXAMPLES:
        messages.extend(
            [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": label},
            ]
        )
    messages.append({"role": "user", "content": _evidence(r)})
    return {
        "model": "civ-monitor",
        "temperature": 0,
        "cache_prompt": True,
        "seed": 7,
        "max_tokens": 6,
        "messages": messages,
        "grammar": "root ::= " + " | ".join(json.dumps(key) for key in ADVICE),
    }


async def review(client: httpx.AsyncClient, port: int, r: dict, timeout: float) -> dict:
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("local port out of range")
    payload = _request(r)
    start = time.perf_counter()
    try:
        async with asyncio.timeout(timeout):
            response = await client.post(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json=payload,
                follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        choice = body["choices"][0]
        if choice["finish_reason"] != "stop" or choice["message"].get("tool_calls"):
            raise ValueError("invalid completion")
        focus = choice["message"]["content"]
        if not isinstance(focus, str) or focus not in ADVICE:
            raise ValueError("unsupported result")
        matches = focus == r["focus"]
        result = {
            "status": "ok",
            "focus": focus,
            "agreement": matches,
            "advice": ADVICE[focus] if matches else None,
            "prefill_ms": _number((body.get("timings") or {}).get("prompt_ms")),
            "decode_ms": _number((body.get("timings") or {}).get("predicted_ms")),
        }
    except (TimeoutError, httpx.TimeoutException):
        result = {"status": "timeout"}
    except httpx.HTTPError as exc:
        result = {"status": "unavailable", "error_type": type(exc).__name__}
    except (
        ValueError,
        IndexError,
        AttributeError,
        TypeError,
        KeyError,
        RecursionError,
    ):
        result = {"status": "invalid"}
    result["review_ms"] = round(1000 * (time.perf_counter() - start), 3)
    return result


async def lines(
    path: Path, *, follow: bool, tail: bool, idle_exit: float, poll: float
) -> AsyncIterator[bytes]:
    """Track complete lines only, including delayed file creation and rotation."""
    cursor = 0
    ident = None
    partial = b""
    discard_tail = False
    long_line = False
    start = time.monotonic()
    # Do not drop the first live sample when --tail starts before the producer.
    if tail:
        try:
            st = path.stat()
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("expected local source file")
            if st.st_size:
                with path.open("rb") as src:
                    src.seek(st.st_size - 1)
                    discard_tail = src.read(1) != b"\n"
            cursor = st.st_size
            ident = (st.st_dev, st.st_ino)
        except FileNotFoundError:
            pass
    while True:
        data = b""
        try:
            st = path.stat()
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("expected local source file")
            new = (st.st_dev, st.st_ino)
            if new != ident or st.st_size < cursor:
                if partial or long_line:
                    yield b""
                partial = b""
                long_line = False
                discard_tail = False
                cursor = 0
                ident = new
            if st.st_size > cursor:
                with path.open("rb") as src:
                    src.seek(cursor)
                    data = src.read(65536)
                    cursor = src.tell()
        except (FileNotFoundError, PermissionError):
            if not follow:
                raise
        if data:
            start = time.monotonic()
            parts = data.split(b"\n")
            for i, chunk in enumerate(parts):
                if discard_tail:
                    discard_tail = i == len(parts) - 1
                    continue
                if len(partial) + len(chunk) > MAX_LINE:
                    long_line = True
                if not long_line:
                    partial += chunk
                if i < len(parts) - 1:
                    if long_line or partial.strip():
                        yield b"" if long_line else partial
                    partial = b""
                    long_line = False
            await asyncio.sleep(0)
        elif not follow or (idle_exit and time.monotonic() - start >= idle_exit):
            if long_line or partial.strip():
                yield b"" if long_line else partial
            return
        else:
            await asyncio.sleep(poll)


def local_client(timeout):
    """Close each loopback connection. Games often idle longer than HTTP keepalive."""
    return httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
        headers={"Connection": "close"},
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    )


async def monitor(args) -> dict:
    if any(str(p).startswith(("\\\\", "//")) for p in (args.input, args.output)):
        raise ValueError("use local trace files")
    if args.input.resolve() == args.output.resolve():
        raise ValueError("input and output must differ")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    rules = Rules(args.window)
    counters = Counter()
    review_ms = deque(maxlen=args.window)
    queue = asyncio.Queue(maxsize=args.queue)
    started = time.monotonic()
    with args.output.open("x", encoding="utf-8") as out:

        def write(kind, **fields):
            print(
                json.dumps(
                    {"kind": kind, "ts": round(time.time(), 3), **fields},
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ),
                file=out,
                flush=True,
            )

        def reviewed(seq, status, **fields):
            counters[status] += 1
            if fields.get("agreement") is False:
                counters["disagreement"] += 1
            write("review", seq=seq, status=status, **fields)

        async def worker():
            failures = 0
            retry_at = 0
            async with local_client(args.timeout) as client:
                while True:
                    item = await queue.get()
                    if item is None:
                        return
                    seq, row, queued = item
                    if retry_at > time.monotonic():
                        reviewed(seq, "cooldown")
                        continue
                    lag = round((time.monotonic() - queued) * 1000, 3)
                    result = await review(client, args.port, row, args.timeout)
                    if result["status"] == "ok":
                        if failures:
                            counters["reconnected"] += 1
                        failures = 0
                        review_ms.append(result["review_ms"])
                    else:
                        failures = min(6, failures + 1)
                        retry_at = time.monotonic() + 0.5 * 2 ** (failures - 1)
                    reviewed(seq, queue_ms=lag, **result)

        async with asyncio.TaskGroup() as group:
            if not args.rules_only:
                group.create_task(worker())
            async for line in lines(
                args.input,
                follow=args.follow,
                tail=args.tail,
                idle_exit=args.idle_exit,
                poll=args.poll,
            ):
                try:
                    records = [_normalize(row) for row in _decode(line)]
                except (ValueError, TypeError, RecursionError):
                    rules.counts["invalid_lines"] += 1
                    write("stream_error", error="invalid_line")
                    continue
                for record in records:
                    result = rules.inspect(record)
                    seq = rules.counts["samples"]
                    write("sample", seq=seq, **result)
                    if not args.rules_only:
                        if result["severity"] == "ok" and seq % args.every:
                            reviewed(seq, "sampled_out")
                        elif not args.follow:
                            # Offline replays can wait for a review slot. In
                            # live mode never delay the deterministic checks.
                            await queue.put((seq, result, time.monotonic()))
                        else:
                            try:
                                queue.put_nowait((seq, result, time.monotonic()))
                            except asyncio.QueueFull:
                                reviewed(seq, "queue_full")
                    await asyncio.sleep(0)
            if not args.rules_only:
                await queue.put(None)
        summary = {
            **rules.summary(),
            "model_reviews": dict(counters),
            "review_ms": _stats(review_ms) if review_ms else None,
            "window": args.window,
            "elapsed_s": round(time.monotonic() - started, 3),
        }
        write("summary", **summary)
        return summary


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Local source JSONL")
    parser.add_argument(
        "--output", type=Path, required=True, help="New local result JSONL"
    )
    parser.add_argument(
        "--follow", action="store_true", help="Keep reading complete appended rows"
    )
    parser.add_argument(
        "--tail", action="store_true", help="Start at EOF of an existing input"
    )
    parser.add_argument(
        "--idle-exit",
        type=float,
        default=0,
        help="Stop after this many idle seconds, 0 disables",
    )
    parser.add_argument(
        "--poll", type=float, default=0.15, help="Input poll interval in seconds"
    )
    parser.add_argument(
        "--rules-only", action="store_true", help="Do not connect to a local model"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=18087,
        help="Port of a local civ-monitor llama-server",
    )
    parser.add_argument(
        "--timeout", type=float, default=6, help="Deadline for one review in seconds"
    )
    parser.add_argument(
        "--queue", type=int, default=8, help="Maximum pending model reviews"
    )
    parser.add_argument(
        "--window",
        type=int,
        default=60,
        help="Rolling sample count per tool and metric",
    )
    parser.add_argument(
        "--every",
        type=int,
        default=1,
        help="Review every Nth quiet sample, always review alerts when possible",
    )
    args = parser.parse_args(argv)
    if not (
        0.01 <= args.poll <= 60
        and 0 <= args.idle_exit < 1e8
        and 0.05 <= args.timeout <= 120
        and 1024 <= args.port <= 65535
        and 1 <= args.queue <= 512
        and 5 <= args.window <= 10000
        and args.every >= 1
    ):
        parser.error("option out of range")
    if args.tail and not args.follow:
        parser.error("--tail requires --follow")
    if any(str(p).startswith(("\\\\", "//")) for p in (args.input, args.output)):
        parser.error("use local trace files")
    if args.input.resolve() == args.output.resolve():
        parser.error("input and output must differ")
    if not args.follow and not args.input.is_file():
        parser.error("existing JSONL required without --follow")
    if args.output.exists():
        parser.error("choose a new output file")
    return args


if __name__ == "__main__":
    try:
        result = asyncio.run(monitor(arguments()))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
