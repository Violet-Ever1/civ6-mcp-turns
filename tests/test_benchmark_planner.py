"""The planner selection, guard and experimental protocol run without network I/O."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_fast_turns import BASE

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_planner.py"
SPEC = importlib.util.spec_from_file_location("benchmark_planner", SCRIPT)
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


@pytest.fixture
def board(tmp_path):
    rows = [
        *BASE[:-1],
        "unit|65539|UNIT_ARCHER|1|0|2|2|100|100|0|15|25|2|FORMATION_CLASS_LAND_COMBAT|true|ACTIVITY_AWAKE",
        "tile|0|0|0|TERRAIN_GRASS||RESOURCE_MAIZE|IMPROVEMENT_FARM|true|0|-1|false|false|1|true|3|1|2",
        "map|abc|false|3",
    ]
    source = tmp_path / "visible.txt"
    source.write_text("\n".join(rows), encoding="utf-8")
    result = bench.load_observation(source)
    result["memory"] = {"private": "not-a-prompt"}
    result["snapshot_id"] = "session-snapshot"
    return result


@pytest.fixture
def model(monkeypatch):
    """Intercept HTTP at construction. Do not create a network transport."""
    calls = []
    answer = {"finish_reason": "stop", "message": {"content": '{"choice":"2,0"}'}}
    real_client = httpx.AsyncClient

    def capture(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [answer],
                "usage": {"prompt_tokens": 77, "completion_tokens": 8},
                "timings": {"prompt_ms": 5, "predicted_ms": 10, "other": "private"},
            },
        )

    def stub(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return real_client(transport=httpx.MockTransport(capture), **kwargs)

    monkeypatch.setattr(bench.httpx, "AsyncClient", stub)
    return calls, answer


def test_same_candidates_no_private_metadata(board):
    pairs = [bench.make_request(board, mode) for mode in bench.MODES]
    assert all(options == pairs[0][1] for _, options in pairs)
    sizes = []
    for request, _ in pairs:
        messages = request["messages"]
        data = json.loads(messages[1]["content"])
        assert data["options"] == ["0,0", "2,0", "STOP"]
        assert (
            request["seed"] == 7
            and request["temperature"] == 0
            and not request["cache_prompt"]
        )
        serialized = bench.encode(messages)
        assert "session-snapshot" not in serialized and "not-a-prompt" not in serialized
        assert "RESOURCE_MAIZE" in serialized and "RESOURCE_HORSES" in serialized
        sizes.append(len(serialized))
    assert sizes[1] < sizes[0] < sizes[2]
    raw = json.loads(pairs[0][0]["messages"][1]["content"])
    packed = json.loads(pairs[3][0]["messages"][1]["content"])
    assert packed["options"] == raw["options"]
    assert bench.unpack_panels(packed["observation"]) == raw["observation"]


def test_selects_typed_dependency_chain(board, model):
    calls, _ = model
    result = asyncio.run(bench.planner(board, port=18888))
    assert (
        len(calls) == 1
        and str(calls[0].url) == "http://127.0.0.1:18888/v1/chat/completions"
    )
    assert result["choice"] == "2,0" and result["plan"]["plan_id"] == "pasture"
    go, hold, repair = result["plan"]["commands"]
    assert (go["x"], go["y"]) == (2, 0) and repair["depends_on"] == [go["id"]]
    assert go["unit_id"] == repair["unit_id"] == 65537 and hold["unit_id"] == 65539
    assert result["timings"] == {"prompt_ms": 5, "predicted_ms": 10}
    assert result["usage"]["prompt_tokens"] == 77 and result["http_ms"] >= 0


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ('{"choice":"STOP"}', "stop"),
        ('{"choice":"STOP","choice":"2,0"}', "stop"),
        ('[["choice","2,0"]]', "stop"),
        ('{"choice":"2,0","orders":["skip"]}', "stop"),
        ('{"choice":"3,0"}', "stop"),
        ('{"choice":"2,0"}', "length"),
        ("try anything", "stop"),
    ],
)
def test_invalid_reply_or_stop_produces_no_plan(board, model, raw, reason):
    _, answer = model
    answer.update(message={"content": raw}, finish_reason=reason)
    assert asyncio.run(bench.planner(board))["plan"] is None


@pytest.mark.parametrize(
    "kind",
    [
        "hostile",
        "war",
        "inactive",
        "pending",
        "wrong_map",
        "unsafe_port",
        "orders",
        "governor",
    ],
)
def test_refuse_before_any_http(board, model, kind):
    calls, _ = model
    port = 18086
    if kind == "hostile":
        board["contacts"] = [{"hostile": True, "combat": 1, "ranged": 0, "bombard": 0}]
    elif kind == "war":
        board["diplomacy"][0]["war"] = True
    elif kind == "inactive":
        board["game"]["active"] = False
    elif kind == "pending":
        board["pending"] = {"request_id": "unknown"}
    elif kind == "wrong_map":
        board["map"]["full"] = False
    elif kind == "unsafe_port":
        port = "18086@remote.invalid"
    elif kind == "orders":
        board["units"][0]["ready"] = False
    else:
        board["events"].append({"type": "governor"})
    with pytest.raises(ValueError):
        asyncio.run(bench.planner(board, port=port))
    assert not calls


def test_no_occupied_hidden_or_foreign_target(board):
    tile = board["map"]["tiles"][-1]
    tile["owner"] = 5
    assert list(bench.make_request(board, "compact")[1]) == ["2,0"]
    tile["owner"] = 0
    board["contacts"] = [
        {
            "type": "UNIT_BUILDER",
            "x": 0,
            "y": 0,
            "hostile": True,
            "combat": 0,
            "ranged": 0,
            "bombard": 0,
        }
    ]
    assert list(bench.make_request(board, "raw")[1]) == ["2,0"]
    board["map"]["tiles"].pop()
    with pytest.raises(ValueError, match="visible map"):
        bench.make_request(board, "compact")


def test_paired_run_preserves_warmup_mismatch_and_real_timer(board, model, tmp_path):
    calls, answer = model
    output = tmp_path / "measured.jsonl"
    args = SimpleNamespace(
        output=output,
        warmup=True,
        modes=["raw", "compact"],
        pairs=2,
        port=18086,
        timeout=10,
    )
    scenario = {
        "plan": bench.make_request(board, "compact")[1]["2,0"],
        "start_hash": board["state_hash"],
    }
    with pytest.raises(ValueError, match="matching observation"):
        asyncio.run(bench.benchmark(board, {**scenario, "start_hash": "stale"}, args))
    assert not calls and not output.exists()
    asyncio.run(bench.benchmark(board, scenario, args))
    data = [
        json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()
    ]
    assert [d["mode"] for d in data] == [
        "compact",
        "raw",
        "raw",
        "compact",
        "compact",
        "raw",
    ]
    assert [d["warmup"] for d in data] == [True, True, False, False, False, False]
    assert all(d["model_ms"] >= d["http_ms"] and d["passed"] for d in data)
    with pytest.raises(FileExistsError):
        asyncio.run(bench.benchmark(board, scenario, args))
    assert len(calls) == 6
    args.output = tmp_path / "failed.jsonl"
    args.warmup = False
    args.pairs = 1
    answer["message"]["content"] = '{"choice":"0,0"}'
    with pytest.raises(ValueError, match="planner mismatch"):
        asyncio.run(bench.benchmark(board, scenario, args))
    bad = [
        json.loads(line) for line in args.output.read_text(encoding="utf8").splitlines()
    ]
    assert len(bad) == 2 and all(not row["passed"] for row in bad)
