"""Reproduce the local three-ledger reconciliation and its failure modes."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import reconcile_costs as costs


def example():
    return costs.load_input((ROOT / "references/reconciliation.example.json").read_bytes())


class ReconciliationTests(unittest.TestCase):
    def test_example_includes_failed_and_retry_charges_once(self):
        data = example()
        original = copy.deepcopy(data)
        report = costs.reconcile(data)
        self.assertEqual(original, data)
        self.assertEqual(report["verdict"], "favorable")
        self.assertEqual(report["reasons"], ["within_tolerance"])
        s = report["summary"]
        self.assertEqual((s["matched_count"], s["failed_count"], s["retry_count"]), (3, 1, 1))
        self.assertEqual(s["provider_allocated_microusd"], 8000)
        self.assertEqual(s["provider_total_microusd"], 8005)
        self.assertEqual(s["unallocated_microusd"], 5)
        self.assertEqual(s["gateway_signed_microusd"], 0)
        self.assertEqual(s["gateway_absolute_microusd"], 40)
        self.assertEqual(s["telemetry_signed_microusd"], -30)
        self.assertEqual(s["telemetry_absolute_microusd"], 30)
        self.assertEqual(report["differences"], [
            {"rank": 1, "gateway_microusd": 20, "telemetry_microusd": 0},
            {"rank": 3, "gateway_microusd": -20, "telemetry_microusd": -30}])

    def test_exact_boundaries_and_prevent_cancelling_errors(self):
        data = example()
        data["policy"] = {"max_absolute_microusd": 40, "max_unallocated_microusd": 5}
        self.assertEqual(costs.reconcile(data)["verdict"], "favorable")
        data["policy"]["max_absolute_microusd"] = 39
        report = costs.reconcile(data)
        self.assertEqual(report["verdict"], "unfavorable")
        self.assertEqual(report["reasons"], ["gateway_variance"])
        data["policy"]["max_absolute_microusd"] = 29
        self.assertIn("telemetry_variance", costs.reconcile(data)["reasons"])

    def test_residual_has_an_independent_threshold(self):
        for control, reason in ((8011, "unallocated"), (7999, "provider_overallocated")):
            data = example()
            data["provider"]["total_microusd"] = control
            report = costs.reconcile(data)
            self.assertEqual(report["verdict"], "unfavorable")
            self.assertEqual(report["reasons"], [reason])
            self.assertEqual(report["summary"]["unallocated_microusd"], control - 8000)

    def test_absolute_gap_must_fit_even_if_both_ledgers_fit(self):
        data = example()
        data["provider"]["total_microusd"] = costs.MAX_VALUE
        for source in costs.SOURCES:
            selected = 1 if source == "gateway" else 0
            for i, row in enumerate(data[source]["attempts"]):
                row["cost_microusd"] = costs.MAX_VALUE if i == selected else 0
        with self.assertRaisesRegex(ValueError, "gateway absolute variance"):
            costs.reconcile(data)

    def test_reordering_does_not_change_results_or_input_digest(self):
        data = example()
        before = costs.reconcile(data)
        for name in costs.SOURCES:
            data[name]["attempts"].reverse()
            self.assertEqual(costs.reconcile(data), before)
        data["gateway"]["attempts"][0]["cost_microusd"] += 1
        self.assertNotEqual(costs.reconcile(data)["input_sha256"], before["input_sha256"])

    def test_missing_and_free_are_distinct(self):
        data = example()
        for name in costs.SOURCES:
            for attempt in data[name]["attempts"]:
                attempt["cost_microusd"] = 0
        data["provider"]["total_microusd"] = 0
        self.assertEqual(costs.reconcile(data)["verdict"], "favorable")
        data["telemetry"]["attempts"][1]["cost_microusd"] = None
        report = costs.reconcile(data)
        self.assertEqual(report["verdict"], "indeterminate")
        self.assertEqual(report["reasons"], ["missing_cost"])
        self.assertEqual(report["summary"]["matched_count"], 2)
        self.assertIsNone(report["summary"]["telemetry_absolute_microusd"])
        self.assertEqual(report["sources"]["telemetry"]["unknown"], 1)

    def test_empty_or_mismatched_ledgers_cannot_pass(self):
        for source in costs.SOURCES:
            data = example()
            data[source]["attempts"].pop()
            report = costs.reconcile(data)
            self.assertEqual(report["verdict"], "indeterminate")
            self.assertEqual(report["reasons"], ["attempt_mismatch"])
            self.assertEqual(report["sources"][source]["absent"], 1)
            self.assertEqual(report["summary"]["attempt_count"], 3)
            self.assertIsNone(report["summary"]["unallocated_microusd"])
        for source in costs.SOURCES:
            data[source]["attempts"].clear()
        self.assertEqual(costs.reconcile(data)["reasons"], ["empty"])

    def test_scope_and_lag_block_even_when_values_match(self):
        for name, field, value, reason in (
                ("provider", "scope", "other", "scope_mismatch"),
                ("gateway", "currency", "EUR", "unsupported_currency"),
                ("telemetry", "window_start", "2026-12-01T00:00:01Z", "window_mismatch"),
                ("gateway", "all_attempts", False, "incomplete_export"),
                ("provider", "settled_through", "2026-12-01T23:59:59Z", "unsettled"),
                ("telemetry", "settled_through", None, "unsettled"),
                ("provider", "total_microusd", None, "missing_total")):
            with self.subTest(field=field):
                data = example()
                data[name][field] = value
                report = costs.reconcile(data)
                self.assertEqual(report["verdict"], "indeterminate")
                self.assertIn(reason, report["reasons"])
                self.assertIsNone(report["summary"]["provider_total_microusd"])
                self.assertEqual(report["differences"], [])

    def test_estimates_are_diagnostic_only(self):
        for source in costs.SOURCES:
            data = example()
            data[source]["basis"] = "estimated"
            report = costs.reconcile(data)
            self.assertEqual(report["verdict"], "indeterminate")
            self.assertIn("estimate", report["reasons"])
            self.assertEqual(report["sources"][source]["basis"], "estimated")
            self.assertEqual(report["summary"]["gateway_absolute_microusd"],
                             None if source == "provider" else 40)

    def test_duplicates_and_extra_fields_are_rejected(self):
        for name in costs.SOURCES:
            for update in ({"id": "b1"}, {"id": "<script>"}, {"prompt": "private"},
                           {"cost_microusd": -1}, {"cost_microusd": True},
                           {"cost_microusd": 1.5}, {"cost_microusd": costs.MAX_VALUE}):
                data = example()
                data[name]["attempts"][0].update(update)
                with self.assertRaises(ValueError):
                    costs.reconcile(data)
        for raw in (b'{"x":0,"x":1}', b'{"value":NaN}', b'{"cost":0.0}', b'\xff'):
            with self.assertRaises(ValueError):
                costs.load_input(raw)

    def test_invalid_metadata_is_not_coerced(self):
        for update in ({"window_end": "2026-12-01T00:00:00Z"},
                       {"window_start": "2026-02-31T00:00:00Z"},
                       {"settled_through": "2026-12-02"},
                       {"basis": "unknown"}, {"all_attempts": 1}):
            data = example()
            data["gateway"].update(update)
            with self.assertRaises(ValueError):
                costs.reconcile(data)
        for key in ("failed", "retry"):
            data = example()
            data["provider"]["attempts"][0][key] = 0
            with self.assertRaises(ValueError):
                costs.reconcile(data)
        data = example()
        data["policy"]["max_absolute_microusd"] = True
        with self.assertRaises(ValueError):
            costs.reconcile(data)

    def test_cli_writes_both_outputs_and_gates_without_leaking_ids(self):
        data = example()
        for name in costs.SOURCES:
            data[name]["attempts"][0]["id"] = "opaque-private-id"
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.json"
            cmd = [sys.executable, str(ROOT / "scripts/reconcile_costs.py"), str(src), "--out-dir", tmp]
            for limit, mode, code, verdict in (
                    (50, ["--gate"], 0, "favorable"), (5, [], 0, "unfavorable"),
                    (5, ["--gate"], 1, "unfavorable"), (None, ["--gate"], 1, "indeterminate")):
                if limit is None:
                    data["gateway"]["attempts"][0]["cost_microusd"] = None
                else:
                    data["policy"]["max_absolute_microusd"] = limit
                src.write_text(json.dumps(data), encoding="utf-8")
                result = subprocess.run(cmd + mode, cwd=tmp, capture_output=True)
                self.assertEqual(result.returncode, code, result.stderr)
                output = (Path(tmp) / "reconciliation.json").read_bytes()
                html = (Path(tmp) / "reconciliation.html").read_bytes()
                self.assertEqual(json.loads(output)["verdict"], verdict)
                self.assertIn(verdict.encode(), html)
                self.assertIn(b"default-src 'none'", html)
                for secret in (b"opaque-private-id", b"synthetic-support-v1"):
                    self.assertNotIn(secret, result.stdout + result.stderr + output + html)
            src.write_bytes(b'{"schema":1,"schema":1}')
            self.assertEqual(subprocess.run(cmd, cwd=tmp, capture_output=True).returncode, 2)

    def test_output_must_not_overwrite_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "reconciliation.html"
            src.write_bytes(b"input")
            with self.assertRaises(ValueError):
                costs._write(costs.reconcile(example()), Path(tmp), src)
            self.assertEqual(src.read_bytes(), b"input")
            self.assertFalse((Path(tmp) / "reconciliation.json").exists())


if __name__ == "__main__":
    unittest.main()
