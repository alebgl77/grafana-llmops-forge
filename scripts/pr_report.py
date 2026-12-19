"""Recompute selected offline checks and emit an aggregate-only PR summary."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compare_runs
import hosting_scenario
import reconcile_costs
import telemetry_diff

REFERENCES = Path(__file__).resolve().parents[1] / "references"


def _input(path, module):
    with path.open("rb") as stream:
        return module.load_input(stream.read(module.MAX_BYTES + 1))


def _value(value):
    return "unknown" if value is None else str(value)


def _delta(bps):
    return "unknown" if bps is None else f"{bps / 100:+.4g}%"


def _results(args):
    # Recompute from the inputs in this process. A prior JSON verdict, HTML
    # export or previous successful job must never be treated as evidence.
    if args.before:
        report = telemetry_diff.compare(telemetry_diff.load_map(args.before),
                                        telemetry_diff.load_map(args.after))
        s = report["summary"]
        details = (f"Removed dashboards {s['dashboards_removed']}, panels {s['panels_removed']}, "
                   f"alerts {s['alerts_removed']}. Budget losses {s['budget_losses']}. "
                   f"OTel migrations {s['otel_migrations']}."
                   if report["compared"] else "Coverage could not be compared.")
        yield "Telemetry", report, details
    if args.comparison:
        report = compare_runs.compare(_input(args.comparison, compare_runs))
        a, b = report["baseline"], report["candidate"]
        delta = _delta((report["economics"] or {}).get("delta_bps"))
        details = (f"Successes {_value(a['successes'])}/{a['task_count']} to "
                   f"{_value(b['successes'])}/{b['task_count']}. Cost per success {delta}.")
        if report["paired"] is not None:
            details += f" Regressions {len(report['paired']['regressions'])}."
        yield "Paired tasks", report, details
    if args.reconciliation:
        report = reconcile_costs.reconcile(_input(args.reconciliation, compare_runs))
        s = report["summary"]
        details = (f"Matched {s['matched_count']}/{s['attempt_count']} attempts. "
                   f"Absolute gaps in micro-USD, gateway {_value(s['gateway_absolute_microusd'])}, "
                   f"telemetry {_value(s['telemetry_absolute_microusd'])}. "
                   f"Unallocated {_value(s['unallocated_microusd'])}.")
        yield "Cost reconciliation", report, details
    if args.hosting:
        report = hosting_scenario.evaluate(_input(args.hosting, hosting_scenario))
        s = report["summary"]
        details = (f"GPU cost per success vs API {_delta(s['delta_bps'])}. "
                   f"Capacity {_value(s['capacity_tasks'])} tasks. Excluded from the gate.")
        yield "GPU scenario", report, details


def render(args):
    rows = list(_results(args))
    checks = [r["verdict"] for name, r, _ in rows if name != "GPU scenario"]
    decision = ("block" if "unfavorable" in checks else
                "review" if not checks or any(v != "favorable" for v in checks) else "pass")
    caption = "Illustration with synthetic data" if args.demo else "Selected evidence"
    label = f"Example outcome: {decision.upper()}" if args.demo else decision.upper()
    lines = [f"## LLMOps Forge | {caption}", "", f"**{label}**", "",
             "| Check | Result | Observations | Reasons |", "| --- | --- | --- | --- |"]
    for name, report, details in rows:
        # Only internal enums and aggregate numbers. No labels, URLs, prompts,
        # IDs, input paths, metrics, exceptions or raw Markdown from the user.
        reasons = ", ".join(report["reasons"])
        lines.append(f"| {name} | {report['verdict']} | {details} | {reasons} |")
    lines += ["", "Each row covers its own inputs. No cross-run attribution or deployment is implied."]
    if args.demo:
        lines.append("The examples include intentional regressions. This is not a decision on the pull request.")
    return decision, "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("before", "after", "comparison", "reconciliation", "hosting"):
        parser.add_argument("--" + name, type=Path, help=f"Local {name} input JSON")
    parser.add_argument("--demo", action="store_true", help="Run the bundled synthetic cases")
    parser.add_argument("--github-summary", action="store_true", help="Append to GITHUB_STEP_SUMMARY")
    parser.add_argument("--gate", action="store_true", help="Require all selected operational checks to pass")
    args = parser.parse_args(argv)
    inputs = [p for p in (args.before, args.after, args.comparison, args.reconciliation, args.hosting) if p]
    if args.demo:
        if inputs or args.gate:
            parser.error("--demo cannot be used with evidence inputs or --gate")
        args.before = REFERENCES / "telemetry.before.example.json"
        args.after = REFERENCES / "telemetry.after.example.json"
        args.comparison = REFERENCES / "comparison.example.json"
        args.reconciliation = REFERENCES / "reconciliation.example.json"
        args.hosting = REFERENCES / "hosting.example.json"
        inputs = [args.before, args.after, args.comparison, args.reconciliation, args.hosting]
    elif not inputs or bool(args.before) != bool(args.after):
        parser.error("Select evidence. Telemetry requires both --before and --after.")
    try:
        decision, summary = render(args)
        if args.github_summary:
            target = Path(os.environ["GITHUB_STEP_SUMMARY"])
            if (not target.is_file() or target.is_symlink()
                    or any(target.samefile(p) for p in inputs)):
                raise ValueError("Invalid job summary")
            with target.open("a", encoding="utf-8") as handle:
                handle.write("\n" + summary)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError,
            OSError, ArithmeticError):
        parser.error("Invalid evidence or job summary. Check the inputs locally before retrying.")
    print(summary)
    if args.github_summary and not args.demo:
        print(f"::notice title=LLMOps Forge::{decision.upper()} - see the job summary for evidence.")
    return int(args.gate and decision != "pass")


if __name__ == "__main__":
    sys.exit(main())
