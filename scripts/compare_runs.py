"""Compare paired evaluations locally. No inference, telemetry or deployment calls."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import tempfile

MAX_BYTES = 32 * 1024 * 1024
MAX_TASKS = 100_000
MAX_VALUE = 2**53 - 1
RULE_VERSION = "paired-native-v1"
Z_NUM, Z_DEN = 49, 25  # 1.96 for a two-sided 95% Wilson interval
LABELS = ("variant", "workload", "cohort", "evaluator", "definition", "cost_basis")
WINDOW = ("window_start", "window_end")
FLAGS = ("stable", "all_attempts")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_number(_):
    raise ValueError("Expected finite integers")


def load_input(raw: bytes) -> dict:
    if len(raw) > MAX_BYTES:
        raise ValueError("Input exceeds 32 MiB")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                          parse_constant=_reject_number, parse_float=_reject_number)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Invalid UTF-8 JSON") from exc


def _fields(obj, keys, path):
    if not isinstance(obj, dict):
        raise ValueError(f"{path} must be an object")
    for key in keys:
        if key not in obj:
            raise ValueError(f"Missing {path}.{key}")
    if len(obj) != len(keys):
        raise ValueError(f"Unexpected field in {path}")


def _integer(value, path, low=0, high=MAX_VALUE):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{path} must be an integer in [{low}, {high}]")


def _label(value, path):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,96}", value):
        raise ValueError(f"Invalid identifier at {path}")


def _validate_run(run, name):
    _fields(run, (*LABELS, *WINDOW, *FLAGS, "tasks"), name)
    for key in LABELS:
        _label(run[key], f"{name}.{key}")
    for key in FLAGS:
        if type(run[key]) is not bool:
            raise ValueError(f"{name}.{key} must be a boolean")
    for key in WINDOW:
        stamp = run[key]
        if not isinstance(stamp, str) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp):
            raise ValueError(f"{name}.{key} must be UTC (YYYY-MM-DDTHH:MM:SSZ)")
        datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    if run["window_start"] >= run["window_end"]:
        raise ValueError(f"Empty or reversed window in {name}")
    if not isinstance(run["tasks"], list) or len(run["tasks"]) > MAX_TASKS:
        raise ValueError(f"{name}.tasks must be an array of at most {MAX_TASKS} tasks")
    indexed = {}
    for i, t in enumerate(run["tasks"]):
        path = f"{name}.tasks[{i}]"
        _fields(t, ("id", "quality", "latency_ms", "cost_microusd"), path)
        _label(t["id"], f"{path}.id")
        if t["id"] in indexed:
            raise ValueError(f"Duplicate task ID at {path}")
        if t["quality"] is not None and type(t["quality"]) is not bool:
            raise ValueError(f"{path}.quality must be a boolean or null")
        for key in ("latency_ms", "cost_microusd"):
            if t[key] is not None:
                _integer(t[key], f"{path}.{key}")
        indexed[t["id"]] = t
    return indexed


def _wilson(k, n):
    """Two-sided 95% Wilson score interval in basis points, rounded outwards."""
    # Clear the denominator of z before taking the square root. Float error
    # at an exact policy boundary can otherwise move a displayed bound by 1 bp.
    p, q = Z_NUM**2, Z_DEN**2
    center = 10_000 * n * (2 * q * k + p)
    denominator = 2 * n * (q * n + p)
    squared = 10_000**2 * p * n * (4 * q * k * (n - k) + p * n)
    radius = math.isqrt(squared - 1) + 1  # ceil(sqrt(squared))
    return ((center - radius) // denominator,
            (center + radius + denominator - 1) // denominator)


def _floor_status(k, n, floor):
    # Invert the Wilson score test at the policy threshold. Exact integer
    # comparisons avoid relying on rounded display bounds, including at 100%.
    gap = k * 10_000 - n * floor
    distance = gap * gap * Z_DEN**2
    margin = Z_NUM**2 * n * floor * (10_000 - floor)
    if gap > 0 and distance >= margin:
        return "pass"
    if gap < 0 and distance > margin:
        return "success_floor"
    return "uncertain"


def _cause(task, deadline):
    late = task["latency_ms"] > deadline
    if not task["quality"]:
        return "both" if late else "quality"
    return "latency" if late else None


def _summary(run, deadline):
    tasks = run["tasks"]
    n = len(tasks)
    costs = [t["cost_microusd"] for t in tasks if t["cost_microusd"] is not None]
    latencies = sorted(t["latency_ms"] for t in tasks if t["latency_ms"] is not None)
    quality = [t["quality"] for t in tasks if t["quality"] is not None]
    complete = n and len(quality) == len(latencies) == n
    k = sum(_cause(t, deadline) is None for t in tasks) if complete else None
    low, high = _wilson(k, n) if complete else (None, None)
    # Never label a subtotal, estimate or unsupported currency as native USD.
    native = run["cost_basis"] == "native_api_usd" and run["all_attempts"]
    total = sum(costs) if n and len(costs) == n and native else None
    return {
        **{key: run[key] for key in (*LABELS, *WINDOW, *FLAGS)},
        "task_count": n, "successes": k, "cost_count": len(costs),
        "missing_count": sum(None in t.values() for t in tasks),
        "quality_passes": sum(quality) if n and len(quality) == n else None,
        "on_time": sum(x <= deadline for x in latencies) if n and len(latencies) == n else None,
        "p95_ms": latencies[(95*n - 1) // 100] if n and len(latencies) == n else None,
        "wilson_low_bps": low, "wilson_high_bps": high,
        "total_microusd": total,
        "cost_per_success_microusd": total / k if k and total is not None else None,
    }


def _pair(left, right, deadline):
    losses, gains = [], []
    retained = failed = 0
    for task_id in sorted(left):
        before = _cause(left[task_id], deadline)
        after = _cause(right[task_id], deadline)
        if before and after:
            failed += 1
        elif after:
            losses.append({"id": task_id, "cause": after})
        elif before:
            gains.append({"id": task_id, "cause": before})
        else:
            retained += 1
    return {"regressions": losses, "recoveries": gains,
            "retained": retained, "failed_both": failed}


def _missing(indexed, other):
    """Identify what to recover without exporting complete task records."""
    missing = {"task": sorted(other.keys() - indexed.keys())}
    for key in ("quality", "latency_ms", "cost_microusd"):
        missing[key] = sorted(k for k, task in indexed.items() if task[key] is None)
    return {key: ids for key, ids in missing.items() if ids}


def _evaluate(a, b, pairs, policy, floor_status):
    """Compare exact ratios first. Round only when presenting the result."""
    base, new = a["total_microusd"], b["total_microusd"]
    x, y = a["successes"], b["successes"]
    margin = base * y - new * x
    # Strict improvement requires one more success even at exact parity.
    target = new * x // base + 1 if base else None
    economics = {
        "min_successes_to_beat": target if target and target <= b["task_count"] else None,
        "parity_microusd": base * y / x,
        "headroom_microusd": margin / x,
        "delta_bps": -10_000 * margin / (base * y) if base else None,
    }
    reasons = []
    if floor_status == "success_floor":
        reasons.append(floor_status)
    if b["p95_ms"] > policy["deadline_ms"]:
        reasons.append("latency")
    if len(pairs["regressions"]) > policy["max_regressions"]:
        reasons.append("regressions")
    if margin <= 0:
        reasons.append("equal_cost" if margin == 0 else "more_expensive")
    if reasons:
        return "unfavorable", reasons, economics
    return "favorable", ["lower_cost"], economics


def compare(data: dict) -> dict:
    _fields(data, ("schema", "policy", "baseline", "candidate"), "input")
    _integer(data["schema"], "schema", 1, 1)
    policy = data["policy"]
    _fields(policy, ("min_tasks", "min_success_bps", "deadline_ms", "max_regressions"), "policy")
    _integer(policy["min_tasks"], "policy.min_tasks", 1, MAX_TASKS)
    _integer(policy["min_success_bps"], "policy.min_success_bps", 1, 10_000)
    _integer(policy["deadline_ms"], "policy.deadline_ms", 1)
    _integer(policy["max_regressions"], "policy.max_regressions", 0, MAX_TASKS)
    deadline = policy["deadline_ms"]
    left = _validate_run(data["baseline"], "baseline")
    right = _validate_run(data["candidate"], "candidate")
    a = _summary(data["baseline"], deadline)
    b = _summary(data["candidate"], deadline)

    gaps = []
    for keys, reason in ((("workload", "cohort"), "scope_mismatch"),
                         (WINDOW, "window_mismatch"),
                         (("definition", "evaluator"), "evaluator_mismatch")):
        if any(a[key] != b[key] for key in keys):
            gaps.append(reason)
    if a["variant"] == b["variant"]:
        gaps.append("same_variant")
    if left.keys() != right.keys():
        gaps.append("task_mismatch")
    if any(run["quality_passes"] is None or run["on_time"] is None for run in (a, b)):
        gaps.append("missing_outcome")
    pairs = None if gaps else _pair(left, right, deadline)

    if any(run["cost_basis"] != "native_api_usd" or not run["all_attempts"] for run in (a, b)):
        gaps.append("cost_scope")
    if not (a["stable"] and b["stable"]):
        gaps.append("unstable")
    if min(len(left), len(right)) < policy["min_tasks"]:
        gaps.append("insufficient_tasks")
    if any(run["cost_count"] != run["task_count"] for run in (a, b)):
        gaps.append("missing_cost")
    if a["successes"] == 0 or b["successes"] == 0:
        gaps.append("no_success")

    verdict, reasons, economics = "indeterminate", gaps, None
    if not gaps:
        status = _floor_status(b["successes"], len(right), policy["min_success_bps"])
        if status == "uncertain":
            gaps.append(status)
        else:
            verdict, reasons, economics = _evaluate(a, b, pairs, policy, status)

    # Pairing uses IDs. Reordering an export must not change its evidence digest.
    normalized = dict(data)
    for name, indexed in (("baseline", left), ("candidate", right)):
        normalized[name] = dict(data[name], tasks=[indexed[k] for k in sorted(indexed)])
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema": 1, "rule_version": RULE_VERSION,
        "input_sha256": hashlib.sha256(canonical).hexdigest(),
        "policy": dict(policy), "baseline": a, "candidate": b,
        "missing": {"baseline": _missing(left, right), "candidate": _missing(right, left)},
        "verdict": verdict, "reasons": reasons, "paired": pairs, "economics": economics,
    }


def _write(report, locale, output, source):
    from comparison_report import render

    files = {
        "comparison.html": render(report, locale),
        "comparison.json": json.dumps(report, indent=2, sort_keys=True) + "\n",
    }
    output.mkdir(parents=True, exist_ok=True)
    for name in files:
        dest = output / name
        if dest.is_symlink() or (dest.exists() and (not dest.is_file() or source.samefile(dest))):
            raise ValueError(f"Unsafe destination for {name}")
    # Stage both before replacing either. Consumers should check the exit code
    # and input digest, never infer success from an existing file.
    with tempfile.TemporaryDirectory(dir=output) as stage:
        for name, content in files.items():
            (Path(stage) / name).write_bytes(content.encode("utf-8"))
        for name in files:
            (Path(stage) / name).replace(output / name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Paired JSON evidence (see references/comparison.md)")
    parser.add_argument("--out-dir", type=Path, required=True, help="Local HTML and JSON directory")
    parser.add_argument("--locale", choices=("en", "fr"), default="en", help="HTML language")
    parser.add_argument("--gate", action="store_true", help="Exit 1 unless the comparison is favorable")
    args = parser.parse_args(argv)
    try:
        with args.input.open("rb") as stream:
            report = compare(load_input(stream.read(MAX_BYTES + 1)))
        _write(report, args.locale, args.out_dir, args.input)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(report["verdict"], ",".join(report["reasons"]), report["input_sha256"])
    return int(args.gate and report["verdict"] != "favorable")


if __name__ == "__main__":
    sys.exit(main())
