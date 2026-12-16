"""Summarize paired benchmark records. A mismatch invalidates the comparison."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from math import ceil, isfinite
from pathlib import Path
from statistics import median


def stats(values: list[float]) -> dict:
    values = sorted(x for x in values if x is not None)
    if not values:
        return {"n": 0, "median": None, "p95": None}
    return {
        "n": len(values),
        "median": round(median(values), 3),
        "p95": round(values[ceil(0.95 * len(values)) - 1], 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def summarize(records: list[dict]) -> dict:
    if not records:
        raise ValueError("no records")
    live = "total_ms" in records[0]
    groups = defaultdict(list)
    failures = []
    for i, r in enumerate(records, 1):
        if live != ("total_ms" in r):
            raise ValueError("do not mix complete turns and snapshot microbenchmarks")
        if not r.get("passed") or (
            live and (not r.get("checks") or not all(r["checks"].values()))
        ):
            failures.append(i)
        if not r.get("samples") or any(not s["ok"] for s in r["samples"]):
            failures.append(i)
        groups[r["mode"]].append(r)
    comparable = ("start_hash", "turn")
    if live:
        comparable += (
            "save_sha256",
            "end_hash",
            "advanced",
            "orders",
            "threats",
            "blockers",
            "events",
            "plan_hash",
            "returned_hash",
        )
    mismatched = [
        k for k in comparable if any(r.get(k) != records[0].get(k) for r in records)
    ]
    if live and len({bool(r.get("planner")) for r in records}) > 1:
        mismatched.append("model_coverage")
    if any(len({r.get("planner") for r in group}) != 1 for group in groups.values()):
        mismatched.append("model_input")
    if live and any(
        "returned_hash" in r and r.get("end_hash") != r.get("returned_hash")
        for r in records
    ):
        mismatched.append("audit")
    if live and any(
        r.get("total_ms") is None or not r.get("advanced") for r in records
    ):
        mismatched.append("turn_not_completed")
    if failures or mismatched:
        return {
            "valid": False,
            "n": len(records),
            "failed_rows": sorted(set(failures)),
            "mismatches": mismatched,
        }
    output = {
        "valid": True,
        "n": len(records),
        "kind": "turn" if live else "snapshot",
        "modes": {},
    }
    for mode, rows in groups.items():
        grouped = (
            [r["samples"] for r in rows]
            if live
            else [[s] for r in rows for s in r["samples"]]
        )
        results = {"cold_snapshot_ms": stats([r["cold"]["mcp_rtt_ms"] for r in rows])}
        for key in (
            "mcp_rtt_ms",
            "mcp_ms",
            "server_ms",
            "firetuner_ms",
            "firetuner_calls",
            "lua_ms",
            "bytes_sent",
            "bytes_received",
        ):
            totals = [
                sum(s[key] for s in sample)
                if all(s.get(key) is not None for s in sample)
                else None
                for sample in grouped
            ]
            results[key] = stats(totals)
        results["model_ms"] = stats(
            [s.get("model_ms") for sample in grouped for s in sample]
        )
        if live:
            results["total_ms"] = stats([r["total_ms"] for r in rows])
            results["turn_ms"] = stats(
                [r["total_ms"] / r["advanced"] for r in rows if r["advanced"]]
            )
            results["settlement_ms"] = stats(
                [s.get("settlement_ms") for sample in grouped for s in sample]
            )
            results["non_settlement_ms"] = stats(
                [
                    r["total_ms"]
                    - sum(s.get("settlement_ms") or 0 for s in r["samples"])
                    for r in rows
                ]
            )
            for key in (
                "get_turn_snapshot",
                "execute_turn_plan",
                "advance_until_event",
            ):
                results[key] = stats(
                    [
                        s["mcp_rtt_ms"]
                        for sample in grouped
                        for s in sample
                        if s["tool"] == key
                    ]
                )
        output["modes"][mode] = results
    if "fast" in groups:
        for mode in ("wire", "split"):
            if mode not in groups:
                continue
            metric = "total_ms" if live else "mcp_rtt_ms"
            baseline = output["modes"][mode][metric]["median"]
            fast = output["modes"]["fast"][metric]["median"]
            output["vs_" + mode] = {
                "ratio": round(baseline / fast, 4),
                "reduction_pct": round(100 * (1 - fast / baseline), 3),
            }
            if live and len(groups[mode]) == len(groups["fast"]):
                arms = [r for r in records if r["mode"] in (mode, "fast")]
                if all(
                    {a["mode"], b["mode"]} == {"fast", mode}
                    for a, b in zip(arms[::2], arms[1::2], strict=True)
                ):
                    output["vs_" + mode]["paired_savings_ms"] = [
                        round(a[metric] - b[metric], 3)
                        for a, b in zip(groups[mode], groups["fast"], strict=True)
                    ]
    return output


def planner_summary(records: list[dict]) -> dict:
    """Compare complete offline planner pairs, explicitly excluding recorded warmups."""
    if not records:
        raise ValueError("no planner records")
    bad = []
    reference = records[0]
    groups = defaultdict(list)
    prompts = defaultdict(set)
    seen = set()
    for index, r in enumerate(records, 1):
        mode, pair = r.get("mode"), r.get("pair")
        elapsed = r.get("model_ms")
        if (
            not r.get("passed")
            or r.get("finish_reason") != "stop"
            or not r.get("plan")
            or not r.get("choice")
            or r.get("choice") == "STOP"
            or r["choice"] not in (r.get("options") or [])
            or type(elapsed) not in (int, float)
            or not isfinite(elapsed)
            or elapsed <= 0
            or type(pair) is not int
            or pair < 0
            or r.get("warmup") is not (pair == 0)
            or not mode
            or not r.get("prompt_sha256")
            or (mode, pair) in seen
            or any(
                not r.get(key) or r[key] != reference.get(key)
                for key in ("state_hash", "model", "choice", "plan", "options")
            )
        ):
            bad.append(index)
            continue
        prompts[mode].add(r["prompt_sha256"])
        seen.add((mode, pair))
        if pair:
            groups[mode].append(r)
    pairs = sorted({pair for _, pair in seen if pair})
    issues = []
    if not pairs or pairs[0] != 1 or pairs[-1] != len(pairs) or len(groups) < 2:
        issues.append("missing_pairs")
    if any(len(hashes) != 1 for hashes in prompts.values()):
        issues.append("prompt_changed")
    if len(seen) != len(prompts) * len({pair for _, pair in seen}):
        issues.append("unbalanced")
    if bad or issues:
        return {"valid": False, "failed_rows": bad, "mismatches": issues}
    modes = {}
    for mode, group in groups.items():
        modes[mode] = {
            "model_ms": stats([r["model_ms"] for r in group]),
            **{
                k: stats([r.get("timings", {}).get(k) for r in group])
                for k in (
                    "prompt_n",
                    "prompt_ms",
                    "predicted_n",
                    "predicted_ms",
                    "cache_n",
                )
            },
        }
    out = {
        "valid": True,
        "kind": "planner",
        "pairs": len(pairs),
        "warmup_rows": sum(r["warmup"] for r in records),
        "modes": modes,
    }
    if "raw" in groups:
        base = {r["pair"]: r["model_ms"] for r in groups["raw"]}
        a = modes["raw"]["model_ms"]["median"]
        out["vs_raw"] = {}
        for mode in sorted(groups.keys() - {"raw"}):
            b = modes[mode]["model_ms"]["median"]
            by_pair = {r["pair"]: r["model_ms"] for r in groups[mode]}
            out["vs_raw"][mode] = {
                "saved_ms": round(a - b, 3),
                "reduction_pct": round(100 * (1 - b / a), 3),
                "paired_savings_ms": [round(base[i] - by_pair[i], 3) for i in pairs],
            }
    return out


def crossed_summary(records: list[dict]) -> dict:
    """Require a complete balanced wire x prompt test before reporting cells."""
    by_cell = defaultdict(list)
    for row in records:
        by_cell[(row["mode"], row.get("planner"))].append(row)
    arms = ("wire", "fast")
    inputs = ("raw", "compact")
    if (
        set(by_cell) != {(a, p) for a in arms for p in inputs}
        or len({len(group) for group in by_cell.values()}) != 1
    ):
        raise ValueError("balanced wire/fast by raw/compact groups required")
    # Reuse the full quality gates, including cross-arm outcomes. Model input
    # differences are intentional here, so give each cell a distinct label.
    result = summarize([{**r, "mode": r["mode"] + "_" + r["planner"]} for r in records])
    if not result["valid"]:
        return result
    for profile in inputs:
        arm = [r for r in records if r["planner"] == profile]
        hashes = {r.get("decision", {}).get("prompt_sha256") for r in arm}
        if len(hashes) != 1 or None in hashes:
            return {"valid": False, "mismatches": ["prompt_hash"]}
    choices = {r.get("decision", {}).get("choice") for r in records}
    if len(choices) != 1 or None in choices or "STOP" in choices:
        return {"valid": False, "mismatches": ["decision"]}
    if any(
        not any(
            s.get("model_ms") is not None and s["model_ms"] > 0 for s in row["samples"]
        )
        for row in records
    ):
        return {"valid": False, "mismatches": ["missing_model_time"]}
    result["kind"] = "crossed"
    cells = result["modes"]
    result["comparisons"] = {}
    for before, after in (
        ("wire_raw", "fast_raw"),
        ("wire_compact", "fast_compact"),
        ("wire_raw", "wire_compact"),
        ("fast_raw", "fast_compact"),
        ("wire_raw", "fast_compact"),
    ):
        a = cells[before]["total_ms"]["median"]
        b = cells[after]["total_ms"]["median"]
        result["comparisons"][before + "_to_" + after] = {
            "saved_ms": round(a - b, 3),
            "reduction_pct": round(100 * (1 - b / a), 3),
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, nargs="+")
    analysis = parser.add_mutually_exclusive_group()
    analysis.add_argument(
        "--crossed",
        action="store_true",
        help="Check a balanced communication x prompt design",
    )
    analysis.add_argument(
        "--planner",
        action="store_true",
        help="Check offline model pairs and exclude warmups",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    records = [
        json.loads(line)
        for path in args.input
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]
    if args.planner:
        summary = planner_summary(records)
    elif args.crossed:
        summary = crossed_summary(records)
    else:
        summary = summarize(records)
    report = json.dumps(summary, indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(report + "\n", encoding="utf-8")
    else:
        print(report)
    if not summary["valid"]:
        raise SystemExit(1)
