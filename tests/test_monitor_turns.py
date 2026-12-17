"""Offline tests of the read-only monitor. All model calls are intercepted."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest

FILE = Path(__file__).resolve().parents[1] / "scripts" / "monitor_turns.py"
SPEC = importlib.util.spec_from_file_location("monitor_turns", FILE)
mon = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mon)


def observed(**fields):
    return mon._normalize({"tool": "advance_until_event", "ok": True, **fields})


def cli(tmp_path, *options):
    return mon.arguments(
        [
            "--input",
            str(tmp_path / "input.jsonl"),
            "--output",
            str(tmp_path / "output.jsonl"),
            *options,
        ]
    )


def records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]


def test_recovery_requires_explicit_confirmation():
    r = mon.Rules()
    problem = r.inspect(
        observed(ok=False, pending={"request_id": "local"}, error="private")
    )
    assert problem["focus"] == "recover" and problem["severity"] == "error"
    for row in (observed(), observed(ok=False, pending=None)):
        assert r.inspect(row)["pending_active"]
    assert not r.inspect(observed(pending=None))["pending_active"]
    assert r.summary()["counts"]["pending_cleared"] == 1
    assert "private" not in json.dumps(problem)


def test_stop_points_replay_and_idle_advance():
    r = mon.Rules()
    for name in ("war", "hostile_units", "governor"):
        info = r.inspect(
            observed(advanced=0, needs_replan=True, events=[{"type": name}])
        )
        assert info["severity"] == "decision" and not info["flags"]
    assert not r.inspect(observed(advanced=0))["flags"]
    assert r.inspect(observed(advanced=0))["flags"] == ["no_progress"]
    r.inspect(observed(replayed=True, settled_turns=5))
    assert r.summary()["counts"]["settled_turns"] == 0
    assert r.inspect(observed(results=[{"verified": False}]))["focus"] == "verify"


@pytest.mark.parametrize(
    ("args", "profile"),
    [
        ({"mcp_rtt_ms": 25}, "normal"),
        ({"mcp_rtt_ms": 250, "mcp_ms": 220}, "mcp"),
        ({"mcp_rtt_ms": 250, "lua_ms": 170, "firetuner_ms": 210}, "lua"),
        ({"mcp_rtt_ms": 250, "firetuner_ms": 210}, "tuner"),
        ({"mcp_rtt_ms": 250, "model_ms": 300}, "model"),
        ({"mcp_rtt_ms": 250, "server_ms": 210}, "server"),
        ({"mcp_rtt_ms": 600, "settlement_ms": 510, "firetuner_ms": 360}, "settlement"),
    ],
)
def test_overlapping_timing_boundaries(args, profile):
    assert mon._profile(observed(**args)) == profile


def test_spikes_are_mode_and_batch_aware():
    r = mon.Rules(window=5)
    for _ in range(6):
        r.inspect(observed(mcp_rtt_ms=100, settled_turns=1))
    assert not r.inspect(observed(mcp_rtt_ms=550, settled_turns=5))["flags"]
    assert not r.inspect(observed(mcp_rtt_ms=400, settled_turns=1, mode="wire"))[
        "flags"
    ]
    assert r.inspect(observed(mcp_rtt_ms=400, settled_turns=1))["flags"] == [
        "latency_spike"
    ]
    summary = r.summary()
    assert summary["rolling_ms"]["advance_until_event.mcp_rtt_ms"]["n"] == 5
    assert summary["counts"]["settled_turns"] == 13


@pytest.mark.parametrize(
    "raw",
    [
        {"model_ms": -1},
        {"model_ms": float("nan")},
        {"turn": True},
        {"ok": "false"},
        {"pending": "false"},
        {"events": [{}]},
    ],
)
def test_bad_values_do_not_masquerade_as_success(raw):
    with pytest.raises((ValueError, TypeError)):
        observed(**raw)


def test_batched_audit_and_rules_only_no_overwrite(tmp_path, monkeypatch):
    def no_client(**kwargs):
        raise AssertionError("Unexpected model request")

    monkeypatch.setattr(mon.httpx, "AsyncClient", no_client)
    path = tmp_path / "input.jsonl"
    batch = {
        "mode": "wire",
        "passed": False,
        "checks": {"orders": False},
        "samples": [
            {"tool": "get_turn_snapshot", "metrics": {"server_ms": 12}},
            {"tool": "execute_turn_plan", "ok": True},
        ],
    }
    path.write_text("broken\n" + json.dumps(batch), encoding="utf8")
    before = path.read_bytes()
    args = cli(tmp_path, "--rules-only")
    summary = asyncio.run(mon.monitor(args))
    assert summary["counts"]["invalid_lines"] == 1
    assert summary["counts"]["samples"] == 2
    assert summary["incidents"] == {"verification_failed": 1}
    assert summary["model_reviews"] == {} and summary["review_ms"] is None
    assert path.read_bytes() == before
    assert [r["kind"] for r in records(args.output)] == [
        "stream_error",
        "sample",
        "sample",
        "summary",
    ]
    with pytest.raises(FileExistsError):
        asyncio.run(mon.monitor(args))


@pytest.mark.parametrize(
    "reply,status",
    [
        ("normal", "ok"),
        ("verify", "ok"),
        ('{"focus":"run"}', "invalid"),
        ('{"focus":"normal","extra":"value"}', "invalid"),
        ('{"focus":"normal","focus":"verify"}', "invalid"),
        ("truncated", "invalid"),
    ],
)
def test_model_review_redaction_and_enum(reply, status):
    seen = []

    def respond(req):
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": reply}, "finish_reason": "stop"}]
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            row = mon.Rules().inspect(
                observed(
                    turn=1234,
                    pending=None,
                    trace="local-only",
                    memory="local-only",
                    mcp_rtt_ms=25,
                )
            )
            return await mon.review(client, 18087, row, 2)

    result = asyncio.run(run())
    assert (
        len(seen) == 1
        and str(seen[0].url) == "http://127.0.0.1:18087/v1/chat/completions"
    )
    assert b"local-only" not in seen[0].content and b"1234" not in seen[0].content
    assert result["status"] == status
    assert bool(result.get("advice")) == (reply == "normal")


def test_model_timeout_and_no_redirect():
    async def run():
        row = mon.Rules().inspect(observed())

        async def redirect(req):
            assert req.url.host == "127.0.0.1"
            return httpx.Response(302, headers={"Location": "https://example.invalid/"})

        async def slow(req):
            await asyncio.sleep(0.1)

        for fn, state in ((redirect, "unavailable"), (slow, "timeout")):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(fn), follow_redirects=True
            ) as client:
                assert (await mon.review(client, 18087, row, 0.02))["status"] == state
                with pytest.raises(ValueError):
                    await mon.review(client, "18087@other.invalid", row, 1)

    asyncio.run(run())


def test_tail_rotates_and_waits_for_newline(tmp_path):
    async def run():
        path = tmp_path / "live"
        path.write_bytes(b"old\nold-incomplete")
        stream = mon.lines(path, follow=True, tail=True, poll=0.01, idle_exit=1)
        async with asyncio.timeout(3):
            task = asyncio.create_task(anext(stream))
            await asyncio.sleep(0.03)
            with path.open("ab") as out:
                out.write(b"-suffix\nfresh")
            await asyncio.sleep(0.03)
            assert not task.done()
            with path.open("ab") as out:
                out.write(b"-line\n")
            assert await task == b"fresh-line"
            path.rename(tmp_path / "previous")
            path.write_bytes(b"rotated\n")
            assert await anext(stream) == b"rotated"
            await stream.aclose()

    asyncio.run(run())


def test_backpressure_drops_only_model_reviews(tmp_path, monkeypatch):
    (tmp_path / "input.jsonl").write_text(
        '{"tool":"planner","model_ms":12}\n' * 24, encoding="utf8"
    )
    args = cli(
        tmp_path, "--queue", "1", "--follow", "--idle-exit", "0.1", "--poll", "0.01"
    )

    async def slow(*args):
        await asyncio.sleep(0.05)
        return {"status": "ok", "agreement": True, "review_ms": 50}

    monkeypatch.setattr(mon, "review", slow)
    summary = asyncio.run(mon.monitor(args))
    assert summary["counts"]["samples"] == 24
    assert summary["model_reviews"]["queue_full"] > 0
    rows = records(args.output)
    assert {r["seq"] for r in rows if r["kind"] == "review"} == set(range(1, 25))
    assert len([r for r in rows if r["kind"] == "sample"]) == 24


def test_model_reconnect_without_model_saving_raw_input(tmp_path, monkeypatch):
    async def source(*args, **kwargs):
        yield b'{"tool":"get_turn_snapshot","memory":"private id"}'
        await asyncio.sleep(0.04)
        yield b'{"tool":"get_turn_snapshot"}'
        await asyncio.sleep(0.55)
        yield b'{"tool":"get_turn_snapshot"}'

    answers = iter(
        (
            {"status": "unavailable", "review_ms": 1},
            {"status": "ok", "agreement": True, "review_ms": 5},
        )
    )

    async def review(*args):
        return next(answers)

    monkeypatch.setattr(mon, "lines", source)
    monkeypatch.setattr(mon, "review", review)
    args = cli(tmp_path, "--follow")
    summary = asyncio.run(mon.monitor(args))
    assert summary["model_reviews"] == {
        "unavailable": 1,
        "cooldown": 1,
        "ok": 1,
        "reconnected": 1,
    }
    assert summary["counts"]["samples"] == 3
    assert "private id" not in args.output.read_text(encoding="utf8")


def test_only_telemetry_evidence_reaches_small_model():
    item = mon.Rules().inspect(
        observed(
            tool="player_choice",
            error="private request",
            pending=True,
            mcp_rtt_ms=3400,
            server_ms=3340,
            settlement_ms=3120,
        )
    )
    assert item["tool"] == "player_choice"
    data = mon._request(item)
    prompt = data["messages"][-1]["content"]
    assert "private" not in prompt and "3120ms" in prompt and "pending" in prompt
    item.update(focus="server", profile="model", advice="other")
    assert mon._request(item) == data
    assert "response_format" not in data and data["grammar"].startswith("root ::=")


def test_local_requests_disable_persistent_sockets_and_proxies(monkeypatch):
    def inspect(**kw):
        return kw

    monkeypatch.setattr(mon.httpx, "AsyncClient", inspect)
    options = mon.local_client(2)
    assert options["headers"]["Connection"] == "close"
    assert options["limits"].max_keepalive_connections == 0
    assert options["limits"].max_connections == 1
    assert not options["trust_env"] and not options["follow_redirects"]


def test_connection_reset_is_reported_without_private_error_text():
    async def run():
        def reset(request):
            raise httpx.ReadError("private diagnostic")

        async with httpx.AsyncClient(transport=httpx.MockTransport(reset)) as client:
            return await mon.review(client, 18087, mon.Rules().inspect(observed()), 1)

    result = asyncio.run(run())
    assert result["status"] == "unavailable" and result["error_type"] == "ReadError"
    assert "private diagnostic" not in json.dumps(result)
