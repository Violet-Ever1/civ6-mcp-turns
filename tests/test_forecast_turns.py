"""Deterministic forecast tests. Model requests use an in-process mock."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from scripts import forecast_turns as fc


def event(i, kind="turn_begin", **kw):
    return {
        "kind": kind,
        "id": f"opaque-{i}",
        "turn": i,
        "ts": i * 20 + (8 if kind == "turn_end" else 0),
        **kw,
    }


def begin(t, i, **kw):
    b, h = t.start(fc.parse(event(i, **kw)), i * 20 + 0.01)
    t.restore(b)
    return b, h


def finish(t, i, **kw):
    r = fc.parse(
        event(
            i,
            "turn_end",
            **{
                "settlement_begin_ts": 20 * i + 4,
                "server_ms": 7500,
                "other_wait_ms": 500,
                "settlement_ms": 4000,
                **kw,
            },
        )
    )
    return t.finish(r, i * 20 + 9)


def warm(n=1):
    t = fc.Tracker(20)
    for i in range(1, n + 1):
        begin(t, i, replay=True)
        row = finish(t, i)
        assert not row["errors"] and "replay" in row["flags"]
    return t


def forecast(t, b, label="1", at=None):
    result = t.forecast(
        b,
        {"status": "ok", "label": label},
        at if at is not None else b["ts"] + 0.2,
    )
    t.restore(result)
    return result


def args(tmp_path, *opts):
    return fc.arguments(
        [
            "--input",
            str(tmp_path / "input.jsonl"),
            "--output",
            str(tmp_path / "output.jsonl"),
            *opts,
        ]
    )


def write(path, *rows):
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            print(json.dumps(row), file=stream)


def records(path, kind):
    return [
        r
        for r in map(json.loads, path.read_text(encoding="utf8").splitlines())
        if r["kind"] == kind
    ]


def test_estimate_is_frozen_and_compares_same_pairs():
    t = fc.Tracker(20)
    for i, ms in enumerate((4000, 4000, 8000, 8000, 8000), 1):
        begin(t, i, replay=True)
        finish(t, i, wall_ms=ms)
    b, h = begin(t, 6, units=4, ready_units=1, due=2)
    f = forecast(t, b, "1")
    assert len(h) == 5 and f["prediction_ms"] == 4000
    assert f["blend_ms"] == 7000 and f["range_ms"] == [3000, 5000]
    r = finish(t, 6)
    assert r["errors"]["model"] == {"abs_ms": 4000, "signed_ms": 4000, "ape_pct": 50}
    assert r["rolling"]["blend"]["mae_ms"] == 1000
    assert r["rolling"]["paired_stat"]["mae_ms"] == 0
    assert r["flags"] == ["forecast_overrun"]
    b, _ = begin(t, 7)
    t.restore(t.forecast(b, {"status": "timeout"}, 141))
    r = finish(t, 7)
    assert r["rolling"]["stat"]["n"] == 2
    assert r["rolling"]["paired_stat"]["n"] == r["rolling"]["model"]["n"] == 1
    assert r["status"] == "timeout" and not r["prediction_ms"]


def test_cold_has_no_statistical_answer():
    t = fc.Tracker(5)
    b, _ = begin(t, 1)
    forecast(t, b)
    r = finish(t, 1)
    assert r["baseline_ms"] is None and r["anchor_source"] == "fallback"
    assert "cold_start" in r["flags"] and not r["errors"] and r["train"]
    assert begin(t, 2)[0]["baseline_ms"] == 8000


def test_future_inputs_and_private_fields_cannot_reach_prompt():
    t = warm(2)
    t.history.append({"end_ts": 69, "turn": 1, "wall_ms": 55555})
    t.history.append({"end_ts": 45, "turn": 7, "wall_ms": 55556})
    b, h = begin(
        t,
        3,
        wall_ms=123456,
        settlement_ms=456789,
        units=4,
        secret="private-text",
        tasks=2,
    )
    payload = json.dumps(fc.request(b, h))
    assert "8.00s" in payload and len(h) == 2
    for prohibited in (
        "private-text",
        "opaque",
        "123456",
        "456789",
        "55555",
        "55556",
        b["key"],
    ):
        assert prohibited not in payload
    assert b["baseline_ms"] == 8000


@pytest.mark.parametrize("flag", ["partial", "interrupted"])
def test_incomplete_turn_never_updates_baseline(flag):
    t = warm()
    b, _ = begin(t, 2, **{flag: True})
    forecast(t, b)
    r = finish(t, 2, wall_ms=50000)
    assert flag in r["flags"] and not r["train"] and not r["errors"]
    assert begin(t, 3)[0]["history_n"] == 1


def test_late_at_exact_cutoff_is_not_scored():
    t = warm()
    b, _ = begin(t, 2)
    forecast(t, b, at=44)
    r = finish(t, 2)
    assert r["flags"] == ["late"] and "model" not in r["errors"]
    assert set(r["errors"]) == {
        "stat",
        "group",
        "model_by_end",
        "group_by_end",
        "during_settlement",
        "blend_by_end",
        "blend_group_by_end",
    }
    assert r["model_phase"] == "settling"
    assert (
        r["coverage"]["before_end"]["n"] == 1
        and r["coverage"]["before_settlement"]["n"] == 0
    )
    b, _ = begin(t, 3)
    forecast(t, b, at=64.1)
    r = finish(t, 3, settlement_begin_ts=None)
    assert r["cutoff_derived"] and "late" in r["flags"]
    b, _ = begin(t, 4)
    forecast(t, b)
    r = finish(t, 4, settlement_begin_ts=None, settlement_ms=None)
    assert not r["errors"] and "no_cutoff" in r["flags"]


def test_component_spikes_preserve_overlapping_spans():
    t = warm(3)
    b, _ = begin(t, 4)
    forecast(t, b)
    r = finish(
        t,
        4,
        wall_ms=14000,
        server_ms=12000,
        settlement_ms=6800,
        other_wait_ms=2000,
        lua_ms=10,
        firetuner_ms=7400,
        tool_calls=6,
        firetuner_calls=22,
    )
    assert set(r["flags"]) == {
        "baseline_overrun",
        "forecast_overrun",
        "expected_overrun",
        "settlement_spike",
        "other_wait_spike",
        "server_spike",
    }
    assert r["mcp_rtt_ms"] is None and r["firetuner_calls"] == 22
    assert r["server_ms"] == 12000 and r["lua_ms"] == 10 and r["wall_ms"] == 14000


def test_prior_weight_shrinks_only_after_four_observed_pairs():
    row = {
        "revision": fc.REVISION,
        "errors": {"model": fc.error(4000, 5000), "paired_group": fc.error(4000, 4000)},
    }
    assert fc.prior_weight([row] * 3) == 0.25
    assert fc.prior_weight([row] * 4) == 0.05
    assert fc.prior_weight([{**row, "revision": 3}] * 8) == 0.25


def test_rolling_metrics_and_percentile():
    xs = [fc.error(100, 100 + i) for i in range(1, 11)]
    r = fc.metrics(xs)
    assert r == {
        "n": 10,
        "mae_ms": 5.5,
        "mape_pct": 5.5,
        "p90_abs_ms": 9,
        "rmse_ms": 6.205,
        "bias_ms": -5.5,
    }
    t = fc.Tracker(3)
    for i in range(1, 7):
        b, _ = begin(t, i)
        forecast(t, b)
        finish(t, i)
    assert len(t.history) == 3 and t.snapshot()["stat"]["n"] == 3


@pytest.mark.parametrize(
    "fields",
    [
        {"ts": float("nan")},
        {"turn": True},
        {"id": ""},
        {"units": -3},
        {"due": "1"},
        {"replay": 1},
        {"partial": 1},
    ],
)
def test_malformed(fields):
    with pytest.raises(ValueError):
        fc.parse(event(1, **fields))


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("ok", "ok"),
        ("timeout", "timeout"),
        ("redirect", "unavailable"),
        ("tool", "invalid"),
        ("label", "invalid"),
    ],
)
def test_mock_loopback_only(case, status):
    def handler(req):
        assert str(req.url) == "http://127.0.0.1:18087/v1/chat/completions"
        if case == "timeout":
            raise httpx.ReadTimeout("simulated")
        if case == "redirect":
            return httpx.Response(302, headers={"location": "/elsewhere"})
        msg = {"content": "outside" if case == "label" else "2"}
        if case == "tool":
            msg["tool_calls"] = [{}]
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": msg}],
                "timings": {"prompt_ms": 1, "predicted_ms": 2},
            },
        )

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as client:
            with pytest.raises(ValueError):
                await fc.predict(client, "other", {}, 1)
            return await fc.predict(client, 18087, {}, 1)

    out = asyncio.run(go())
    assert out["status"] == status
    if status == "ok":
        assert (
            out["label"] == "2"
            and out["prefill_ms"] == 1
            and out["probabilities"] is None
        )


def test_cli_replay_restart_and_bad_line(tmp_path, monkeypatch):
    def never(*args):
        raise AssertionError("model must not see replay rows")

    monkeypatch.setattr(fc, "predict", never)
    path = tmp_path / "input.jsonl"
    write(path, event(1), event(1, "turn_end"), {}, event(2))
    a = args(tmp_path)
    first = asyncio.run(fc.run(a))
    assert first["pending"] == 1 and first["counts"]["results"] == 1
    write(path, event(2, "turn_end"), event(1), event(1, "turn_end"))
    second = asyncio.run(fc.run(a))
    assert second["pending"] == 0 and second["counts"]["results"] == 2
    assert second["rolling"]["stat"]["n"] == 0
    assert len(records(a.output, "start")) == 2
    assert records(a.output, "result")[-1]["baseline_ms"] == 8000
    assert records(a.output, "stream_error")
    assert "opaque-" not in a.output.read_text(encoding="utf8")


def test_resume_old_record_does_not_create_a_blend_retroactively(tmp_path):
    t = warm()
    b, _ = begin(t, 2)
    f = forecast(t, b)
    for r in (b, f):
        for k in ("revision", "blend_ms", "blend_weight", "spike_limits_ms"):
            r.pop(k, None)
    b["work"].pop("due")
    path = tmp_path / "previous.jsonl"
    write(path, {"kind": "session", "schema": fc.SCHEMA}, b, f)
    restored = fc.Tracker(10)
    fc.restore(path, restored)
    row = finish(restored, 2)
    assert row["revision"] == 1 and "blend" not in row["errors"]
    assert row["rolling"]["model"]["n"] == 1
    begin3, h = begin(restored, 3)
    assert "8.00s" in json.dumps(fc.request(begin3, h))


@pytest.mark.parametrize("delayed", [True, False])
def test_live_forecast_nonblocking_and_strict_cutoff(tmp_path, monkeypatch, delayed):
    a = args(tmp_path, "--follow", "--timeout", "1")
    cancelled = []
    seconds = [35.0]
    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: seconds[0]))

    async def fake_predict(*args):
        if delayed:
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
        return {"status": "ok", "label": "2", "model_ms": 0}

    async def fake_lines(*args, **kwargs):
        for r in (event(1), event(1, "turn_end")):
            yield json.dumps(r).encode()
        seconds[0] = 40
        yield json.dumps(event(2)).encode()
        await asyncio.sleep(0)
        seconds[0] = 48
        yield json.dumps(event(2, "turn_end", settlement_begin_ts=44)).encode()

    monkeypatch.setattr(fc, "lines", fake_lines)
    monkeypatch.setattr(fc, "predict", fake_predict)
    result = asyncio.run(fc.run(a))
    assert result["rolling"]["stat"]["n"] == 1
    assert result["rolling"]["model"]["n"] == int(not delayed)
    final = records(a.output, "result")[-1]
    if delayed:
        assert cancelled and final["status"] == "late" and "late" in final["flags"]
    else:
        assert final["forecast_ts"] < final["settlement_begin_ts"]


def test_refuse_unknown_journal(tmp_path):
    path = tmp_path / "other.jsonl"
    write(path, {"kind": "session", "schema": "unrelated"})
    with pytest.raises(ValueError):
        fc.restore(path, fc.Tracker(8))
    with pytest.raises(SystemExit):
        fc.arguments(["--input", str(path), "--output", str(path)])
    with pytest.raises(SystemExit):
        args(tmp_path, "--follow", "--port", "0")


def test_v3_expected_duration_by_cohort_preserves_global_baseline():
    t = fc.Tracker(10)
    begin(t, 1, replay=True, decisions=0)
    finish(t, 1, wall_ms=3000, settlement_ms=2800)
    begin(t, 2, replay=True, decisions=4)
    finish(t, 2, wall_ms=35000)
    auto, h = begin(t, 3, decisions=0)
    manual, _ = begin(t, 4, decisions=1)
    assert auto["expected_s"] == 3 and manual["expected_s"] == 35
    assert auto["baseline_ms"] == manual["baseline_ms"] == 19000
    assert auto["cohort_n"] == manual["cohort_n"] == 1
    payload = fc.request(auto, h)
    assert "3.00s" in payload["messages"][0]["content"]
    assert "35.00s" not in payload["messages"][0]["content"]
    assert "35.00s" in fc.request(manual, h)["messages"][0]["content"]
    assert "19000" not in str(payload)
    assert payload == fc.request(auto, h * 50)
    forecast(t, auto)
    r = finish(
        t, 3, wall_ms=3600, settlement_ms=2800, server_ms=3300, other_wait_ms=300
    )
    assert r["delta_s"] == 0.6
    assert r["leading_span"] == "settlement" and r["leading_s"] == 2.8
    assert r["errors"]["group"]["abs_ms"] == 600


def test_v3_auto_fallback_uses_only_previous_settlements():
    t = fc.Tracker(10)
    b, _ = begin(t, 1, decisions=5)
    assert b["expected_source"] == "prior"
    finish(t, 1, wall_ms=38000, settlement_ms=3500)
    auto, _ = begin(t, 2, decisions=0)
    assert auto["expected_source"] == "settlements" and auto["expected_s"] == 3.5
    assert auto["baseline_ms"] == 38000 and auto["cohort_n"] == 0


def test_v3_probability_projection_preserves_unaltered_sample():
    t = warm()
    b, _ = begin(t, 2)
    b["anchors_ms"] = {"1": 4000, "2": 10000, "3": 40000}
    scores = [
        {"token": token, "prob": prob}
        for token, prob in (("other", 0.2), ("1", 0.1), ("2", 0.2), ("3", 0.5))
    ]
    raw = {"logprobs": {"content": [{"top_probs": scores}]}}
    p = fc.probabilities(raw)
    assert sum(p.values()) == pytest.approx(1)
    f = t.forecast(b, {"status": "ok", "label": "1", "probabilities": p}, 41)
    assert f["label"] == "1" and f["sample_ms"] == 4000
    assert f["top_label"] == "3" and f["prediction_ms"] == 28000
    assert f["method"] == "probability_mean"
    scores.pop()
    assert fc.probabilities(raw) is None
    assert forecast(t, b)["method"] == "sample"
    scores.append({"token": "3", "prob": float("inf")})
    with pytest.raises(ValueError):
        fc.probabilities(raw)


def test_v3_same_input_uses_no_future_or_preselected_group_output():
    t = warm()
    b, h = begin(t, 2, decisions=3, threats=1, due=4)
    prompt = fc.request(b, h)
    b.update(
        expected_s=100, expected_ms=100000, cohort="automatic", expected_source="prior"
    )
    assert fc.request(b, h) == prompt
    assert "now 3/1/4" in prompt["messages"][0]["content"]


def test_v3_coverage_separates_late_and_unavailable():
    t = warm()
    for i, offset in enumerate((1, 5, 8, None), start=2):
        b, _ = begin(t, i)
        if offset is None:
            t.restore(t.forecast(b, {"status": "timeout"}, i * 20 + 1))
        else:
            forecast(t, b, at=i * 20 + offset)
        r = finish(t, i)
    assert r["rolling"]["model"]["n"] == 1
    assert r["rolling"]["model_by_end"]["n"] == 2
    assert r["rolling"]["during_settlement"]["n"] == 1
    assert r["coverage"]["before_end"] == {"n": 2, "percent": 50}
    assert r["coverage"]["before_settlement"] == {"n": 1, "percent": 25}
    assert r["rolling"]["group"]["n"] == 4


@pytest.mark.parametrize("flag", ["partial", "interrupted"])
def test_live_partial_gets_forecast_without_scoring_or_training(
    tmp_path, monkeypatch, flag
):
    a = args(tmp_path, "--follow")
    seconds = [35.0]
    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: seconds[0]))
    called = []

    async def predict(*args):
        called.append(True)
        return {"status": "ok", "label": "3", "model_ms": 0}

    async def source(*args, **kwargs):
        yield json.dumps(event(1)).encode()
        yield json.dumps(event(1, "turn_end")).encode()
        seconds[0] = 40
        yield json.dumps(event(2, decisions=3, **{flag: True})).encode()
        await asyncio.sleep(0)
        seconds[0] = 48
        yield json.dumps(event(2, "turn_end", settlement_begin_ts=45)).encode()

    monkeypatch.setattr(fc, "predict", predict)
    monkeypatch.setattr(fc, "lines", source)
    result = asyncio.run(fc.run(a))
    assert called == [True] and result["coverage"]["eligible"] == 0
    last = records(a.output, "result")[-1]
    assert last["expected_s"] > 0 and last["prediction_ms"] > 0
    assert flag in last["flags"] and not last["errors"] and not last["train"]


def test_missing_or_overlapping_spans():
    assert fc.slowest({"other_wait_ms": 9000, "server_ms": 1000}, 10000) == (
        "other_wait",
        9000,
    )
    assert fc.slowest(
        {"server_ms": 9000, "lua_ms": 100, "firetuner_ms": 1000}, 10000
    ) == ("server", 9000)
    assert fc.slowest({}, 8000) == (None, None)


def test_maintenance_keeps_wall_and_active_spans_without_prejudging_the_turn():
    t = warm()
    b, h = begin(t, 2, decisions=3, maintenance_ms=777, active_ms=888)
    assert "maintenance_ms" not in b and "active_ms" not in b
    assert "777" not in str(fc.request(b, h))
    forecast(t, b)
    r = finish(t, 2, maintenance_ms=5000, active_ms=3000)
    assert r["wall_ms"] == 8000 and r["actual_s"] == 8
    assert r["maintenance_ms"] == 5000 and r["active_ms"] == 3000
    assert {"interrupted", "maintenance"} <= set(r["flags"])
    assert not r["train"] and not r["errors"] and not r["coverage_eligible"]
    b, _ = begin(t, 3)
    assert b["history_n"] == 1
    forecast(t, b)
    old = finish(t, 3)
    assert old["maintenance_ms"] is old["active_ms"] is None and old["train"]


def test_v4_quartiles_do_not_mix_decision_and_automatic_turns():
    t = fc.Tracker(20)
    for i, ms in enumerate([2000, 3000, 4000, 5000, 80000, 100000, 180000, 200000], 1):
        begin(t, i, decisions=0 if i <= 4 else 2, due=i, replay=True)
        finish(t, i, wall_ms=ms)
    a, h = begin(t, 9, decisions=0)
    d, _ = begin(t, 10, decisions=4)
    assert a["primary"] == d["primary"] == "group"
    assert a["anchors_ms"] == {"1": 2750, "2": 3500, "3": 4250}
    assert d["anchors_ms"] == {"1": 95000, "2": 140000, "3": 185000}
    assert a["typical_work"]["due"] == 2.5 and d["typical_work"]["due"] == 6.5
    assert "140.00s" not in fc.request(a, h)["messages"][0]["content"]
    f = t.forecast(
        a,
        {"status": "ok", "label": "3", "probabilities": {"1": 0.1, "2": 0.2, "3": 0.7}},
        181,
    )
    t.restore(f)
    row = finish(t, 9, wall_ms=4500)
    assert row["expected_s"] == 3.5 and row["prediction_ms"] == 3950
    assert row["label"] == "3" and row["sample_ms"] == 4250
    assert row["blend_ms"] == 3612.5 and row["probabilities"] == f["probabilities"]
    assert row["errors"]["blend_by_end"] == row["errors"]["blend"]
    assert row["current_rolling"]["model"]["n"] == 1


def test_v4_preserves_zero_spread_and_marks_fallback():
    t = fc.Tracker(10)
    b, _ = begin(t, 1, decisions=0)
    assert b["anchor_source"] == "fallback" and b["distinct_bins"] == 3
    finish(t, 1, wall_ms=3000)
    b, _ = begin(t, 2, decisions=0)
    assert b["distinct_bins"] == 1 and b["anchor_source"] == "quartiles"
    assert forecast(t, b, "3")["prediction_ms"] == 3000
    finish(t, 2, wall_ms=3500)
    d, _ = begin(t, 3, decisions=5)
    assert d["anchor_source"] == "fallback" and d["expected_ms"] == 30000


def test_v4_preserves_v3_archive_with_open_turn_and_scores_separately(tmp_path):
    t = fc.Tracker(10)
    b, _ = begin(t, 1, decisions=0, replay=True)
    prior = finish(t, 1, wall_ms=4000)
    b, _ = begin(t, 2, decisions=0)
    b.update(revision=3, anchors_ms={"1": 4000, "2": 20000, "3": 60000})
    f = t.forecast(
        b,
        {"status": "ok", "label": "1", "probabilities": {"1": 0.2, "2": 0.3, "3": 0.5}},
        41,
    )
    path = tmp_path / "archived.jsonl"
    write(
        path,
        {"kind": "session", "schema": fc.SCHEMA, "revision": 3, "window": 10},
        prior,
        b,
        f,
    )
    now = fc.Tracker(10)
    fc.restore(path, now)
    completed = finish(now, 2, wall_ms=5000)
    assert completed["revision"] == 3 and completed["prediction_ms"] == 36800
    assert (
        completed["coverage"]["eligible"] == 1
        and not completed["current_coverage"]["eligible"]
    )
    assert (
        completed["rolling"]["model"]["n"] == 1
        and not completed["current_rolling"]["model"]["n"]
    )
    write(path, completed)
    old_contents = path.read_bytes()
    target = tmp_path / "comparison.jsonl"
    options = fc.arguments(
        ["--compare-v3", "--input", str(path), "--output", str(target)]
    )
    out = fc.write_comparison(options)
    assert out["new_inference"] is False
    assert out["before_end"]["projection"]["mae_ms"] == 1000
    assert out["before_settlement"]["v3"]["mae_ms"] == 31800
    row = records(target, "v3_projection")[0]
    assert row["v3_ms"] == 36800 and row["projection_ms"] == 4000
    assert row["probabilities"] == f["probabilities"] and row["label"] == "1"
    assert path.read_bytes() == old_contents
    with pytest.raises(FileExistsError):
        fc.write_comparison(options)
    with pytest.raises(SystemExit):
        fc.arguments(["--compare-v3", "--input", str(path), "--output", str(target)])


@pytest.mark.parametrize(
    "weights", [{"1": 1}, {"1": 0.25, "2": 0.25, "3": 0.1}, {"1": -1, "2": 1, "3": 1}]
)
def test_bad_probability_projection_is_rejected(weights):
    with pytest.raises(ValueError):
        fc.estimate({"1": 10, "2": 30, "3": 50}, "1", weights)


def interrupt(t, i, reason="diplomacy", offset=5, lag=0, **fields):
    raw = event(i, "interruption", reason=reason, ts=i * 20 + offset, **fields)
    update = t.interruptions.update(
        t.pending[fc.parse(raw)["key"]], fc.parse(raw), raw["ts"] + lag
    )
    if update:
        t.restore(update)
    return update


def interrupted_history():
    t = fc.Tracker(10)
    begin(t, 1, decisions=0)
    first = interrupt(t, 1)
    assert first["cold_start"] and first["updated_expected_s"] == 5
    assert first["remaining_s"] == 0
    r = finish(t, 1, interrupted=True)
    assert r["interruption_updates"][0]["status"] == "cold_start"
    assert r["interruption_updates"][0]["actual_after_event_ms"] == 3000
    assert not t.history and not r["train"] and not r["errors"]
    return t


def test_update_uses_earlier_residual_without_editing_start_or_model():
    t = interrupted_history()
    b, h = begin(t, 2, decisions=0)
    f = forecast(t, b, "2")
    before = json.dumps([b, h, f, t.snapshot(), t.coverage()])
    u = interrupt(t, 2, offset=6, lag=0.25, wall_ms=888888, secret="ignored")
    assert u["history_n"] == u["usable_n"] == 1
    assert u["original_expected_s"] == 4 and u["updated_expected_s"] == 9
    assert u["remaining_s"] == 2.75 and u["change_s"] == 5
    assert "ignored" not in str(u) and "888888" not in str(u)
    assert json.dumps([b, h, f, t.snapshot(), t.coverage()]) == before
    r = finish(t, 2, interrupted=True)
    assert r["prediction_ms"] == f["prediction_ms"] and r["expected_s"] == 4.0
    assert r["interruption_updates"][0]["status"] == "scored"
    scores = r["interruption_metrics"]["last_scored_per_turn"]
    assert scores["original"]["mae_ms"] == 4000
    assert scores["updated"]["mae_ms"] == 1000
    assert not r["errors"] and r["current_coverage"]["eligible"] == 0


def test_repeat_occurrences_match_only_their_own_reason_and_index():
    t = fc.Tracker(10)
    begin(t, 1)
    interrupt(t, 1, offset=4.5)
    interrupt(t, 1, reason="disaster", offset=5)
    interrupt(t, 1, offset=6)
    finish(t, 1, interrupted=True)
    begin(t, 2)
    a = interrupt(t, 2, offset=4.5)
    assert interrupt(t, 2, offset=4.5) is None
    assert interrupt(t, 2, offset=4.4) is None
    b = interrupt(t, 2, reason="disaster", offset=4.5)
    c = interrupt(t, 2, offset=5.5)
    d = interrupt(t, 2, reason="world_congress", offset=6.2)
    assert [u["occurrence"] for u in (a, b, c, d)] == [1, 1, 2, 1]
    assert [u["remaining_s"] for u in (a, b, c)] == [3.5, 3, 2]
    assert d["cold_start"] and d["history_n"] == 0
    r = finish(t, 2, interrupted=True)
    m = r["interruption_metrics"]
    assert m["updates"]["scored"] == 3
    assert m["last_scored_per_turn"]["updated"]["n"] == 1
    assert m["last_scored_per_turn"]["updated"]["mae_ms"] == 500


@pytest.mark.parametrize(
    ("options", "status"),
    [
        ({"lag": 3}, "late"),
        ({"lag": 4}, "late"),
        ({"replay": True}, "replay"),
        ({"lag": 3.1, "offset": 4.2}, "no_reference"),
        ({"offset": 3}, "excluded"),
    ],
)
def test_late_or_ineligible_updates_never_enter_metrics(options, status):
    t = interrupted_history()
    begin(t, 2)
    interrupt(t, 2, **options)
    r = finish(t, 2, interrupted=True)
    u = r["interruption_updates"][0]
    assert u["status"] == status and not u["errors"]
    assert not r["interruption_metrics"]["last_scored_per_turn"]["updated"]["n"]


@pytest.mark.parametrize(
    "flags", [{"partial": True}, {"maintenance_ms": 2500}, {"user_pause_ms": 2500}]
)
def test_maintenance_and_partial_do_not_train_delay_history(flags):
    t = fc.Tracker(20)
    begin(t, 1)
    interrupt(t, 1)
    r = finish(t, 1, **flags)
    assert r["interruption_updates"][0]["status"] == "excluded"
    begin(t, 2)
    assert interrupt(t, 2)["cold_start"]


def test_no_future_leakage_or_undocumented_reasons():
    t = interrupted_history()
    begin(t, 2)
    t.interruptions.history.append(
        (
            1,
            48,
            [{"reason": "disaster", "occurrence": 1, "actual_after_event_ms": 40000}],
        )
    )
    t.interruptions.history.append(
        (
            3,
            38,
            [{"reason": "disaster", "occurrence": 1, "actual_after_event_ms": 40000}],
        )
    )
    assert interrupt(t, 2, "disaster")["cold_start"]
    assert fc.parse(event(2, "interruption", reason="custom private text")) is None
    assert fc.parse(event(2, "interruption", reason=[])) is None
    assert fc.parse(event(2, "unexpected")) is None


def test_interruption_signal_does_not_change_v4_coverage_or_scores():
    baseline = warm()
    updated = warm()
    for t in (baseline, updated):
        b, _ = begin(t, 2, decisions=0)
        forecast(t, b, at=42)
    interrupt(updated, 2, reason="turn_blocked")
    a = finish(baseline, 2)
    b = finish(updated, 2)
    for field in (
        "train",
        "errors",
        "flags",
        "prediction_ms",
        "coverage",
        "current_coverage",
        "rolling",
        "current_rolling",
    ):
        assert a[field] == b[field]


def test_pending_update_survives_restart_without_duplicate_or_model_call(
    tmp_path, monkeypatch
):
    a = args(tmp_path, "--follow")
    write(
        a.input,
        event(1),
        event(1, "interruption", ts=25, reason="turn_blocked"),
        event(1, "turn_end", interrupted=True, settlement_begin_ts=24),
    )
    # The same process may be restarted during an interruption, before turn_end.
    clock = [35.0]
    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: clock[0]))

    async def source(*args, **kwargs):
        for row in a.input.read_bytes().splitlines():
            yield row
        clock[0] = 40
        yield json.dumps(event(2, partial=False, decisions=0)).encode()
        clock[0] = 45
        for reason in ("unused", "turn_blocked", "turn_blocked"):
            yield json.dumps(event(2, "interruption", ts=45, reason=reason)).encode()

    monkeypatch.setattr(fc, "lines", source)
    a.stats_only = True
    asyncio.run(fc.run(a))
    assert len(records(a.output, "updated_forecast")) == 2
    assert not records(a.output, "stream_error")
    write(
        a.input,
        event(2),
        event(2, "interruption", ts=45, reason="turn_blocked"),
        event(2, "turn_end", settlement_begin_ts=44, interrupted=True),
    )

    async def replay(*args, **kwargs):
        for row in a.input.read_bytes().splitlines():
            yield row

    monkeypatch.setattr(fc, "lines", replay)
    clock[0] = 50
    result = asyncio.run(fc.run(a))
    assert result["interruption_metrics"]["updates"] == {"replay": 1, "scored": 1}
    assert len(records(a.output, "updated_forecast")) == 2
    final = records(a.output, "result")[-1]
    assert final["interruption_updates"][0]["updated_expected_s"] == 8
    assert not result["pending"]
