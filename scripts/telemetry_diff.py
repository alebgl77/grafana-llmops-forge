"""Replay two discovery maps locally and compare monitoring coverage."""
from __future__ import annotations

import argparse
from collections import Counter
import copy
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit

import discover
import forge_dashboards as forge

MAX_BYTES = 8 * 1024 * 1024
ACTIONS = {
    "scope_mismatch": "Capture both maps on the same Grafana URL, namespace and organization.",
    "incomplete_discovery": "Resolve datasource errors, then capture both maps again.",
    "coverage_mismatch": "Run discovery again. Reported counts do not match the saved inventory.",
    "ambiguous_source": "Isolate the intended datasource and metric family in each discovery.",
    "no_queries": "Capture a workload with queryable measurements on both sides.",
    "removed_resources": "Restore missing signals or review each retired query, dashboard and alert.",
    "changed_queries": "Check changed queries, units, variables and alert conditions with live data.",
    "budget_lost": "Restore complete financial coverage before relying on a global budget.",
    "financial_change": "Check the selected cost source, pricing scope and budget eligibility.",
    "measurement_loss": "Review lost metric names or changes to the observed model and provider scope.",
    "otel_migration": "Verify counter resets, cache semantics and the exporter cutover time.",
    "otel_mixed": "Separate the two export periods or producers. Do not sum overlapping usage.",
    "otel_incomplete": "Check both token directions and metric label bindings. Absence is not zero.",
    "coverage_preserved": "Confirm live query results and rendering before deployment.",
}


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject(_):
    raise ValueError("Expected finite integer values")


def load_map(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Discovery input exceeds 8 MiB")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                      parse_constant=_reject, parse_float=_reject)


def _names(values):
    if (not isinstance(values, list) or not all(isinstance(v, str) and 0 < len(v) <= 1024 for v in values)
            or len(values) != len(set(values))):
        raise ValueError("Invalid metric or label values")
    return sorted(values)


def _normalize(data):
    """Normalize sets, preserving priority-ordered labels and datasource choices."""
    cap = copy.deepcopy(data)
    if (not isinstance(cap, dict) or cap.get("schema") != "grafana-llmops-forge/capability-map"
            or cap.get("schema_version") != 2 or type(cap.get("org_id")) is not int or cap["org_id"] <= 0
            or not isinstance(cap.get("instance"), dict) or not isinstance(cap.get("signals"), dict)
            or not isinstance(cap.get("datasources"), dict) or not isinstance(cap.get("datasource_errors", []), list)):
        raise ValueError("Expected a v2 discovery map")
    ds = cap["datasources"]
    for kind in ("prometheus", "tempo", "loki"):
        if not isinstance(ds.get(kind, []), list):
            raise ValueError("Invalid datasource collection")
        _names([item["uid"] for item in ds.get(kind, [])])
    if not set(cap["signals"]).issubset({item["uid"] for item in ds.get("prometheus", [])}):
        raise ValueError("Undeclared Prometheus datasource")
    for signals in cap["signals"].values():
        for entry in signals.values():
            entry["metric_names"] = _names(entry["metric_names"])
            for field in ("models_seen", "providers_seen"):
                if field in entry:
                    entry[field] = _names(entry[field])
    return cap


def _scope(cap):
    instance = cap["instance"]
    url, ns, major = instance.get("url"), instance.get("namespace"), instance.get("major")
    if (not isinstance(url, str) or any(c.isspace() for c in url)
            or not isinstance(ns, str) or not ns.strip()
            or type(major) is not int or major < 1):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.port == 0
                or parsed.username is not None or parsed.query or parsed.fragment):
            return None
    except ValueError:
        return None
    return (cap["org_id"], url.rstrip("/"), ns)


def _digest(obj):
    serialized = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(serialized.encode("utf-8")).hexdigest()


def _otel(query):
    _, roles, _ = discover.otel_usage_profile(query.s.names)
    directions = {d: query.tokens_rate(d) for d in ("input", "output")}
    metrics = [query.tok + "_sum"] if query.tok else list(query.usage_counters.values())
    return {"format": query.token_format, "queries": directions,
            "cache_counters": sorted(roles.keys() & {"cache_read", "cache_write"}),
            "bindings_observed": bool(metrics) and all(
                m in query.s.names and bool((query.s.label_bindings or {}).get(m)) for m in metrics)}


def _inventory(before, after):
    """Keep signal changes visible even for metrics with no matching panel."""
    rows = []
    for uid in sorted(before.keys() | after.keys()):
        left, right = before.get(uid, {}), after.get(uid, {})
        for dialect in sorted(left.keys() | right.keys()):
            a, b = left.get(dialect, {}), right.get(dialect, {})
            old, new = set(a.get("metric_names", [])), set(b.get("metric_names", []))
            lost = {k: len(set(a.get(k, [])) - set(b.get(k, [])))
                    for k in ("models_seen", "providers_seen")}
            if old != new or any(lost.values()):
                rows.append({"datasource_uid": uid, "dialect": dialect, "lost_counts": lost,
                             "metrics_added": sorted(new - old), "metrics_removed": sorted(old - new)})
    return rows


def _snapshot(cap, registry):
    ctx = forge.Ctx(cap, registry)
    ctx.require_financial_source()
    resources = {}
    for name, build in forge.BLUEPRINTS.items():
        board = build(ctx)
        if board is None or not board.d["panels"]:
            continue
        if forge.validate(board):
            raise ValueError("Invalid generated dashboard")
        doc = board.d
        uid = doc["uid"]
        resources["dashboard", uid, ""] = {"blueprint": name, "variables": doc["templating"]["list"]}
        for panel in doc["panels"]:
            # Generated IDs and grid positions shift when another panel disappears.
            key = ("panel", uid, panel["title"])
            if key in resources:
                raise ValueError("Ambiguous panel identity")
            resources[key] = {
                "blueprint": name, "type": panel["type"], "source": panel.get("datasource"),
                "unit": panel["fieldConfig"]["defaults"].get("unit"), "targets": panel["targets"],
                "links": panel.get("links", []),
            }
    alerts = forge.build_alerts(ctx, forge.det_uid(forge.FOLDER_TITLE_DEFAULT, "fold"), 100.0)
    for rule in alerts:
        resources["alert", rule["uid"], ""] = {k: rule[k] for k in (
            "title", "condition", "for", "data", "noDataState", "execErrState")}
    rules, count = forge._rule_lines(ctx, "", "5m")
    if count:
        resources["rules", "llmops-forge-cost", ""] = {
            "prices": count, "rules_sha256": _digest(rules)}
    otel = {uid: _otel(dialects["otel_genai"]) for uid, dialects in ctx.by_datasource.items()
            if "otel_genai" in dialects}
    return resources, ctx.financial_manifest(), otel


def _diff(before, after):
    rows = []
    for key in sorted(before.keys() | after.keys()):
        left, right = before.get(key), after.get(key)
        change = ("added" if left is None else "removed" if right is None else
                  "unchanged" if left == right else "changed")
        row = {"kind": key[0], "uid": key[1], "title": key[2], "change": change}
        if change != "unchanged":
            row.update(before=left, after=right)
        rows.append(row)
    return rows


def _token_changes(before, after, reasons):
    rows = []
    for uid in sorted(before.keys() | after.keys()):
        left, right = before.get(uid, {}), after.get(uid, {})
        start, end = left.get("format", "none"), right.get("format", "none")
        if start == end == "none":
            continue
        migration = start != end or left.get("cache_counters") != right.get("cache_counters")
        if migration:
            reasons.add("otel_migration")
        for state in (left, right):
            if state.get("format", "none") == "none":
                continue
            if state["format"] == "mixed":
                reasons.add("otel_mixed")
            if not all(state["queries"].values()) or not state["bindings_observed"]:
                reasons.add("otel_incomplete")
        rows.append({"datasource_uid": uid, "before": left, "after": right,
                     "migration": migration})
    return rows


def compare(before, after):
    """Compare the configuration implied by two maps, never the deployed state."""
    before, after = _normalize(before), _normalize(after)
    registry = forge.pricing_sources.official_registry_base(forge.load_registry(forge.BUNDLED_REGISTRY))
    reasons, rows, migrations, financial, signals = set(), [], [], {}, []
    scope = _scope(before)
    if not scope or scope != _scope(after):
        reasons.add("scope_mismatch")
    if before.get("datasource_errors") or after.get("datasource_errors"):
        reasons.add("incomplete_discovery")
    for cap in (before, after):
        # Do not silently assign a different scope on discovery order alone.
        dialects = Counter(d for signals in cap["signals"].values() for d in signals)
        if any(v > 1 for v in dialects.values()) or any(
                len(cap["datasources"].get(k, [])) > 1 for k in ("loki", "tempo")):
            reasons.add("ambiguous_source")

    if not reasons:
        try:
            a, fa, oa = _snapshot(before, registry)
            b, fb, ob = _snapshot(after, registry)
        except ValueError:
            reasons.add("ambiguous_source")
        else:
            rows = _diff(a, b)
            migrations = _token_changes(oa, ob, reasons)
            for cap in (before, after):
                for entries in cap["signals"].values():
                    for entry in entries.values():
                        if ("discovery_coverage" in entry and entry["discovery_coverage"]
                                != discover.returned_values_coverage(entry)):
                            reasons.add("coverage_mismatch")
            signals = _inventory(before["signals"], after["signals"])
            if any(s["metrics_removed"] or any(s["lost_counts"].values()) for s in signals):
                reasons.add("measurement_loss")
            financial = {"before": fa, "after": fb}
            if fa != fb:
                reasons.add("financial_change")
            budget = ("alert", forge.det_uid("llm-daily-budget", "alr"), "")
            if budget in a and budget not in b:
                reasons.add("budget_lost")
            for resources in (a, b):
                if not any(k[0] == "alert" or
                           (v.get("targets") and v["source"]["type"] == "prometheus")
                           for k, v in resources.items()):
                    reasons.add("no_queries")
            if any(row["change"] == "changed" for row in rows):
                reasons.add("changed_queries")
            if any(row["change"] == "removed" for row in rows):
                reasons.add("removed_resources")

    counts = Counter(row["change"] for row in rows)
    removed = Counter(row["kind"] for row in rows if row["change"] == "removed")
    summary = {"resources_" + k: counts[k] for k in ("added", "removed", "changed", "unchanged")}
    summary.update({k + "s_removed": removed[k] for k in ("dashboard", "panel", "alert")})
    summary["budget_losses"] = int("budget_lost" in reasons)
    summary["otel_migrations"] = sum(row["migration"] for row in migrations)
    verdict = "indeterminate"
    if not reasons:
        verdict, reasons = "favorable", {"coverage_preserved"}
    elif "no_queries" not in reasons and reasons & {"budget_lost", "removed_resources"}:
        verdict = "unfavorable"
    return {"schema": 1, "verdict": verdict, "reasons": sorted(reasons), "summary": summary,
            "compared": bool(financial), "registry_sha256": _digest(registry),
            "actions": [ACTIONS[code] for code in sorted(reasons)],
            "resources": rows, "signals": signals, "financial": financial, "otel": migrations}


def render(report):
    def evidence(title, values):
        body = escape(json.dumps(values, indent=2, sort_keys=True, ensure_ascii=False))
        return f"<details><summary>{escape(title)}</summary><pre>{body}</pre></details>"

    counts = report["summary"]
    if report["compared"]:
        removed = [f"{counts[key + 's_removed']} {key}" + ("s" if counts[key + "s_removed"] != 1 else "")
                   for key in ("dashboard", "panel", "alert")]
        heading = ", ".join(removed) + " removed from the proposed configuration."
    else:
        heading = "Comparison withheld. Counts are unavailable."
    parts = ["""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Telemetry coverage review</title>
<style>
body{max-width:62rem;margin:auto;padding:4vw;color:#173554;font:1rem/1.5 system-ui;overflow-wrap:anywhere}
h1,h2{line-height:1.2}h2{margin-top:2rem}li{margin:.5rem 0}summary{cursor:pointer;padding:.7rem 0}
table{width:100%;border-collapse:collapse;table-layout:fixed}td,th{text-align:left;padding:.6rem}
thead{background:#173554;color:white}tbody tr:nth-child(even){background:#f0f5f8}
details{border-bottom:1px solid #bacbd8}pre{white-space:pre-wrap;background:#f0f5f8;padding:1rem}
</style></head><body><p>Grafana LLMOps Forge / Telemetry coverage review</p>""",
             f"<h1>{escape(report['verdict'].capitalize())}</h1><p>{heading}</p>",
             "<p>Two offline generations with the bundled registry and default settings. "
             "Live availability, query results and deployed state were not checked.</p>"]
    if report["compared"]:
        finance = [report["financial"][side] for side in ("before", "after")]
        fields = [
            ("Cost source", [side["mode"] or "Unavailable" for side in finance]),
            ("Budget eligible", ["Yes" if (s["coverage"] or {}).get("budget_eligible") else "No"
                                 for s in finance]),
        ]
        for item in report["otel"]:
            fields.append(("Token format / " + item["datasource_uid"],
                           [item[side].get("format", "none") for side in ("before", "after")]))
        parts.append("<table><thead><tr><th>Signal</th><th>Before</th><th>After</th></tr></thead><tbody>")
        for name, (old, new) in fields:
            parts.append(f"<tr><th>{escape(name)}</th><td>{escape(old)}</td><td>{escape(new)}</td></tr>")
        parts.append("</tbody></table>")
    parts.append("<h2>Next steps</h2><ul>")
    parts.extend(f"<li>{escape(action)}</li>" for action in report["actions"])
    parts.append("</ul>")
    if report["otel"]:
        parts.append("<h2>OpenTelemetry token usage</h2><p>For GitHub Agentic Workflows v1.4.15, "
                     "input already includes cache reads and writes. Verify this with your producer "
                     "before comparing. Never add cache components to an inclusive count.</p>")
        for m in report["otel"]:
            parts.append(evidence(f"{m['datasource_uid']} / {m['before'].get('format', 'none')} to "
                                  f"{m['after'].get('format', 'none')}", m))
    if report["compared"]:
        if report["signals"]:
            parts.append(evidence("Changed signals by datasource", report["signals"]))
        parts.append(evidence("Cost source and budget coverage", report["financial"]))
        for change in ("removed", "changed", "added", "unchanged"):
            parts.append(f"<h2>{change.capitalize()} ({counts['resources_' + change]})</h2>")
            for row in report["resources"]:
                if row["change"] == change:
                    resource = row.get("after") or row.get("before") or {}
                    name = resource.get("blueprint") or resource.get("title") or row["uid"]
                    title = " / ".join(filter(None, (row["kind"], name, row["title"])))
                    parts.append(evidence(title, row))
    parts.append("</body></html>")
    return "".join(parts)


def _write(report, directory, inputs):
    files = {"telemetry_diff.json": json.dumps(report, indent=2, sort_keys=True) + "\n",
             "telemetry_diff.html": render(report)}
    directory.mkdir(parents=True, exist_ok=True)
    for name in files:
        dest = directory / name
        if dest.is_symlink() or (dest.exists() and (
                not dest.is_file() or any(dest.samefile(src) for src in inputs))):
            raise ValueError("Unsafe output path")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        for name, data in files.items():
            (Path(tmp) / name).write_bytes(data.encode("utf-8"))
        for name in files:
            (Path(tmp) / name).replace(directory / name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--gate", action="store_true", help="Exit 1 unless coverage is preserved")
    args = parser.parse_args(argv)
    try:
        report = compare(load_map(args.before), load_map(args.after))
        _write(report, args.out_dir, [args.before, args.after])
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError, OSError):
        parser.error("Check the two v2 capability maps and local output paths")
    print(report["verdict"], ",".join(report["reasons"]))
    return int(args.gate and report["verdict"] != "favorable")


if __name__ == "__main__":
    sys.exit(main())
