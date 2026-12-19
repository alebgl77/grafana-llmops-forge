"""Verify the offline hosting model, capacity cutoffs and scenario-only CLI."""
import json
from itertools import product
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from hosting_scenario import LIMITS, MAX_BYTES, evaluate, load_input, render


def sample():
    return load_input((ROOT / "references/hosting.example.json").read_bytes())


def fixture():
    data = sample()
    data.update(tasks=10, hours=1)
    data["api"].update(cost_per_attempt_microusd=2, success_bps=10000, retry_bps=0)
    data["gpu"].update(count=1, per_gpu_hour_microusd=10, operations_microusd=0,
                       infrastructure_microusd=0, cost_per_attempt_microusd=1,
                       success_bps=10000, retry_bps=0, available_bps=10000,
                       max_utilization_bps=10000, fleet_attempts_per_hour=20)
    return data


class HostingTests(unittest.TestCase):
    def test_lower_spend_can_buy_fewer_successes(self):
        report = evaluate(sample())
        self.assertTrue(report["scenario_only"])
        self.assertEqual(report["verdict"], "unfavorable")
        self.assertEqual(report["reasons"], ["more_expensive"])
        s = report["summary"]
        self.assertEqual((s["api_total_usd"], s["gpu_total_usd"], s["gpu_fixed_usd"]),
                         (2100, 2090, 1980))
        self.assertEqual((s["api_attempts"], s["gpu_attempts"]), (210000, 220000))
        self.assertEqual((s["api_successes"], s["gpu_successes"]), (190000, 180000))
        self.assertAlmostEqual(s["delta_bps"], (2090 / 180000 / (2100 / 190000) - 1) * 10000)
        self.assertAlmostEqual(s["utilization_bps"], 220000 / (720 * 550 * .95) * 10000)
        self.assertEqual((s["first_cheaper_tasks"], s["last_cheaper_tasks"]), (210698, 273600))
        cases = {case["label"]: case for case in report["sensitivity"]}
        self.assertEqual(cases["Demand at 125%"]["verdict"], "favorable")
        self.assertEqual(cases["Demand at 150%"]["reasons"], ["capacity_exceeded"])
        self.assertIn("success_floor", cases["GPU success down 5 points"]["reasons"])
        self.assertEqual(cases["10 extra GPU retries per 100 tasks"]["summary"]["capacity_tasks"], 250800)

    def test_strict_boundaries_and_no_unserved_savings(self):
        for tasks, reason in ((210697, "more_expensive"), (210698, "lower_cost"),
                              (273600, "lower_cost"), (273601, "capacity_exceeded")):
            report = evaluate(dict(sample(), tasks=tasks))
            self.assertEqual(report["reasons"], [reason])
            if tasks in (210697, 210698):
                delta = report["summary"]["delta_bps"] / 100
                self.assertIn(f"{delta:.3g}%", render(report))
                self.assertEqual(delta < 0, reason == "lower_cost")
            if reason == "capacity_exceeded":
                for field in ("gpu_successes", "gpu_per_success_usd", "gpu_total_usd", "delta_bps"):
                    self.assertIsNone(report["summary"][field])
                self.assertIn("exceeds usable fleet capacity", render(report))

    def test_exact_parity_never_wins(self):
        report = evaluate(fixture())
        self.assertEqual(report["reasons"], ["equal_cost"])
        self.assertEqual(report["summary"]["parity_tasks"], 10)
        self.assertEqual(report["summary"]["first_cheaper_tasks"], 11)
        data = fixture()
        data["gpu"]["retry_bps"] = 1
        self.assertEqual(evaluate(data)["reasons"], ["more_expensive"])
        data["api"]["retry_bps"] = 1
        self.assertEqual(evaluate(data)["reasons"], ["lower_cost"])

    def test_thresholds_match_enumeration_even_with_higher_api_fixed_cost(self):
        for af, gf, av, gv in product((0, 2, 10), repeat=4):
            data = fixture()
            data["api"].update(fixed_microusd=af, cost_per_attempt_microusd=av)
            data["gpu"].update(per_gpu_hour_microusd=gf, cost_per_attempt_microusd=gv)
            report = evaluate(data)
            s = report["summary"]
            wins = [n for n in range(1, 21) if gf + n * gv < af + n * av]
            self.assertEqual(s["first_cheaper_tasks"], min(wins, default=None))
            self.assertEqual(s["last_cheaper_tasks"], max(wins, default=None))
            self.assertEqual(report["equal_at_all_volumes"], af == gf and av == gv)
            self.assertEqual(report["verdict"] == "favorable", 10 in wins)

    def test_free_api_and_zero_capacity_are_explicit(self):
        data = fixture()
        data["api"]["cost_per_attempt_microusd"] = 0
        report = evaluate(data)
        self.assertEqual(report["reasons"], ["more_expensive"])
        self.assertIsNone(report["summary"]["delta_bps"])
        self.assertIsNone(report["summary"]["first_cheaper_tasks"])
        for field in ("available_bps", "fleet_attempts_per_hour"):
            data = sample()
            data["gpu"][field] = 0
            report = evaluate(data)
            self.assertEqual(report["reasons"], ["capacity_exceeded"])
            self.assertIsNone(report["summary"]["utilization_bps"])
            self.assertEqual(report["summary"]["capacity_tasks"], 0)

    def test_success_floor_blocks_savings(self):
        report = evaluate(dict(sample(), tasks=250000, min_success_bps=9001))
        self.assertLess(report["summary"]["delta_bps"], 0)
        self.assertEqual(report["reasons"], ["success_floor"])
        self.assertEqual(report["verdict"], "unfavorable")

    def test_incomplete_or_unmatched_assumptions_suppress_projections(self):
        for group, key, value, reason in (("api", "success_bps", 0, "no_success"),
                                          ("gpu", "success_bps", 0, "no_success"),
                                          ("gpu", "operations_microusd", None, "missing_assumptions"),
                                          ("", "same_workload", False, "scope_mismatch"),
                                          ("", "costs_complete", False, "cost_scope")):
            data = sample()
            (data[group] if group else data)[key] = value
            report = evaluate(data)
            self.assertEqual(report["verdict"], "indeterminate")
            self.assertEqual(report["reasons"], [reason])
            self.assertEqual(report["sensitivity"], [])
            self.assertIsNone(report["summary"]["parity_tasks"])
            self.assertIsNone(report["summary"]["gpu_total_usd"])
            self.assertNotIn("Change one assumption", render(report))

    def test_strict_structure_and_bounded_numbers(self):
        for data in (None, [], {}, dict(sample(), prompt="private"), dict(sample(), api=[]),
                     dict(sample(), same_workload=1), dict(sample(), schema=True)):
            with self.assertRaises(ValueError):
                evaluate(data)
        for group, limits in LIMITS.items():
            for key, (low, high) in limits.items():
                for value in (False, low - 1, high + 1, 1.0, "1"):
                    data = sample()
                    (data[group] if group else data)[key] = value
                    with self.assertRaises(ValueError):
                        evaluate(data)
                data = sample()
                del (data[group] if group else data)[key]
                with self.assertRaises(ValueError):
                    evaluate(data)

    def test_reject_ambiguous_or_malformed_json(self):
        for raw in (b'{"gpu":{"a":1,"a":2}}', b'{"a":1e4}', b'{"a":NaN}', b"Infinity",
                    b"1.0", b"\xff", b" " * (MAX_BYTES + 1), b"[" * 5000):
            with self.assertRaises(ValueError):
                load_input(raw)

    def test_reports_are_deterministic_and_contain_no_remote_assets(self):
        data = sample()
        report = evaluate(data)
        self.assertEqual(report, evaluate(dict(reversed(list(data.items())))))
        data["tasks"] += 1
        self.assertNotEqual(report["input_sha256"], evaluate(data)["input_sha256"])
        self.assertEqual(report["assumptions"], sample())
        page = render(report)
        for item in ("default-src 'none'", "COST SCENARIO ONLY", "210,698", report["input_sha256"]):
            self.assertIn(item, page)
        self.assertNotIn("<script", page)
        self.assertNotIn("https:", page)

    def test_cli_writes_both_outputs_and_preserves_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "reports"
            source = Path(tmp) / "input.json"

            def run(path, expected, *args):
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/hosting_scenario.py"), str(path),
                     "--out-dir", str(out), *args], capture_output=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected != 2:
                    self.assertIn(b"scenario_only", result.stdout)
                    report = json.loads((out / "hosting.json").read_bytes())
                    self.assertEqual(report, evaluate(load_input(path.read_bytes())))
                    self.assertEqual((out / "hosting.html").read_bytes(), render(report).encode())

            source.write_text(json.dumps(sample()), encoding="utf-8")
            run(source, 0)
            run(source, 1, "--gate")
            source.write_text(json.dumps(dict(sample(), costs_complete=False)), encoding="utf-8")
            run(source, 1, "--gate")
            source.write_text(json.dumps(dict(sample(), tasks=250000)), encoding="utf-8")
            run(source, 0, "--gate")
            source.write_bytes(b"[]")
            run(source, 2)
            same = out / "hosting.json"
            same.write_bytes(json.dumps(sample()).encode())
            run(same, 2)
            self.assertEqual(load_input(same.read_bytes()), sample())


if __name__ == "__main__":
    unittest.main()
