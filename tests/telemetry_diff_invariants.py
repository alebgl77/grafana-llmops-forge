"""Regression cases for offline dashboard replay and OTel migrations."""
import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import telemetry_diff as td

BEFORE, AFTER = [ROOT / "references" / ("telemetry." + name + ".example.json")
                 for name in ("before", "after")]


def entry(cap):
    return cap["signals"]["prom-demo"]["otel_genai"]


class TelemetryDiffTests(unittest.TestCase):
    def setUp(self):
        self.before, self.after = td.load_map(BEFORE), td.load_map(AFTER)

    def test_examples_replay_real_queries_and_budget(self):
        diff = td.compare(self.before, self.after)
        self.assertEqual(diff["verdict"], "unfavorable")
        self.assertEqual(diff["summary"]["budget_losses"], 1)
        self.assertGreater(diff["summary"]["panels_removed"], 0)
        self.assertEqual(diff["summary"]["otel_migrations"], 1)
        self.assertTrue(all(type(v) is int and v >= 0 for v in diff["summary"].values()))
        self.assertEqual(diff["financial"]["before"]["mode"], "inline")
        self.assertEqual(diff["financial"]["after"]["status"], "unavailable")
        self.assertIn("budget_lost", diff["reasons"])
        self.assertIn("otel_migration", diff["reasons"])
        migration, = diff["otel"]
        self.assertEqual(migration["before"]["format"], "legacy")
        self.assertEqual(migration["after"]["format"], "counters")
        self.assertEqual(migration["after"]["cache_counters"], ["cache_read"])
        self.assertNotIn("cache_read", migration["after"]["queries"]["input"])
        loss = next(row for row in diff["resources"] if row["kind"] == "alert" and
                    "daily-budget" in row["uid"])
        self.assertIn("token_usage", loss["before"]["data"][0]["model"]["expr"])
        self.assertIsNone(loss["after"])

    def test_order_and_capture_times_do_not_change_evidence(self):
        other = copy.deepcopy(self.before)
        other["generated_at"] = "2026-10-09T08:30:00Z"
        entry(other)["metric_names"].reverse()
        initial = copy.deepcopy(other)
        report = td.compare(self.before, other)
        self.assertEqual(report, td.compare(self.before, self.before))
        self.assertEqual(report["verdict"], "favorable")
        self.assertEqual(report["summary"]["resources_changed"], 0)
        self.assertEqual(other, initial)

    def test_query_changes_with_same_dashboard_and_source_need_review(self):
        other = copy.deepcopy(self.after)
        signal = entry(other)
        signal["metric_names"] = ["team_" + m for m in signal["metric_names"]]
        signal["label_bindings"] = {"team_" + k: v for k, v in signal["label_bindings"].items()}
        report = td.compare(self.after, other)
        self.assertEqual(report["verdict"], "indeterminate")
        self.assertIn("changed_queries", report["reasons"])
        rows = [r for r in report["resources"] if r["kind"] == "panel" and r["change"] == "changed"]
        self.assertTrue(rows)
        self.assertNotEqual(rows[0]["before"]["targets"], rows[0]["after"]["targets"])
        self.assertIn("unit", rows[0]["before"])
        self.assertIn("source", rows[0]["after"])

    def test_mixed_and_missing_counter_are_not_cleared(self):
        mixed = copy.deepcopy(self.after)
        e = entry(mixed)
        e["metric_names"] += sorted(set(entry(self.before)["metric_names"]) - set(e["metric_names"]))
        e["label_bindings"].update(entry(self.before)["label_bindings"])
        self.assertIn("otel_mixed", td.compare(mixed, mixed)["reasons"])
        item = entry(self.after)
        item["metric_names"] = [m for m in item["metric_names"] if "output_tokens" not in m]
        report = td.compare(self.after, self.after)
        self.assertEqual(report["verdict"], "indeterminate")
        self.assertIn("otel_incomplete", report["reasons"])
        self.assertIsNone(report["otel"][0]["after"]["queries"]["output"])

    def test_missing_or_changed_scope_and_discovery_errors_withhold_counts(self):
        for changed in ({"org_id": 2}, {"instance": {}}, {"datasource_errors": [{"message": "PRIVATE"}]}):
            report = td.compare(self.before, dict(self.after, **changed))
            self.assertFalse(report["compared"])
            self.assertEqual(report["verdict"], "indeterminate")
            self.assertFalse(report["resources"])
            self.assertNotIn("PRIVATE", json.dumps(report))
            self.assertIn("unavailable", td.render(report))

    def test_ambiguous_source_and_empty_maps_never_pass(self):
        item = entry(self.after)
        duplicate = "gen_ai.client.inference.usage.output_tokens"
        item["metric_names"].append(duplicate)
        report = td.compare(self.before, self.after)
        self.assertIn("ambiguous_source", report["reasons"])
        self.assertFalse(report["compared"])
        empty = dict(self.before, signals={})
        self.assertIn("no_queries", td.compare(empty, empty)["reasons"])
        self.assertEqual(td.compare(self.before, empty)["verdict"], "indeterminate")

    def test_incomplete_instance_or_inventory_metadata_never_passes(self):
        for field, value in (("namespace", []), ("namespace", ""), ("url", "/"), ("major", -1),
                             ("url", "https://user:pass@grafana.invalid")):
            cap = copy.deepcopy(self.after)
            cap["instance"][field] = value
            self.assertIn("scope_mismatch", td.compare(cap, cap)["reasons"])
        cap = copy.deepcopy(self.after)
        entry(cap)["discovery_coverage"]["counts"]["metric_names"] = 200
        self.assertIn("coverage_mismatch", td.compare(cap, cap)["reasons"])
        cap = copy.deepcopy(self.after)
        for name in entry(cap)["label_bindings"]:
            if "tokens" in name:
                entry(cap)["label_bindings"][name] = {}
        self.assertIn("otel_incomplete", td.compare(cap, cap)["reasons"])

    def test_more_metrics_without_losing_an_existing_query(self):
        extra = copy.deepcopy(self.before)
        extra["signals"]["prom-demo"]["gpu_dcgm"] = {"metric_names": ["DCGM_FI_DEV_GPU_UTIL"]}
        report = td.compare(self.before, extra)
        self.assertGreater(report["summary"]["resources_added"], 0)
        self.assertEqual(report["summary"]["resources_removed"], 0)
        self.assertEqual(report["verdict"], "favorable")

    def test_signal_losses_outside_generated_panels_remain_visible(self):
        item = entry(self.before)
        item["metric_names"].append("gen_ai_unrecognized_metric")
        item["discovery_coverage"]["counts"]["metric_names"] += 1
        report = td.compare(self.before, td.load_map(BEFORE))
        self.assertEqual(report["verdict"], "indeterminate")
        self.assertIn("measurement_loss", report["reasons"])
        self.assertEqual(report["signals"][0]["metrics_removed"], ["gen_ai_unrecognized_metric"])

    def test_html_escapes_telemetry_and_has_no_network_or_write_dependency(self):
        entry(self.before)["metric_names"].append("</pre><script>alert(1)</script>")
        with patch.object(socket, "create_connection", side_effect=AssertionError), \
                patch.object(td.forge, "GrafanaClient", side_effect=AssertionError), \
                patch.object(td.forge, "emit_recording_rules", side_effect=AssertionError):
            html = td.render(td.compare(self.before, self.after))
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn(self.before["instance"]["url"], html)

    def test_reject_duplicate_keys_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "map.json"
            for bad in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":1.5}'):
                src.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    td.load_map(src)
        with self.assertRaises(ValueError):
            td.compare(self.before, dict(self.after, schema_version=3))
        with self.assertRaises(ValueError):
            td.compare(self.before, dict(self.after, org_id=True))

    def test_cli_writes_both_gates_and_preserves_input(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            target = Path(tmp)
            args = [str(BEFORE), str(AFTER), "--out-dir", tmp]
            self.assertEqual(td.main(args), 0)
            output = target / "telemetry_diff.json"
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report, td.compare(self.before, self.after))
            self.assertEqual((target / "telemetry_diff.html").read_bytes(),
                             td.render(report).encode("utf-8"))
            self.assertEqual(td.main(args + ["--gate"]), 1)
            self.assertEqual(td.main([str(AFTER), str(AFTER), "--out-dir", tmp, "--gate"]), 0)
            output.write_bytes(BEFORE.read_bytes())
            with self.assertRaises(SystemExit) as exc:
                td.main([str(output), str(AFTER), "--out-dir", tmp])
            self.assertEqual(exc.exception.code, 2)
            self.assertEqual(output.read_bytes(), BEFORE.read_bytes())

    def test_packaged_entrypoint_does_not_depend_on_cwd_or_local_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "model_registry.local.json").write_text("invalid", encoding="utf-8")
            cmd = [sys.executable, str(ROOT / "scripts" / "telemetry_diff.py"),
                   str(BEFORE), str(AFTER), "--out-dir", "result", "--gate"]
            run = subprocess.run(cmd, cwd=tmp, capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn(b"unfavorable", run.stdout)
            self.assertNotIn(b"prom-demo", run.stdout)


if __name__ == "__main__":
    unittest.main()
