"""Reconcile local provider, gateway and telemetry exports by inference attempt."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile

from compare_runs import MAX_BYTES, MAX_TASKS, MAX_VALUE, _fields, _integer, _label, load_input

SOURCES = ("provider", "gateway", "telemetry")
RULE_VERSION = "cost-reconciliation-v1"
CHECKS = {
    "scope_mismatch": "Export the same account, workload and charge categories from all three systems.",
    "window_mismatch": "Use the same start-inclusive, end-exclusive UTC interval.",
    "unsupported_currency": "Provide USD amounts from all sources. No exchange rate is assumed.",
    "incomplete_export": "Include every attempt, including failed calls and retries.",
    "unsettled": "Wait for each source to finalize the full window, then export again.",
    "empty": "Collect a window with at least one inference attempt.",
    "attempt_mismatch": "Match every attempt ID across all three exports.",
    "missing_cost": "Recover unknown charges. Use zero only for an explicitly free call.",
    "missing_total": "Supply an independent provider usage total for the same scope.",
    "estimate": "Replace estimates with reported charges before approving reconciliation.",
    "provider_overallocated": "Check for repeated charges under different IDs or omitted credits.",
    "unallocated": "Trace the provider balance that could not be assigned to attempts.",
    "gateway_variance": "Inspect gateway pricing, retries and cache treatment by attempt.",
    "telemetry_variance": "Check telemetry ownership and repeated observations by attempt.",
    "within_tolerance": "All three reported exports agree within the declared tolerances.",
}


def _stamp(value, path):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise ValueError(f"{path} must be a UTC timestamp")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError(f"Invalid date at {path}") from None


def _index(source, name):
    provider = name == "provider"
    keys = ("scope", "currency", "window_start", "window_end", "settled_through",
            "basis", "all_attempts", "attempts")
    _fields(source, keys + (("total_microusd",) if provider else ()), name)
    _label(source["scope"], f"{name}.scope")
    _label(source["currency"], f"{name}.currency")
    if source["basis"] not in ("reported", "estimated"):
        raise ValueError(f"Invalid {name}.basis")
    if type(source["all_attempts"]) is not bool:
        raise ValueError(f"{name}.all_attempts must be a boolean")
    for key in ("window_start", "window_end", "settled_through"):
        if key == "settled_through" and source[key] is None:
            continue
        _stamp(source[key], f"{name}.{key}")
    if source["window_end"] <= source["window_start"]:
        raise ValueError(f"Invalid {name} window")
    if provider and source["total_microusd"] is not None:
        _integer(source["total_microusd"], "provider.total_microusd")
    rows = source["attempts"]
    if not isinstance(rows, list) or len(rows) > MAX_TASKS:
        raise ValueError(f"{name}.attempts must be an array of at most {MAX_TASKS} rows")
    indexed = {}
    fields = ("id", "cost_microusd", "failed", "retry") if provider else ("id", "cost_microusd")
    for i, row in enumerate(rows):
        path = f"{name}.attempts[{i}]"
        _fields(row, fields, path)
        _label(row["id"], f"{path}.id")
        if row["id"] in indexed:
            raise ValueError(f"Duplicate attempt ID at {path}")
        if provider and any(type(row[f]) is not bool for f in ("failed", "retry")):
            raise ValueError(f"{path} requires boolean failed and retry flags")
        cost = row["cost_microusd"]
        if cost is not None:
            _integer(cost, f"{path}.cost_microusd")
        indexed[row["id"]] = cost
    if sum(c for c in indexed.values() if c is not None) > MAX_VALUE:
        raise ValueError(f"{name} aggregate exceeds the integer limit")
    return indexed


def reconcile(data):
    """Compare each ledger separately to provider usage, never add the ledgers."""
    _fields(data, ("schema", "policy", *SOURCES), "input")
    _integer(data["schema"], "schema", 1, 1)
    policy = data["policy"]
    _fields(policy, ("max_absolute_microusd", "max_unallocated_microusd"), "policy")
    for key, value in policy.items():
        _integer(value, f"policy.{key}")
    costs = {s: _index(data[s], s) for s in SOURCES}
    ids = sorted(set().union(*costs.values()))
    matched = sum(all(ledger.get(i) is not None for ledger in costs.values()) for i in ids)
    provider = data["provider"]
    metadata = {}
    for name in SOURCES:
        src = data[name]
        metadata[name] = {
            "basis": src["basis"], "all_attempts": src["all_attempts"],
            "settled": (src["settled_through"] or "") >= src["window_end"],
            "rows": len(costs[name]), "absent": len(ids) - len(costs[name]),
            "unknown": sum(v is None for v in costs[name].values()),
        }
    gaps = []
    if any(data[s]["scope"] != provider["scope"] for s in SOURCES):
        gaps.append("scope_mismatch")
    if any(data[s][k] != provider[k] for s in SOURCES for k in ("window_start", "window_end")):
        gaps.append("window_mismatch")
    if any(data[s]["currency"] != "USD" for s in SOURCES):
        gaps.append("unsupported_currency")
    if not all(m["all_attempts"] for m in metadata.values()):
        gaps.append("incomplete_export")
    if not all(m["settled"] for m in metadata.values()):
        gaps.append("unsettled")
    if not ids:
        gaps.append("empty")
    if any(m["absent"] for m in metadata.values()):
        gaps.append("attempt_mismatch")
    if any(m["unknown"] for m in metadata.values()):
        gaps.append("missing_cost")
    if provider["total_microusd"] is None:
        gaps.append("missing_total")

    summary = {
        "attempt_count": len(ids), "matched_count": matched,
        "failed_count": sum(row["failed"] for row in provider["attempts"]),
        "retry_count": sum(row["retry"] for row in provider["attempts"]),
        "provider_total_microusd": None, "provider_allocated_microusd": None,
        "unallocated_microusd": None, **policy,
    }
    for name in ("gateway", "telemetry"):
        for field in ("total_microusd", "signed_microusd", "absolute_microusd", "different_count"):
            summary[f"{name}_{field}"] = None

    failures = []
    differences = []
    if not gaps and provider["basis"] == "reported":
        total = provider["total_microusd"]
        allocated = sum(costs["provider"].values())
        residual = total - allocated
        summary.update(provider_total_microusd=total, provider_allocated_microusd=allocated,
                       unallocated_microusd=residual)
        if residual < 0:
            failures.append("provider_overallocated")
        elif residual > policy["max_unallocated_microusd"]:
            failures.append("unallocated")
        for name in ("gateway", "telemetry"):
            deltas = [costs[name][i] - costs["provider"][i] for i in ids]
            absolute = sum(abs(d) for d in deltas)
            if absolute > MAX_VALUE:
                raise ValueError(f"{name} absolute variance exceeds the integer limit")
            summary[f"{name}_total_microusd"] = sum(costs[name].values())
            summary[f"{name}_signed_microusd"] = sum(deltas)
            summary[f"{name}_absolute_microusd"] = absolute
            summary[f"{name}_different_count"] = sum(d != 0 for d in deltas)
            if absolute > policy["max_absolute_microusd"]:
                failures.append(f"{name}_variance")
        # Return ordinals only. Operators resolve them against the sorted private input.
        for rank, i in enumerate(ids, 1):
            g = costs["gateway"][i] - costs["provider"][i]
            t = costs["telemetry"][i] - costs["provider"][i]
            if g or t:
                differences.append({"rank": rank, "gateway_microusd": g, "telemetry_microusd": t})
    if any(m["basis"] == "estimated" for m in metadata.values()):
        gaps.append("estimate")
    normalized = dict(data)
    for name in SOURCES:
        rows = sorted(data[name]["attempts"], key=lambda row: row["id"])
        normalized[name] = dict(data[name], attempts=rows)
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema": 1, "rule_version": RULE_VERSION,
        "input_sha256": hashlib.sha256(canonical).hexdigest(),
        "verdict": "indeterminate" if gaps else "unfavorable" if failures else "favorable",
        "reasons": gaps + failures or ["within_tolerance"], "summary": summary,
        "sources": metadata, "differences": differences,
    }


def _render(report):
    # All interpolated values are computed numbers, booleans or controlled enums.
    s = report["summary"]

    def amount(value):
        return "Unknown" if value is None else f"{value:,}"

    rows = []
    for name, info in report["sources"].items():
        total = s["provider_allocated_microusd"] if name == "provider" else s[name + "_total_microusd"]
        signed = "Baseline" if name == "provider" else amount(s[name + "_signed_microusd"])
        absolute = "Baseline" if name == "provider" else amount(s[name + "_absolute_microusd"])
        rows.append(f"<tr><th>{name.title()} ({info['basis']})</th><td>{info['absent']}</td>"
                    f"<td>{info['unknown']}</td><td>{amount(total)}</td>"
                    f"<td>{signed}</td><td>{absolute}</td></tr>")
    checks = "".join(f"<li>{CHECKS[reason]}</li>" for reason in report["reasons"])
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>Inference cost reconciliation</title>
<style>
body{{font:16px/1.5 system-ui,sans-serif;color:#142e45;max-width:980px;margin:4vh auto;padding:0 4vw}}
h1{{font-size:clamp(1.7rem,5vw,2.4rem);line-height:1.15}}h2{{font-size:1.2rem}}
div{{overflow:auto}}table{{font-variant-numeric:tabular-nums;width:100%;border-collapse:collapse}}
td,th{{text-align:right;padding:.7rem;border-bottom:1px solid #c8dbe5}}th:first-child{{text-align:left}}
thead{{background:#ecf4fa}}code{{overflow-wrap:anywhere}}small{{color:#405a6b}}
</style><main><h1>Cost reconciliation · {report['verdict']}</h1>
<p>{s['matched_count']} of {s['attempt_count']} attempt IDs have costs in all three exports.
Provider rows include {s['failed_count']} failures and {s['retry_count']} retries.</p>
<ul>{checks}</ul>
<h2>Attempt charges in millionths of a US dollar</h2>
<div><table><thead><tr><th>Source</th><th>Absent IDs</th><th>Missing costs</th>
<th>Sum</th><th>Net gap</th><th>Absolute gap</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<p>Each gap subtracts the provider charge for the same attempt. The absolute gap adds magnitudes
before errors can cancel. Each source may deviate by up to {amount(s['max_absolute_microusd'])} in total.</p>
<h2>Provider balance</h2>
<p>Control total <b>{amount(s['provider_total_microusd'])}</b> · Unallocated
<b>{amount(s['unallocated_microusd'])}</b> · Allowed range 0 to {amount(s['max_unallocated_microusd'])}.</p>
<p>See the JSON for individual differences in sorted attempt order.
The three exports describe the same usage. Never add them together.</p>
<small>Coverage and provenance are declared. This check does not verify a provider invoice.<br>
Input SHA-256 <code>{report['input_sha256']}</code></small></main></html>"""


def _write(report, directory, source):
    files = {"reconciliation.json": json.dumps(report, sort_keys=True, indent=2) + "\n",
             "reconciliation.html": _render(report)}
    directory.mkdir(parents=True, exist_ok=True)
    for name in files:
        target = directory / name
        if target.is_symlink() or (target.exists() and (not target.is_file() or source.samefile(target))):
            raise ValueError(f"Unsafe destination for {name}")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        for name, body in files.items():
            (Path(tmp) / name).write_bytes(body.encode("utf-8"))
        for name in files:
            (Path(tmp) / name).replace(directory / name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("input", type=Path, help="Local exports (see references/reconciliation.md)")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--gate", action="store_true", help="Exit 1 unless reconciliation is favorable")
    args = parser.parse_args(argv)
    try:
        with args.input.open("rb") as source:
            report = reconcile(load_input(source.read(MAX_BYTES + 1)))
        _write(report, args.out_dir, args.input)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(report["verdict"], ",".join(report["reasons"]), report["input_sha256"])
    return int(args.gate and report["verdict"] != "favorable")


if __name__ == "__main__":
    sys.exit(main())
