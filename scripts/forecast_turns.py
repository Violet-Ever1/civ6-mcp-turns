"""Forecast wall time from visible workload counts and completed turns only.

Run as a local sidecar. See docs/FORECAST.md for timestamps and eligibility.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import statistics
import time
from collections import Counter, deque
from pathlib import Path

import httpx

if __package__:
    from .monitor_turns import lines, local_client
else:
    from monitor_turns import lines, local_client

WORK = ("cities", "units", "ready_units", "tasks", "due", "decisions", "threats")
TIMES = (
    "wall_ms",
    "settlement_ms",
    "mcp_rtt_ms",
    "server_ms",
    "other_wait_ms",
    "firetuner_ms",
    "lua_ms",
)
COUNTS = ("tool_calls", "firetuner_calls")
MAINTENANCE = ("maintenance_ms", "user_pause_ms", "active_ms")
SCHEMA = "civ-forecast-v1"
REVISION = 4
COLD_SCALE_MS = 10000
INTERRUPTIONS = (
    "diplomacy",
    "disaster",
    "wonder",
    "natural",
    "project",
    "world_congress",
    "turn_blocked",
)


def number(v, optional=True, integer=False):
    if v is None and optional:
        return None
    if type(v) not in ((int,) if integer else (float, int)) or not 0 <= v < 1e12:
        raise ValueError("invalid number")
    return v


def parse(row):
    if not isinstance(row, dict) or not isinstance(row.get("kind"), str):
        raise TypeError("unknown event")
    if row["kind"] not in ("turn_begin", "turn_end", "interruption"):
        return None
    if row["kind"] == "interruption" and row.get("reason") not in INTERRUPTIONS:
        return None
    ident = row.get("id")
    if not isinstance(ident, str) or not 1 <= len(ident) <= 256:
        raise ValueError("expected unique turn id")
    for key in ("replay", "interrupted", "partial", "terminal"):
        if key in row and type(row[key]) is not bool:
            raise ValueError("invalid flag")
    result = {
        "key": hashlib.sha256(ident.encode()).hexdigest()[:24],
        "turn": number(row.get("turn"), False, True),
        "ts": number(row.get("ts"), False),
        "replay": row.get("replay", False),
        "interrupted": row.get("interrupted", False),
        "partial": row.get("partial", False),
        "terminal": row.get("terminal", False),
    }
    if row["kind"] == "interruption":
        result["reason"] = row["reason"]
    elif row["kind"] == "turn_begin":
        result["work"] = {k: number(row.get(k), integer=True) for k in WORK}
    else:
        result.update(
            {
                k: number(row.get(k))
                for k in (*TIMES, *MAINTENANCE, "settlement_begin_ts")
            }
        )
        result.update({k: number(row.get(k), integer=True) for k in COUNTS})
    return result


def reference(history):
    xs = [r["wall_ms"] for r in history]
    if not xs:
        return None, None
    m = statistics.median(xs)
    mad = statistics.median(abs(x - m) for x in xs)
    return round(m, 3), round(mad, 3)


def same_work(work, history):
    """Select only on workload available when the turn began."""
    choices = work.get("decisions")
    if choices is None:
        return "unknown", history
    if choices:
        return "decision", [h for h in history if (h["work"].get("decisions") or 0) > 0]
    return "automatic", [h for h in history if h["work"].get("decisions") == 0]


def prior(work, history):
    """Freeze within-cohort quartiles. Never borrow another group's wall times."""
    group, cohort = same_work(work, history)
    median, mad = reference(cohort)
    if cohort:
        expected = median
        source = "cohort"
    elif group == "automatic" and (
        settled := [h["settlement_ms"] for h in history if h.get("settlement_ms")]
    ):
        expected = round(statistics.median(settled), 3)
        source = "settlements"
    else:
        expected = {"automatic": 4000, "decision": 30000, "unknown": COLD_SCALE_MS}[
            group
        ]
        source = "prior"
    if len(cohort) >= 2:
        # Inclusive quartiles linearly interpolate at (n-1)*p.
        bins = statistics.quantiles(
            [h["wall_ms"] for h in cohort], n=4, method="inclusive"
        )
    elif cohort:
        bins = [expected] * 3
    else:
        bins = [expected * 0.75, expected, expected * 1.25]
    anchors = {str(k): round(v, 3) for k, v in enumerate(bins, 1)}
    typical = {}
    for field in ("decisions", "threats", "due"):
        known = [h["work"][field] for h in cohort if h["work"].get(field) is not None]
        typical[field] = statistics.median(known) if known else None
    width = max(expected * (0.5 if len(cohort) < 4 else 0.25), 2 * (mad or 0))
    return {
        "cohort": group,
        "cohort_n": len(cohort),
        "cohort_mad_ms": mad,
        "anchors_ms": anchors,
        "anchor_source": "quartiles" if cohort else "fallback",
        "distinct_bins": len(set(anchors.values())),
        "typical_work": typical,
        "expected_ms": expected,
        "expected_s": round(expected / 1000, 3),
        "expected_source": source,
        "primary": "group",
        "expected_range_ms": [
            round(max(0, expected - width), 3),
            round(expected + width, 3),
        ],
    }


def request(begin, history):
    """Compare current counts with typical demand without sending a target label."""
    context = begin if "typical_work" in begin else prior(begin["work"], history)
    low, mid, high = (context["anchors_ms"][k] / 1000 for k in ("1", "2", "3"))

    def values(work):
        return "/".join(
            str(work[k]) if work.get(k) is not None else "?"
            for k in ("decisions", "threats", "due")
        )

    prompt = (
        f"Forecast turn time: 1=short {low:.2f}s, 2=typical {mid:.2f}s, 3=long {high:.2f}s.\n"
        f"Decisions/threats/tasks. Typical {values(context['typical_work'])}, now {values(begin['work'])}. Reply 1, 2 or 3."
    )
    return {
        "model": "civ-monitor",
        "seed": 7,
        "temperature": 1,
        "top_p": 1,
        "top_k": 0,
        "min_p": 0,
        "max_tokens": 3,
        "cache_prompt": True,
        "logprobs": True,
        "top_logprobs": 64,
        "post_sampling_probs": True,
        "messages": [{"role": "user", "content": prompt}],
        "grammar": 'root ::= "1" | "2" | "3"',
    }


def probabilities(choice):
    """Keep only a complete set of three single-token probabilities."""
    content = (choice.get("logprobs") or {}).get("content") or []
    if not content:
        return None
    values = {}
    for candidate in content[0].get("top_probs", []):
        label = candidate["token"]
        if label not in ("1", "2", "3"):
            continue
        probability = number(candidate["prob"], False)
        if probability > 1 or label in values:
            raise ValueError("invalid probability")
        values[label] = probability
    total = sum(values.values())
    if len(values) != 3 or not total:
        return None
    return {k: v / total for k, v in values.items()}


def slowest(end, wall):
    """Report a leading observed span without adding overlapping intervals."""
    spans = {
        "other_wait": end.get("other_wait_ms"),
        "settlement": end.get("settlement_ms"),
        "firetuner": end.get("firetuner_ms"),
        "lua": end.get("lua_ms"),
    }
    if spans["other_wait"] is not None and spans["other_wait"] >= wall * 0.5:
        label = "other_wait"
    else:
        label = max(
            ("settlement", "firetuner", "lua"), key=lambda name: spans[name] or 0
        )
        server = end.get("server_ms")
        if server is not None and (spans[label] or 0) < server * 0.5:
            return "server", server
        if (spans["other_wait"] or 0) > (spans[label] or 0):
            label = "other_wait"
    return (label, spans[label]) if spans[label] else (None, None)


async def predict(client, port, payload, timeout):
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("invalid loopback port")
    start = time.perf_counter()
    try:
        async with asyncio.timeout(timeout):
            resp = await client.post(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json=payload,
                follow_redirects=False,
            )
            resp.raise_for_status()
            data = resp.json()
        choice = data["choices"][0]
        message = choice["message"]
        label = message["content"]
        if (
            choice["finish_reason"] != "stop"
            or message.get("tool_calls")
            or not isinstance(label, str)
            or label not in ("1", "2", "3")
        ):
            raise ValueError("invalid label")
        info = data.get("timings") or {}
        ans = {
            "status": "ok",
            "label": label,
            "probabilities": probabilities(choice),
            "prefill_ms": number(info.get("prompt_ms")),
            "decode_ms": number(info.get("predicted_ms")),
        }
    except (TimeoutError, httpx.TimeoutException):
        ans = {"status": "timeout"}
    except httpx.HTTPError as exc:
        ans = {"status": "unavailable", "error_type": type(exc).__name__}
    except (
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        RecursionError,
    ):
        ans = {"status": "invalid"}
    ans["model_ms"] = round((time.perf_counter() - start) * 1000, 3)
    return ans


def estimate(anchors, label, weights):
    if label not in ("1", "2", "3"):
        raise ValueError("invalid model label")
    if weights is None:
        return anchors[label]
    if set(weights) != {"1", "2", "3"} or not math.isclose(
        sum(weights.values()), 1, abs_tol=1e-6
    ):
        raise ValueError("invalid normalized probabilities")
    return round(sum(anchors[k] * number(v, False) for k, v in weights.items()), 3)


def error(actual, estimate):
    delta = actual - estimate
    return {
        "signed_ms": round(delta, 3),
        "abs_ms": round(abs(delta), 3),
        "ape_pct": round(100 * abs(delta) / actual, 4),
    }


def metrics(errors):
    if not errors:
        return {"n": 0}
    vals = sorted(r["abs_ms"] for r in errors)
    return {
        "n": len(vals),
        "mae_ms": round(statistics.mean(vals), 3),
        "mape_pct": round(statistics.mean(r["ape_pct"] for r in errors), 3),
        "p90_abs_ms": vals[math.ceil(0.9 * len(vals)) - 1],
        "rmse_ms": round(math.sqrt(statistics.mean(x * x for x in vals)), 3),
        "bias_ms": round(statistics.mean(r["signed_ms"] for r in errors), 3),
    }


def prior_weight(history):
    """Freeze a conservative weight before observing the next completion."""
    paired = [
        h["errors"]
        for h in history
        if "model" in h.get("errors", {}) and h.get("revision") == REVISION
    ]
    if len(paired) < 4:
        return 0.25
    stat = statistics.mean(x["paired_group"]["abs_ms"] for x in paired)
    model = statistics.mean(x["model"]["abs_ms"] for x in paired)
    # Equal recent error gives the model one quarter of the weight.
    if stat + model == 0:
        return 0.25
    return round(min(0.75, max(0.05, stat / (stat + 3 * model))), 4)


def spike_limits(history):
    limits = {}
    for field in TIMES[1:]:
        xs = [r[field] for r in history if r.get(field) is not None]
        if len(xs) >= 3:
            median = statistics.median(xs)
            mad = statistics.median(abs(x - median) for x in xs)
            limits[field] = round(median + max(250, 0.5 * median, 2 * mad), 3)
    return limits


class InterruptionUpdates:
    """Independent timing channel. Never update V4 forecasts or model inputs."""

    def __init__(self, window):
        self.pending = {}
        self.history = deque(maxlen=window)
        self.pairs = deque(maxlen=window)
        self.counts = Counter()

    def update(self, b, event, now):
        reason = event["reason"]
        at = event["ts"]
        if (
            reason not in INTERRUPTIONS
            or event["turn"] != b["turn"]
            or event["key"] != b["key"]
        ):
            return None
        previous = self.pending.get(b["key"], [])
        if not b["begin_ts"] <= at <= now + 0.05 or (
            previous and at < previous[-1]["event_ts"]
        ):
            return None
        matching = [u for u in previous if u["reason"] == reason]
        if matching and matching[-1]["event_ts"] == at:
            return None
        # Match the same occurrence within each earlier turn, never a residual
        # from the current turn or an unrelated event.
        ordinal = len(matching) + 1
        residuals = [
            u["actual_after_event_ms"]
            for turn, end_ts, updates in self.history
            if turn < b["turn"] and end_ts <= at
            for u in updates
            if u["reason"] == reason and u["occurrence"] == ordinal
        ]
        replay = b["replay"] or event["replay"]
        elapsed = max(0, round((at - b["begin_ts"]) * 1000, 3))
        lag = 0 if replay else max(0, round((now - at) * 1000, 3))
        known = elapsed + lag
        # If delivery was delayed, a completed interval shorter than that lag
        # can no longer describe the remaining wait.
        viable = [x for x in residuals if x > lag]
        original = b.get("expected_ms")
        if viable:
            updated = round(elapsed + statistics.median(viable), 3)
            source = "median_after_event"
        else:
            updated = round(max(original or 0, known), 3)
            source = "elapsed_floor"
        return {
            "kind": "updated_forecast",
            "key": b["key"],
            "turn": b["turn"],
            "ts": now,
            "event_ts": at,
            "reason": reason,
            "occurrence": ordinal,
            "replay": replay,
            "elapsed_ms": elapsed,
            "delivery_ms": lag,
            "source": source,
            "history_n": len(residuals),
            "usable_n": len(viable),
            "cold_start": not residuals,
            "original_expected_s": round(original / 1000, 3)
            if original is not None
            else None,
            "updated_expected_ms": updated,
            "updated_expected_s": round(updated / 1000, 3),
            "remaining_s": round(max(0, updated - known) / 1000, 3),
            "change_s": round((updated - original) / 1000, 3)
            if original is not None
            else None,
        }

    def complete(self, row):
        """Score each timestamped update at the end, keeping the original fixed."""
        result = []
        cutoff = row["settlement_begin_ts"]
        flags = set(row["flags"])
        for u in self.pending.get(row["key"], []):
            bad = (
                "invalid_clock" in flags
                or not row["begin_ts"] <= u["event_ts"] < row["end_ts"]
                or (
                    cutoff is not None
                    and not row["cutoff_derived"]
                    and u["event_ts"] < cutoff
                )
                or u["elapsed_ms"] >= row["wall_ms"]
            )
            usable = not bad and not flags.intersection(
                {"partial", "maintenance", "user_pause"}
            )
            if not usable:
                status = "excluded"
            elif u["replay"] or "replay" in flags:
                status = "replay"
            elif not u["event_ts"] <= u["ts"] < row["end_ts"]:
                status = "late"
            elif u["cold_start"]:
                status = "cold_start"
            elif not u["usable_n"] or row["expected_ms"] is None:
                status = "no_reference"
            else:
                status = "scored"
            errors = {}
            if status == "scored":
                errors = {
                    "original": error(row["wall_ms"], row["expected_ms"]),
                    "updated": error(row["wall_ms"], u["updated_expected_ms"]),
                }
            result.append(
                {
                    "reason": u["reason"],
                    "occurrence": u["occurrence"],
                    "event_ts": u["event_ts"],
                    "forecast_ts": u["ts"],
                    "updated_expected_s": u["updated_expected_s"],
                    "updated_expected_ms": u["updated_expected_ms"],
                    "original_expected_s": u["original_expected_s"],
                    "history_n": u["history_n"],
                    "status": status,
                    "errors": errors,
                    "actual_after_event_ms": round(row["wall_ms"] - u["elapsed_ms"], 3)
                    if usable
                    else None,
                }
            )
        return result

    def restore(self, row):
        if row["kind"] == "updated_forecast":
            self.pending.setdefault(row["key"], []).append(row)
            return
        self.pending.pop(row["key"], None)
        updates = row.get("interruption_updates", [])
        if not updates:
            return
        self.counts.update(u["status"] for u in updates)
        valid = [u for u in updates if u["actual_after_event_ms"] is not None]
        if valid:
            self.history.append((row["turn"], row["end_ts"], valid))
        # Give one vote per completed turn in the aggregate, regardless of
        # repeated popups. Per-update results remain in the audit record.
        pair = next((u["errors"] for u in reversed(updates) if u["errors"]), None)
        if pair:
            self.pairs.append(pair)

    def summary(self):
        return {
            "updates": dict(self.counts),
            "last_scored_per_turn": {
                k: metrics([p[k] for p in self.pairs]) for k in ("original", "updated")
            },
        }


class Tracker:
    def __init__(self, window):
        self.history = deque(maxlen=window)
        self.interruptions = InterruptionUpdates(window)
        self.errors = {
            k: deque(maxlen=window)
            for k in (
                "stat",
                "paired_stat",
                "model",
                "blend_stat",
                "blend",
                "group",
                "model_by_end",
                "during_settlement",
                "group_by_end",
                "paired_group",
                "blend_group",
                "blend_by_end",
                "blend_group_by_end",
            )
        }
        self.current_errors = {k: deque(maxlen=window) for k in self.errors}
        self.pending = {}
        self.predictions = {}
        self.done = set()
        self.counts = Counter()
        self.current_counts = Counter()

    def restore(self, row):
        key = row.get("key")
        if row["kind"] == "start" and key not in self.done:
            self.pending[key] = row
        elif row["kind"] == "forecast" and key in self.pending:
            self.predictions[key] = row
        elif row["kind"] == "updated_forecast" and key in self.pending:
            self.interruptions.restore(row)
        elif row["kind"] == "result" and key not in self.done:
            self.interruptions.restore(row)
            self.done.add(key)
            self.pending.pop(key, None)
            self.predictions.pop(key, None)
            if row["train"]:
                self.history.append(row)
            for name, err in row["errors"].items():
                self.errors[name].append(err)
                if row.get("revision") == REVISION:
                    self.current_errors[name].append(err)
            self.counts.update(row["flags"])
            self.counts["results"] += 1
            self.counts["status_" + row["status"]] += 1
            if row.get("coverage_eligible"):
                counters = [self.counts]
                if row.get("revision") == REVISION:
                    counters.append(self.current_counts)
                for counts in counters:
                    counts["eligible"] += 1
                    counts["before_settlement"] += int("model" in row["errors"])
                    counts["before_end"] += int("model_by_end" in row["errors"])

    def coverage(self, *, current=False):
        counts = self.current_counts if current else self.counts
        n = counts["eligible"]
        return {
            "eligible": n,
            **{
                k: {
                    "n": counts[k],
                    "percent": round(100 * counts[k] / n, 2) if n else None,
                }
                for k in ("before_settlement", "before_end")
            },
        }

    def snapshot(self, *, current=False):
        rows = self.current_errors if current else self.errors
        return {name: metrics(xs) for name, xs in rows.items()}

    def start(self, r, now):
        history = [
            h for h in self.history if h["end_ts"] <= r["ts"] and h["turn"] < r["turn"]
        ]
        median, mad = reference(history)
        begin = {
            **r,
            "begin_ts": r["ts"],
            "ts": now,
            "kind": "start",
            "baseline_ms": median,
            "mad_ms": mad,
            "history_n": len(history),
            "cold_start": not history,
            "revision": REVISION,
            "blend_weight": prior_weight(same_work(r["work"], history)[1]),
            "spike_limits_ms": spike_limits(history),
            **prior(r["work"], history),
        }
        return begin, history

    def forecast(self, begin, answer, now):
        pred = None
        band = None
        blend = None
        if answer["status"] == "ok":
            anchors = begin["anchors_ms"]
            p = answer.get("probabilities")
            pred = estimate(anchors, answer["label"], p)
            answer = {
                **answer,
                "sample_ms": anchors[answer["label"]],
                "method": "probability_mean" if p else "sample",
                "top_label": max(p, key=p.get) if p else None,
            }
            if begin.get("blend_weight") is not None:
                base = begin.get("expected_ms", begin["baseline_ms"])
                blend = round(base + begin["blend_weight"] * (pred - base), 3)
            # Heuristic spread, not a calibrated prediction interval.
            width = max(
                pred * (0.5 if begin.get("cohort_n", begin["history_n"]) < 4 else 0.25),
                2 * (begin.get("cohort_mad_ms", begin["mad_ms"]) or 0),
            )
            band = [round(max(0, pred - width), 3), round(pred + width, 3)]
        return dict(
            kind="forecast",
            ts=now,
            key=begin["key"],
            turn=begin["turn"],
            baseline_ms=begin["baseline_ms"],
            cold_start=begin["cold_start"],
            prediction_ms=pred,
            expected_s=begin.get("expected_s"),
            partial=begin.get("partial", False),
            revision=begin.get("revision", 1),
            blend_ms=blend,
            blend_weight=begin.get("blend_weight"),
            range_ms=band,
            **answer,
        )

    def finish(self, end, now):
        key = end["key"]
        b = self.pending[key]
        f = self.predictions.get(key, {})
        if b["turn"] != end["turn"] or end["ts"] <= b["begin_ts"]:
            raise ValueError("mismatched interval")
        wall = end["wall_ms"]
        if wall is None:
            wall = round(1000 * (end["ts"] - b["begin_ts"]), 3)
        if wall < 0.001:
            raise ValueError("invalid duration")
        cutoff = end["settlement_begin_ts"]
        derived = cutoff is None and end["settlement_ms"] is not None
        if derived:
            cutoff = end["ts"] - end["settlement_ms"] / 1000
        bad_clock = (
            cutoff is not None and not b["begin_ts"] <= cutoff <= end["ts"]
        ) or end["ts"] > now + 0.05
        replay = b["replay"] or end["replay"]
        partial = b.get("partial", False) or end.get("partial", False)
        maintenance = (end.get("maintenance_ms") or 0) > 0
        user_pause = (end.get("user_pause_ms") or 0) > 0
        interrupted = (
            b["interrupted"]
            or end["interrupted"]
            or partial
            or maintenance
            or user_pause
        )
        eligible = not (replay or interrupted or bad_clock or b["cold_start"])
        baseline = b["baseline_ms"]
        valid = f.get("status") == "ok"
        late = (
            f.get("status") == "late"
            or not f
            or (cutoff is not None and f["ts"] >= cutoff and valid)
        )
        flags = [
            k
            for k, v in {
                "replay": replay,
                "interrupted": interrupted,
                "partial": partial,
                "maintenance": maintenance,
                "user_pause": user_pause,
                "invalid_clock": bad_clock,
                "cold_start": b["cold_start"],
                "no_cutoff": cutoff is None,
                "model_unmeasured": not valid,
                "late": late and not replay,
                "start_late": cutoff is not None and b["ts"] >= cutoff and not replay,
            }.items()
            if v
        ]
        errors = {}
        expected = b.get("expected_ms")
        v3 = expected is not None and b.get("revision", 1) >= 3
        phase = (
            "unmeasured"
            if not valid
            else "after_end"
            if f["ts"] >= end["ts"]
            else "unknown"
            if cutoff is None
            else "settling"
            if late
            else "before_settlement"
        )
        coverage_eligible = (
            v3 and eligible and cutoff is not None and b["ts"] < end["ts"]
        )
        if coverage_eligible and phase in ("before_settlement", "settling"):
            errors["model_by_end"] = error(wall, f["prediction_ms"])
            errors["group_by_end"] = error(wall, expected)
            if b.get("revision") == REVISION and f.get("blend_ms") is not None:
                errors["blend_by_end"] = error(wall, f["blend_ms"])
                errors["blend_group_by_end"] = errors["group_by_end"]
            if phase == "settling":
                errors["during_settlement"] = errors["model_by_end"]
        if eligible and cutoff is not None and b["ts"] < cutoff:
            errors["stat"] = error(wall, baseline)
            if v3:
                errors["group"] = error(wall, expected)
                if wall > b["expected_range_ms"][1]:
                    flags.append("expected_overrun")
            if valid and not late:
                errors["model"] = error(wall, f["prediction_ms"])
                errors["paired_stat"] = errors["stat"]
                if v3:
                    errors["paired_group"] = errors["group"]
                if f.get("blend_ms") is not None:
                    errors["blend"] = error(wall, f["blend_ms"])
                    errors["blend_stat"] = errors["stat"]
                    if v3:
                        errors["blend_group"] = errors["group"]
            if wall > baseline + max(250, 0.25 * baseline, 2 * b["mad_ms"]):
                flags.append("baseline_overrun")
            if "model" in errors and wall > f["range_ms"][1]:
                flags.append("forecast_overrun")
            for field, threshold in b.get("spike_limits_ms", {}).items():
                if end.get(field) is not None and end[field] > threshold:
                    flags.append(field.removesuffix("_ms") + "_spike")
        slow, slow_ms = slowest(end, wall)
        row = dict(
            kind="result",
            expected_s=b.get("expected_s"),
            expected_ms=expected,
            expected_source=b.get("expected_source"),
            expected_range_ms=b.get("expected_range_ms"),
            cohort=b.get("cohort"),
            cohort_n=b.get("cohort_n"),
            primary=b.get("primary"),
            probabilities=f.get("probabilities"),
            distinct_bins=b.get("distinct_bins"),
            anchor_source=b.get("anchor_source"),
            anchors_ms=b.get("anchors_ms"),
            actual_s=round(wall / 1000, 3),
            delta_s=round((wall - expected) / 1000, 3)
            if expected is not None
            else None,
            leading_span=slow,
            leading_s=round(slow_ms / 1000, 3) if slow_ms is not None else None,
            coverage_eligible=coverage_eligible,
            model_phase=phase,
            model_method=f.get("method"),
            top_label=f.get("top_label"),
            sample_ms=f.get("sample_ms"),
            ts=now,
            key=key,
            turn=end["turn"],
            work=b["work"],
            begin_ts=b["begin_ts"],
            end_ts=end["ts"],
            settlement_begin_ts=cutoff,
            cutoff_derived=derived,
            **{k: end.get(k) for k in (*TIMES[1:], *COUNTS, *MAINTENANCE)},
            terminal=end.get("terminal", False),
            wall_ms=wall,
            baseline_ms=baseline,
            prediction_ms=f.get("prediction_ms"),
            range_ms=f.get("range_ms"),
            forecast_ts=f.get("ts") if valid else None,
            revision=b.get("revision", 1),
            blend_ms=f.get("blend_ms"),
            blend_weight=b.get("blend_weight"),
            model_ms=f.get("model_ms"),
            label=f.get("label"),
            status=f.get("status", "late"),
            flags=flags,
            train=not interrupted and not bad_clock,
            errors=errors,
        )
        row["interruption_updates"] = self.interruptions.complete(row)
        self.restore(row)
        row["interruption_metrics"] = self.interruptions.summary()
        row["rolling"] = self.snapshot()
        row["coverage"] = self.coverage()
        row["current_coverage"] = self.coverage(current=True)
        row["current_rolling"] = self.snapshot(current=True)
        return row


def journal(path):
    with path.open("rb") as stream:
        for i, line in enumerate(stream):
            if not line.endswith(b"\n"):
                raise ValueError("incomplete output record")
            row = json.loads(line)
            if not isinstance(row, dict):
                raise TypeError("invalid journal")
            if i == 0 and row.get("schema") != SCHEMA:
                raise ValueError("unrecognized journal")
            yield row


def restore(path, tracker):
    if path.exists():
        for row in journal(path):
            tracker.restore(row)


def compare_v3(path):
    """Replay recorded probabilities on V4 anchors only. Never run a new model."""
    history = deque(maxlen=10000)
    window = 20
    open_turns = {}
    metrics_by_gate = {
        key: {"v3": [], "group": [], "projection": []}
        for key in ("before_settlement", "before_end")
    }
    seen = set()
    for r in journal(path):
        kind = r["kind"]
        key = r.get("key")
        if kind == "session":
            window = r.get("window", 20)
        elif kind == "start" and r.get("revision") == 3 and key not in seen:
            # Freeze the same historical sample window before reading the forecast or result.
            older = [
                h
                for h in list(history)[-window:]
                if h["end_ts"] <= r["begin_ts"] and h["turn"] < r["turn"]
            ]
            open_turns[key] = (prior(r["work"], older), None)
        elif kind == "forecast" and key in open_turns:
            open_turns[key] = (open_turns[key][0], r)
        elif kind == "result" and key not in seen:
            seen.add(key)
            if r["train"]:
                history.append(r)
            if key not in open_turns:
                continue
            context, f = open_turns.pop(key)
            if not f or f["status"] != "ok" or "model_by_end" not in r["errors"]:
                continue
            anchors = context["anchors_ms"]
            probabilities = f.get("probabilities")
            projected = estimate(anchors, f["label"], probabilities)
            values = {
                "v3": f["prediction_ms"],
                "group": r["expected_ms"],
                "projection": projected,
            }
            errors = {k: error(r["wall_ms"], v) for k, v in values.items()}
            strict = "model" in r["errors"]
            for k, e in errors.items():
                metrics_by_gate["before_end"][k].append(e)
                if strict:
                    metrics_by_gate["before_settlement"][k].append(e)
            yield {
                "kind": "v3_projection",
                "turn": r["turn"],
                "key": key,
                "cohort": context["cohort"],
                "label": f["label"],
                "probabilities": probabilities,
                "top_label": f.get("top_label"),
                "v3_ms": values["v3"],
                "group_ms": values["group"],
                "wall_ms": r["wall_ms"],
                "conditional_anchors_ms": anchors,
                "projection_ms": projected,
                "errors": errors,
                "before_settlement": strict,
                "new_inference": False,
            }
    yield {
        "kind": "projection_summary",
        "new_inference": False,
        **{
            gate: {name: metrics(errs) for name, errs in section.items()}
            for gate, section in metrics_by_gate.items()
        },
    }


def write_comparison(args):
    rows = compare_v3(args.input)
    first = next(rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        last = first
        print(json.dumps(first, allow_nan=False), file=stream)
        for row in rows:
            print(json.dumps(row, allow_nan=False), file=stream)
            last = row
    return last


async def run(args):
    started = time.time()
    tracker = Tracker(args.window)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    restore(args.output, tracker)
    with args.output.open("a", encoding="utf-8") as output:

        def write(row):
            print(
                json.dumps(row, separators=(",", ":"), allow_nan=False),
                file=output,
                flush=True,
            )

        write(
            {
                "kind": "session",
                "schema": SCHEMA,
                "revision": REVISION,
                "ts": started,
                "window": args.window,
            }
        )
        for key, b in tracker.pending.items():
            if key not in tracker.predictions:
                row = tracker.forecast(b, {"status": "restarted"}, time.time())
                tracker.restore(row)
                write(row)
        async with local_client(args.timeout) as client:

            async def worker(begin, payload):
                answer = await predict(client, args.port, payload, args.timeout)
                row = tracker.forecast(begin, answer, time.time())
                if begin["key"] not in tracker.pending:
                    row["status"] = "late"
                tracker.restore(row)
                write(row)

            active = None
            active_key = None
            async with asyncio.TaskGroup() as group:
                async for line in lines(
                    args.input,
                    follow=args.follow,
                    tail=False,
                    idle_exit=args.idle_exit,
                    poll=args.poll,
                ):
                    try:
                        r = parse(json.loads(line.decode("utf-8-sig")))
                        if r is None:
                            continue
                        key = r["key"]
                        if key in tracker.done:
                            continue
                        now = time.time()
                        if "reason" in r:
                            if key not in tracker.pending:
                                continue
                            r["replay"] = (
                                r["replay"] or not args.follow or r["ts"] < started
                            )
                            update = tracker.interruptions.update(
                                tracker.pending[key], r, now
                            )
                            if update:
                                update["ts"] = time.time()
                                write(update)
                                tracker.restore(update)
                        elif "work" in r:
                            if key in tracker.pending:
                                continue
                            r["replay"] = (
                                r["replay"] or not args.follow or r["ts"] < started
                            )
                            if r["ts"] > now + 0.05:
                                raise ValueError("future timestamp")
                            begin, history = tracker.start(r, now)
                            tracker.restore(begin)
                            write(begin)
                            status = (
                                "replay"
                                if r["replay"]
                                else "disabled"
                                if args.stats_only
                                else "busy"
                                if active and not active.done()
                                else None
                            )
                            if status:
                                row = tracker.forecast(
                                    begin, {"status": status}, time.time()
                                )
                                tracker.restore(row)
                                write(row)
                            else:
                                active_key = key
                                active = group.create_task(
                                    worker(begin, request(begin, history))
                                )
                                await asyncio.sleep(0)
                        elif key in tracker.pending:
                            result = tracker.finish(r, now)
                            if (
                                key == active_key
                                and active is not None
                                and not active.done()
                            ):
                                active.cancel()
                                await asyncio.sleep(0)
                                write(
                                    {
                                        "kind": "forecast",
                                        "key": key,
                                        "turn": r["turn"],
                                        "ts": now,
                                        "status": "late",
                                        "prediction_ms": None,
                                    }
                                )
                            write(result)
                        else:
                            raise ValueError("missing start")
                    except (ValueError, TypeError, RecursionError, KeyError):
                        write(
                            {
                                "kind": "stream_error",
                                "ts": time.time(),
                                "error": "invalid_event",
                            }
                        )
        summary = {
            "kind": "summary",
            "ts": time.time(),
            "rolling": tracker.snapshot(),
            "interruption_metrics": tracker.interruptions.summary(),
            "current_rolling": tracker.snapshot(current=True),
            "coverage": tracker.coverage(),
            "current_coverage": tracker.coverage(current=True),
            "counts": dict(tracker.counts),
            "pending": len(tracker.pending),
        }
        write(summary)
        return summary


def arguments(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--follow", action="store_true")
    ap.add_argument(
        "--compare-v3",
        action="store_true",
        help="Project archived V3 probabilities onto cohort quartiles offline",
    )
    ap.add_argument("--stats-only", action="store_true")
    ap.add_argument("--port", type=int, default=18087)
    ap.add_argument("--poll", type=float, default=0.02)
    ap.add_argument("--timeout", type=float, default=4)
    ap.add_argument("--idle-exit", type=float, default=0)
    ap.add_argument("--window", type=int, default=20)
    args = ap.parse_args(argv)
    if args.compare_v3 and (args.follow or args.output.exists()):
        ap.error("comparison requires a closed journal and a new output file")
    for p in (args.input, args.output):
        if str(p).startswith(("\\\\", "//")) or str(p.resolve()).startswith(
            ("\\\\", "//")
        ):
            ap.error("local paths required")
    if (
        any(p.exists() and not p.is_file() for p in (args.input, args.output))
        or args.output.is_symlink()
    ):
        ap.error("regular input and output files required")
    if args.input.resolve() == args.output.resolve() or (
        args.input.exists()
        and args.output.exists()
        and args.input.samefile(args.output)
    ):
        ap.error("use separate files")
    if not args.follow and not args.input.is_file():
        ap.error("input file required without --follow")
    if not (
        1024 <= args.port <= 65535
        and 0.01 <= args.poll <= 60
        and 0.05 <= args.timeout <= 60
        and 0 <= args.idle_exit < 1e8
        and 3 <= args.window <= 10000
    ):
        ap.error("invalid options")
    return args


if __name__ == "__main__":
    try:
        options = arguments()
        summary = (
            write_comparison(options)
            if options.compare_v3
            else asyncio.run(run(options))
        )
        print(json.dumps(summary, indent=2))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
