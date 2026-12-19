"""Estimate API and self-hosted GPU costs under stated assumptions, offline."""
from __future__ import annotations

import argparse
from fractions import Fraction
import hashlib
from html import escape
import json
from math import ceil, floor
from pathlib import Path
import tempfile


MAX_BYTES = 64 * 1024
BPS = 10_000
USD = 1_000_000
RULE = "hosting-scenario-v1"
SHARED = {"cost_per_attempt_microusd": (0, 10**9), "retry_bps": (0, 90_000),
          "success_bps": (0, BPS)}
LIMITS = {
    "": {"hours": (1, 8784), "tasks": (1, 10**9), "deadline_ms": (1, 86_400_000),
         "min_success_bps": (1, BPS)},
    "api": {**SHARED, "fixed_microusd": (0, 10**15)},
    "gpu": {**SHARED, "count": (1, 10_000), "per_gpu_hour_microusd": (0, 10**9),
            "infrastructure_microusd": (0, 10**15), "operations_microusd": (0, 10**15),
            "fleet_attempts_per_hour": (0, 10**9), "available_bps": (0, BPS),
            "max_utilization_bps": (1, BPS)},
}
FIELDS = ("tasks", "capacity_tasks", "utilization_bps", "api_total_usd", "gpu_total_usd",
          "api_per_success_usd", "gpu_per_success_usd", "delta_bps", "parity_tasks",
          "first_cheaper_tasks", "last_cheaper_tasks", "api_attempts", "gpu_attempts",
          "api_successes", "gpu_successes", "gpu_fixed_usd")
EXPLANATIONS = {
    "missing_assumptions": "Supply the missing assumptions before comparing costs.",
    "scope_mismatch": "Match the workload, quality rubric and end-to-end deadline.",
    "cost_scope": "Account for both cost boundaries, including idle time and retries.",
    "no_success": "A zero success rate leaves the unit cost undefined.",
    "capacity_exceeded": "Demand exceeds usable fleet capacity. Re-size and repeat the estimate.",
    "success_floor": "The GPU success rate falls below the required minimum.",
    "more_expensive": "The GPU fleet costs more per successful task.",
    "equal_cost": "The two options have equal cost per successful task.",
    "lower_cost": "Within these assumptions the GPU fleet costs less per successful task.",
}


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON key")
    return result


def _reject(_):
    raise ValueError("Expected finite integers")


def load_input(raw: bytes) -> dict:
    if len(raw) > MAX_BYTES:
        raise ValueError("Input exceeds 64 KiB")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                          parse_float=_reject, parse_constant=_reject)
    except (UnicodeError, RecursionError, json.JSONDecodeError):
        raise ValueError("Invalid UTF-8 JSON") from None


def _validate(data):
    flags = ("same_workload", "costs_complete")
    missing = []
    for group, limits in LIMITS.items():
        obj = data[group] if group else data
        expected = set(limits) if group else set(limits).union(flags, ("schema", "api", "gpu"))
        if type(obj) is not dict or set(obj) != expected:
            raise ValueError(f"Unexpected or missing fields in {group or 'input'}")
        for key, (low, high) in limits.items():
            value = obj[key]
            path = f"{group}.{key}" if group else key
            if value is None:
                missing.append(path)
            elif type(value) is not int or not low <= value <= high:
                raise ValueError(f"{path} must be an integer in [{low}, {high}] or null")
    if type(data["schema"]) is not int or data["schema"] != 1:
        raise ValueError("Expected schema 1")
    if any(type(data[key]) is not bool for key in flags):
        raise ValueError("same_workload and costs_complete must be booleans")
    return missing


def _crossing(fixed_gap, savings, capacity):
    """For N tasks, GPU unit cost is lower iff N * savings > fixed_gap."""
    parity = fixed_gap / savings if savings else None
    low, high = 1, capacity
    if savings > 0:
        low = max(low, floor(parity) + 1)
    elif savings < 0:
        high = min(high, ceil(parity) - 1)
    elif fixed_gap >= 0:
        high = 0
    return {
        "parity_tasks": float(parity) if parity is not None and parity > 0 else None,
        "first_cheaper_tasks": low if low <= high else None,
        "last_cheaper_tasks": high if low <= high else None,
    }


def _project(data):
    a, g = data["api"], data["gpu"]
    tasks, hours = data["tasks"], data["hours"]
    a_rate, g_rate = Fraction(a["success_bps"], BPS), Fraction(g["success_bps"], BPS)
    a_load = 1 + Fraction(a["retry_bps"], BPS)
    g_load = 1 + Fraction(g["retry_bps"], BPS)
    a_variable = a_load * a["cost_per_attempt_microusd"]
    g_variable = g_load * g["cost_per_attempt_microusd"]
    a_fixed = a["fixed_microusd"]
    g_fixed = (hours * g["count"] * g["per_gpu_hour_microusd"]
               + g["infrastructure_microusd"] + g["operations_microusd"])
    available = hours * g["fleet_attempts_per_hour"] * Fraction(g["available_bps"], BPS)
    capacity = floor(available * Fraction(g["max_utilization_bps"], BPS) / g_load)
    fixed_gap = g_fixed / g_rate - a_fixed / a_rate
    savings = a_variable / a_rate - g_variable / g_rate
    total_api = a_fixed + tasks * a_variable
    unit_api = total_api / (tasks * a_rate)
    summary = {
        **dict.fromkeys(FIELDS), **_crossing(fixed_gap, savings, capacity),
        "tasks": tasks, "capacity_tasks": capacity,
        "utilization_bps": float(tasks * g_load * BPS / available) if available else None,
        "api_total_usd": float(total_api / USD), "gpu_fixed_usd": g_fixed / USD,
        "api_attempts": float(tasks * a_load), "gpu_attempts": float(tasks * g_load),
        "api_successes": float(tasks * a_rate), "api_per_success_usd": float(unit_api / USD),
    }
    reasons = []
    if tasks > capacity:
        # Never extrapolate savings for work that the fleet cannot process.
        reasons.append("capacity_exceeded")
    else:
        total_gpu = g_fixed + tasks * g_variable
        unit_gpu = total_gpu / (tasks * g_rate)
        summary.update(gpu_total_usd=float(total_gpu / USD), gpu_successes=float(tasks * g_rate),
                       gpu_per_success_usd=float(unit_gpu / USD),
                       delta_bps=float((unit_gpu / unit_api - 1) * BPS) if unit_api else None)
        if unit_gpu >= unit_api:
            reasons.append("equal_cost" if unit_gpu == unit_api else "more_expensive")
    if g["success_bps"] < data["min_success_bps"]:
        reasons.append("success_floor")
    return {
        "verdict": "unfavorable" if reasons else "favorable",
        "reasons": reasons or ["lower_cost"], "summary": summary,
        "equal_at_all_volumes": savings == 0 and fixed_gap == 0,
    }


def _sensitivity(data):
    tasks = data["tasks"]
    for pct in (50, 75, 125, 150):
        changed = (tasks * pct + 50) // 100
        if changed != tasks and 1 <= changed <= LIMITS[""]["tasks"][1]:
            yield f"Demand at {pct}%", dict(data, tasks=changed)
    g = data["gpu"]
    if g["retry_bps"] + 1000 <= SHARED["retry_bps"][1]:
        yield "10 extra GPU retries per 100 tasks", dict(data, gpu=dict(g, retry_bps=g["retry_bps"] + 1000))
    if g["success_bps"] > 500:
        yield "GPU success down 5 points", dict(data, gpu=dict(g, success_bps=g["success_bps"] - 500))


def evaluate(data: dict) -> dict:
    missing = _validate(data)
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    reasons = ["missing_assumptions"] if missing else []
    if not data["same_workload"]:
        reasons.append("scope_mismatch")
    if not data["costs_complete"]:
        reasons.append("cost_scope")
    if any(data[key]["success_bps"] == 0 for key in ("api", "gpu")):
        reasons.append("no_success")
    report = {
        "schema": 1, "kind": "hosting_scenario", "scenario_only": True, "rule_version": RULE,
        "input_sha256": hashlib.sha256(canonical).hexdigest(),
        "assumptions": json.loads(canonical), "missing": missing, "sensitivity": [],
        "verdict": "indeterminate", "reasons": reasons, "equal_at_all_volumes": None,
        "summary": dict(dict.fromkeys(FIELDS), tasks=data["tasks"]),
    }
    if not reasons:
        report.update(_project(data))
        report["sensitivity"] = [dict(label=label, **_project(case))
                                 for label, case in _sensitivity(data)]
    return report


def _display(value, kind="count"):
    if value is None:
        return "Unavailable"
    if kind == "percent":
        if 0 < abs(value) < .5:
            return f"{value / 100:.3g}%"
        return f"{value / 100:,.2f}%"
    if kind in ("unit", "usd"):
        digits = 8 if kind == "unit" else 2
        if 0 < value < 10**-digits:
            return "&lt;$" + f"{10**-digits:.{digits}f}"
        return "$" + f"{value:,.{digits}f}"
    if 0 < abs(value) < .00005:
        return f"{value:.3g}"
    return f"{value:,}" if isinstance(value, int) else f"{value:,.4f}".rstrip("0").rstrip(".")


def _figures(report):
    s, data = report["summary"], report["assumptions"]
    rows = []
    for label, key, kind in (("Spend", "total_usd", "usd"), ("Attempts required", "attempts", "count"),
                             ("Expected successes", "successes", "count"),
                             ("Cost per success", "per_success_usd", "unit")):
        rows.append(f"<tr><th scope='row'>{label}</th><td>{_display(s['api_' + key], kind)}</td>"
                    f"<td>{_display(s['gpu_' + key], kind)}</td></tr>")
    if report["equal_at_all_volumes"]:
        parity = "The two unit costs coincide at any feasible volume."
    elif s["parity_tasks"] is None:
        parity = "No positive volume equalizes unit costs."
    else:
        parity = f"Theoretical parity at {_display(s['parity_tasks'])} tasks, ignoring capacity."
    if s["first_cheaper_tasks"] is None:
        interval = "No feasible volume gives a lower GPU unit cost."
    else:
        interval = (f"Lower GPU unit cost from {_display(s['first_cheaper_tasks'])} to "
                    f"{_display(s['last_cheaper_tasks'])} tasks, before checking the success floor.")
    cases = []
    for case in [dict(report, label="Base case"), *report["sensitivity"]]:
        r = case["summary"]
        cases.append(f"<tr><th scope='row'>{escape(case['label'])}</th><td>{_display(r['tasks'])}</td>"
                     f"<td>{_display(r['delta_bps'], 'percent')}</td><td>{case['verdict']}"
                     f"<small>{' '.join(EXPLANATIONS[c] for c in case['reasons'])}</small></td></tr>")
    return f"""
<h2>{_display(s['tasks'])} tasks over {data['hours']:,} hours</h2>
<p>A success passes the same quality check within {data['deadline_ms']:,} ms, retries included.
The GPU minimum is {_display(data['min_success_bps'], 'percent')}.</p>
<table><thead><tr><th>Estimate</th><th>API</th><th>GPU fleet</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<h2>How much demand fits?</h2>
<p>Fixed fleet costs total {_display(s['gpu_fixed_usd'], 'usd')}, including idle time.
Required share of available throughput: {_display(s['utilization_bps'], 'percent')}.
At a {_display(data['gpu']['max_utilization_bps'], 'percent')} limit the fleet can handle
<b>{_display(s['capacity_tasks'])} tasks</b> after retries.</p>
<p>{parity} {interval}</p>
<h2>Change one assumption</h2>
<p>Change in cost per success compares GPU with API in each row. Negative values favor GPU.
A missing percentage can also mean the API costs zero.</p>
<div class="scroll"><table><thead><tr><th>Scenario</th><th>Tasks</th><th>Change</th><th>Result</th></tr></thead>
<tbody>{''.join(cases)}</tbody></table></div>"""


def render(report):
    data = report["assumptions"]
    verdict = report["verdict"]
    reasons = " ".join(EXPLANATIONS[code] for code in report["reasons"])
    if report["missing"]:
        reasons += " Missing fields include " + ", ".join(report["missing"]) + "."
    inputs = escape(json.dumps(data, sort_keys=True, indent=2))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>API and self-hosted GPU costs | Forge</title>
<style>
body{{margin:auto;max-width:950px;padding:4vw;background:#0d1117;color:#e6edf3;font:16px/1.5 system-ui;
font-variant-numeric:tabular-nums;overflow-wrap:anywhere}}
h1,h2{{line-height:1.15;letter-spacing:-.03em}} h2,details,footer{{margin-top:2rem}}
p{{max-width:76ch}} strong{{color:#ffaf60}} small,footer{{color:#b0bac5;display:block}}
.favorable{{color:#70dbb1}} .unfavorable{{color:#ff998b}} .indeterminate{{color:#ffcf77}}
table{{width:100%;border-collapse:collapse;table-layout:fixed}} th,td{{padding:.65rem .3rem;
border-bottom:1px solid #303946;text-align:right;vertical-align:top}} th:first-child{{text-align:left}}
summary{{cursor:pointer;color:#79c0ff}} pre{{white-space:pre-wrap}}
.scroll{{overflow-x:auto}} .scroll table{{min-width:540px}}
@media(max-width:600px){{table{{font-size:13px}}th,td{{padding:.5rem .15rem}}}}
</style></head>
<body><main><strong>FORGE / COST SCENARIO ONLY</strong>
<h1>API or self-hosted GPUs?</h1>
<p><b class="{verdict}">GPU scenario: {verdict}.</b> {escape(reasons)}</p>
<p>These estimates assume constant throughput, success rates and prices. Validate them with a
representative load test and reconciled costs before making a deployment decision.</p>
{_figures(report) if verdict != 'indeterminate' else ''}
<details><summary>Input assumptions</summary>
<p>Monetary inputs use millionths of a US dollar. Rates use basis points.
Retry rates count additional attempts per original task.</p>
<pre>{inputs}</pre></details></main>
<footer>Rule {RULE}<br>Input SHA-256 <code>{report['input_sha256']}</code></footer></body></html>
"""


def _write(report, directory, source):
    outputs = {"hosting.html": render(report),
               "hosting.json": json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"}
    directory.mkdir(parents=True, exist_ok=True)
    for name in outputs:
        path = directory / name
        if path.is_symlink() or (path.exists() and (not path.is_file() or source.samefile(path))):
            raise ValueError(f"Unsafe destination for {name}")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        for name, content in outputs.items():
            (Path(tmp) / name).write_bytes(content.encode("utf-8"))
        for name in outputs:
            (Path(tmp) / name).replace(directory / name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("input", type=Path, help="Scenario JSON (see references/hosting.md)")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory for JSON and HTML")
    parser.add_argument("--gate", action="store_true", help="Exit 1 unless the GPU scenario is favorable")
    args = parser.parse_args(argv)
    try:
        with args.input.open("rb") as stream:
            report = evaluate(load_input(stream.read(MAX_BYTES + 1)))
        _write(report, args.out_dir, args.input)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print("scenario_only", report["verdict"], ",".join(report["reasons"]), report["input_sha256"])
    return int(args.gate and report["verdict"] != "favorable")


if __name__ == "__main__":
    raise SystemExit(main())
