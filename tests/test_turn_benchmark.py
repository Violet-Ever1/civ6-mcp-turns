"""Reference and fast arms must both meet the same quality gates."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def module(name):
    source = Path(__file__).resolve().parents[1] / "scripts" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, source)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


bench = module("benchmark_turns")
summary = module("summarize_turns")


class ScriptedSession:
    def __init__(self, mode=""):
        self.samples = []
        self.calls = []
        self.mode = mode

    async def call(self, tool, **kwargs):
        self.calls.append((tool, kwargs))
        self.samples.append({"tool": tool, "ok": True, "mcp_rtt_ms": 1})
        if tool == "execute_turn_plan":
            return {
                "ok": self.mode != "reject",
                "snapshot_id": "next",
                "results": [{"id": "move", "verified": True}],
                "pending": {"request_id": "test"} if self.mode == "reject" else None,
            }
        if tool == "advance_until_event":
            return {
                "ok": True,
                "turn": 8,
                "state_hash": "transient" if self.mode == "early" else "final",
                "advanced": 1,
                "events": [{"type": "war"}],
                "needs_replan": True,
            }
        final = len(self.calls) > 2
        return {
            "ok": True,
            "game": {"score": 45},
            "units": [],
            "cities": [],
            "economy": {},
            "snapshot_id": "token",
            "state_hash": "final" if final else "start",
            "turn": 8 if final else 7,
            "pending": None,
            "tasks": [],
            "threats": [],
            "blockers": [],
            "map": {"visible_count": 0},
            "research": {"tech": "a", "tech_turns": 2, "civic": "b", "civic_turns": 3},
        }

    def flush_model(self, *args, **kwargs):
        pass

    async def infer(self, req):
        return await req


@pytest.fixture
def args(tmp_path):
    source = tmp_path / "save"
    source.write_bytes(b"sample")
    scenario = tmp_path / "case.json"
    scenario.write_text(
        json.dumps(
            {
                "start_hash": "start",
                "end_hash": "final",
                "save_sha256": bench.file_hash(source),
                "max_turns": 2,
                "plan": {"plan_id": "test"},
                "expected_orders": ["move"],
                "expected_turns": 1,
                "expected_events": ["war"],
            }
        )
    )
    return SimpleNamespace(
        mode="fast", scenario=scenario, save=source, planner=None, port=18086, play=True
    )


@pytest.mark.parametrize("mode", ["ok", "early", "reject", "badfile", "nochoice"])
def test_audit_includes_returned_state_and_failed_rows(args, mode, monkeypatch):
    client = ScriptedSession(mode)
    if mode == "badfile":
        args.save.write_bytes(b"changed")
    if mode == "nochoice":
        args.planner = "compact"

        async def planner(*args, **kwargs):
            return {"choice": "STOP", "plan": None}

        monkeypatch.setitem(
            sys.modules, "benchmark_planner", SimpleNamespace(planner=planner)
        )
    row = asyncio.run(bench.measure(args, client))
    assert row["passed"] is (mode == "ok")
    if mode == "ok":
        assert row["returned_hash"] == row["end_hash"] == "final"
        assert client.calls[-1] == ("get_turn_snapshot", {"map_mode": "full"})
        assert len(row["samples"]) == 3
    else:
        assert not summary.summarize([row])["valid"]
    if mode == "early":
        assert row["end_hash"] == "final" and not row["checks"]["end_state"]
    elif mode == "reject":
        assert row["pending"]["request_id"] == "test"
        assert row["orders"][0]["verified"]
        assert client.calls[-1][0] == "execute_turn_plan"
    elif mode in ("badfile", "nochoice"):
        assert {name for name, _ in client.calls} == {"get_turn_snapshot"}


def test_summary_disallows_mixed_conditions_and_changed_orders(args):
    row = asyncio.run(bench.measure(args, ScriptedSession()))
    ref = {**row, "mode": "wire", "total_ms": 200}
    row["total_ms"] = 100
    good = summary.summarize([ref, row])
    assert good["valid"] and good["vs_wire"]["paired_savings_ms"] == [100]
    assert good["modes"]["fast"]["model_ms"]["n"] == 0
    for mismatch in (
        {"planner": "raw"},
        {"orders": []},
        {"end_hash": "wrong"},
        {"start_hash": "other"},
        {"passed": False},
    ):
        bad = summary.summarize([ref, {**row, **mismatch}])
        assert not bad["valid"] and "vs_wire" not in bad


def test_factorial_requires_identical_decision_and_profile_hash(args):
    row = asyncio.run(bench.measure(args, ScriptedSession()))
    row["samples"][1]["model_ms"] = 5
    inputs = [
        {
            **row,
            "mode": arm,
            "planner": profile,
            "total_ms": 100,
            "decision": {"prompt_sha256": profile, "choice": "a"},
        }
        for arm in ("fast", "wire")
        for profile in ("raw", "compact")
    ]
    assert summary.crossed_summary(inputs)["valid"]
    with pytest.raises(ValueError):
        summary.crossed_summary(inputs[:-1])
    inputs[-1]["decision"]["choice"] = "b"
    assert not summary.crossed_summary(inputs)["valid"]
    inputs[-1]["decision"] = {"prompt_sha256": "different", "choice": "a"}
    assert not summary.crossed_summary(inputs)["valid"]


def test_planner_pairs_exclude_warmups_and_reject_unbalanced_or_changed_records():
    common = {
        "model": "test",
        "choice": "a",
        "plan": {"plan_id": "one"},
        "options": ["a", "b", "STOP"],
        "finish_reason": "stop",
        "state_hash": "same",
        "passed": True,
    }
    records = [
        {
            **common,
            "pair": i,
            "warmup": not i,
            "mode": mode,
            "prompt_sha256": mode,
            "model_ms": 1000 if not i else elapsed,
        }
        for i in range(3)
        for mode, elapsed in (("raw", 120), ("tabular", 90))
    ]
    result = summary.planner_summary(records)
    assert result["valid"] and result["pairs"] == result["warmup_rows"] == 2
    assert result["modes"]["raw"]["model_ms"]["median"] == 120
    assert result["vs_raw"]["tabular"]["reduction_pct"] == 25
    assert result["vs_raw"]["tabular"]["paired_savings_ms"] == [30, 30]
    for modified in (records[:-1], records[1:], records + records[-1:], records[:2]):
        assert not summary.planner_summary(modified)["valid"]
    for changed in (
        {"warmup": True},
        {"choice": "STOP"},
        {"model": "other"},
        {"passed": False},
        {"plan": {"plan_id": "other"}},
        {"prompt_sha256": "changed"},
        {"model_ms": 0},
    ):
        failed = summary.planner_summary(records[:-1] + [{**records[-1], **changed}])
        assert not failed["valid"] and "vs_raw" not in failed
