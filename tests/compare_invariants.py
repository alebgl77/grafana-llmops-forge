"""Exercise the offline comparison contract, from paired outcomes to the CI gate."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from compare_runs import _wilson, compare, load_input
from comparison_report import render


def sample():
    def run(variant, cost):
        return {
            "variant": variant, "workload": "support", "cohort": "v1",
            "window_start": "2026-12-01T00:00:00Z", "window_end": "2026-12-02T00:00:00Z",
            "evaluator": "judge-v3", "definition": "grounded-v2",
            "cost_basis": "native_api_usd", "all_attempts": True, "stable": True,
            "tasks": [{"id": f"t{i:02}", "quality": True, "latency_ms": 2000, "cost_microusd": cost}
                      for i in range(40)],
        }
    return {
        "schema": 1, "policy": {"min_tasks": 40, "min_success_bps": 7500,
                                "deadline_ms": 2000, "max_regressions": 4},
        "baseline": run("A", 10000), "candidate": run("B", 9000),
    }


class CompareTests(unittest.TestCase):
    def test_exact_wilson_endpoints_do_not_gain_a_basis_point(self):
        self.assertEqual(_wilson(979, 1375), (6875, 7354))
        self.assertEqual(_wilson(6762, 18375), (3610, 3750))

    def test_example_spends_less_but_costs_more_per_success(self):
        data = load_input((ROOT / "references/comparison.example.json").read_bytes())
        report = compare(data)
        self.assertEqual(report["verdict"], "unfavorable")
        self.assertEqual(report["reasons"], ["more_expensive"])
        for side, successes, total in (("baseline", 38, 380000), ("candidate", 36, 370000)):
            run = report[side]
            self.assertEqual((run["task_count"], run["successes"], run["total_microusd"]),
                             (40, successes, total))
            self.assertAlmostEqual(run["cost_per_success_microusd"], total / successes)
            self.assertLess(run["p95_ms"], 2000)
        self.assertEqual(len(report["paired"]["regressions"]), 3)
        self.assertEqual(len(report["paired"]["recoveries"]), 1)
        economics = report["economics"]
        self.assertEqual(economics["parity_microusd"], 360000)
        self.assertEqual(economics["headroom_microusd"], -10000)
        self.assertEqual(economics["min_successes_to_beat"], 38)  # 37 would only tie.
        self.assertAlmostEqual(economics["delta_bps"], 10000 / 36)
        for locale, parity in (("en", "Break-even spend"), ("fr", "Dépense à parité")):
            html = render(report, locale)
            for value in (parity, report["input_sha256"], report["rule_version"], "default-src 'none'"):
                self.assertIn(value, html)

    def test_pair_by_id_and_count_joint_successes_at_inclusive_limits(self):
        data = sample()
        for side, offset in (("candidate", 0), ("baseline", 3)):
            tasks = data[side]["tasks"]
            tasks[offset]["quality"] = False
            tasks[offset + 1]["latency_ms"] += 1
            tasks[offset + 2].update(quality=False, latency_ms=2001)
            tasks[6]["quality"] = False
        data["candidate"]["tasks"].reverse()
        data["policy"]["max_regressions"] = 3
        report = compare(data)
        self.assertEqual(report["verdict"], "favorable")
        self.assertEqual(report["reasons"], ["lower_cost"])
        run = report["candidate"]
        self.assertEqual((run["quality_passes"], run["on_time"], run["successes"]), (37, 38, 36))
        self.assertEqual((run["p95_ms"], run["wilson_low_bps"], run["wilson_high_bps"]),
                         (2000, 7694, 9605))
        paired = report["paired"]
        self.assertEqual((paired["retained"], paired["failed_both"]), (33, 1))
        for key, offset in (("regressions", 0), ("recoveries", 3)):
            self.assertCountEqual(paired[key], [{"id": f"t{offset+i:02}", "cause": cause}
                                  for i, cause in enumerate(("quality", "latency", "both"))])

    def test_p95_uses_nearest_rank_even_for_a_cheaper_candidate(self):
        data = sample()
        for side in ("baseline", "candidate"):
            tasks = data[side]["tasks"]
            tasks.append(dict(tasks[0], id="extra"))
        for task in data["candidate"]["tasks"][:3]:
            task["latency_ms"] = 2200
        report = compare(data)
        self.assertEqual(report["candidate"]["p95_ms"], 2200)  # rank 39 of 41
        self.assertEqual(report["reasons"], ["latency"])
        self.assertEqual(report["verdict"], "unfavorable")

    def test_all_failures_include_slow_and_unsuccessful_tasks(self):
        data = sample()
        tasks = data["candidate"]["tasks"]
        for task in tasks[:16]:
            task["quality"] = False
        for task in tasks[:3]:
            task["latency_ms"] += 1
        report = compare(data)
        self.assertEqual(report["candidate"]["p95_ms"], 2001)
        self.assertEqual(report["candidate"]["cost_per_success_microusd"], 15000)
        self.assertEqual(report["verdict"], "unfavorable")
        self.assertCountEqual(report["reasons"],
                              ["success_floor", "latency", "regressions", "more_expensive"])

    def test_incomplete_or_incomparable_evidence_blocks_projection(self):
        cases = [
            ("workload", "other", "scope_mismatch"), ("cohort", "v2", "scope_mismatch"),
            ("window_end", "2026-12-03T00:00:00Z", "window_mismatch"),
            ("evaluator", "judge-v2", "evaluator_mismatch"), ("definition", "v3", "evaluator_mismatch"),
            ("variant", "A", "same_variant"), ("cost_basis", "estimate", "cost_scope"),
            ("all_attempts", False, "cost_scope"), ("stable", False, "unstable"),
            ("id", "other", "task_mismatch"), ("min_tasks", 41, "insufficient_tasks"),
            ("min_success_bps", 9500, "uncertain"),
        ]
        for field, value, reason in cases:
            with self.subTest(field=field):
                data = sample()
                run = data["candidate"]
                target = data["policy"] if field in data["policy"] else run
                if field == "id":
                    target = run["tasks"][0]
                target[field] = value
                report = compare(data)
                self.assertEqual(report["verdict"], "indeterminate")
                self.assertIn(reason, report["reasons"])
                self.assertIsNone(report["economics"])
                self.assertNotIn("Break-even spend", render(report, "en"))
                if reason in ("scope_mismatch", "window_mismatch", "evaluator_mismatch", "task_mismatch"):
                    self.assertIsNone(report["paired"])

    def test_missing_is_neither_a_failure_nor_a_free_task(self):
        data = sample()
        tasks = data["baseline"]["tasks"]
        tasks[0]["cost_microusd"] = None
        report = compare(data)
        self.assertEqual(report["baseline"]["cost_count"], 39)
        self.assertIsNone(report["baseline"]["total_microusd"])
        self.assertEqual(report["paired"]["retained"], 40)
        tasks[0].update(quality=None, latency_ms=None)
        tasks[1]["quality"] = None
        report = compare(data)
        self.assertEqual(report["verdict"], "indeterminate")
        self.assertCountEqual(report["reasons"], ["missing_cost", "missing_outcome"])
        self.assertEqual(report["baseline"]["missing_count"], 2)
        for key in ("successes", "cost_per_success_microusd", "p95_ms"):
            self.assertIsNone(report["baseline"][key])
        self.assertIsNone(report["paired"])
        self.assertIsNone(report["economics"])

    def test_repair_list_names_the_missing_side_and_measurement(self):
        data = sample()
        data["candidate"]["tasks"].pop()
        data["baseline"]["tasks"][2]["cost_microusd"] = None
        report = compare(data)
        self.assertEqual(report["missing"], {"candidate": {"task": ["t39"]},
                                             "baseline": {"cost_microusd": ["t02"]}})
        self.assertIsNone(report["economics"])
        self.assertIn("t39", render(report, "fr"))
        self.assertIn("t02", render(report, "en"))

    def test_perfect_sample_cannot_prove_a_perfect_population(self):
        data = sample()
        data["policy"]["min_success_bps"] = 10_000
        report = compare(data)
        self.assertEqual(report["reasons"], ["uncertain"])
        self.assertIn("finite sample", render(report, "en"))

    def test_reloading_sorted_json_keeps_the_same_repair_order(self):
        data = sample()
        data["candidate"]["cohort"] = "v2"
        data["candidate"]["tasks"].pop()
        data["candidate"]["tasks"][0].update(quality=None, cost_microusd=None)
        report = compare(data)
        reloaded = json.loads(json.dumps(report, sort_keys=True))
        for locale in ("en", "fr"):
            self.assertEqual(render(report, locale), render(reloaded, locale))
            self.assertIn("support · v1 / support · v2", render(report, locale))

    def test_no_success_precedes_even_certain_failures(self):
        for side in ("baseline", "candidate"):
            data = sample()
            for task in data[side]["tasks"]:
                task["quality"] = False
            report = compare(data)
            self.assertEqual(report["verdict"], "indeterminate")
            self.assertIn("no_success", report["reasons"])
            self.assertIsNone(report[side]["cost_per_success_microusd"])
            self.assertIsNone(report["economics"])

    def test_zero_spend_and_exact_comparison_beyond_float_precision(self):
        data = sample()
        for task in data["candidate"]["tasks"]:
            task["cost_microusd"] = 0
        economics = compare(data)["economics"]
        self.assertEqual(economics["delta_bps"], -10000)
        self.assertEqual(economics["min_successes_to_beat"], 1)
        for task in data["baseline"]["tasks"]:
            task["cost_microusd"] = 0
        report = compare(data)
        self.assertEqual(report["reasons"], ["equal_cost"])
        self.assertIsNone(report["economics"]["delta_bps"])
        self.assertIsNone(report["economics"]["min_successes_to_beat"])
        for side in ("baseline", "candidate"):
            for task in data[side]["tasks"]:
                task["cost_microusd"] = 2 ** 50
        self.assertIsNone(compare(data)["economics"]["min_successes_to_beat"])
        data["candidate"]["tasks"][0]["cost_microusd"] -= 1
        report = compare(data)
        self.assertEqual(report["verdict"], "favorable")
        self.assertEqual(report["economics"]["min_successes_to_beat"], 40)
        self.assertEqual(report["economics"]["headroom_microusd"], 1)

    def test_large_valid_delta_is_renderable(self):
        data = sample()
        # One microUSD total vs one success. The percent can outgrow Decimal's default precision.
        for side in ("baseline", "candidate"):
            baseline = side == "baseline"
            data[side]["tasks"] = [
                {"id": str(i), "quality": baseline or i == 0, "latency_ms": 100,
                 "cost_microusd": int(i == 0) if baseline else 2 ** 53 - 1}
                for i in range(20000)
            ]
        report = compare(data)
        self.assertGreater(report["economics"]["delta_bps"], 10 ** 28)
        self.assertIn("Unfavorable", render(report, "en"))

    def test_replay_is_deterministic_and_policy_is_part_of_the_evidence(self):
        data = sample()
        before = copy.deepcopy(data)
        report = compare(data)
        self.assertEqual(data, before)
        self.assertEqual(report, compare(load_input(json.dumps(data, sort_keys=True, indent=2).encode())))
        data["candidate"]["tasks"].reverse()
        data["baseline"]["tasks"].append(data["baseline"]["tasks"].pop(0))
        self.assertEqual(compare(data), report)
        self.assertEqual(report["schema"], 1)
        self.assertEqual(report["policy"], data["policy"])
        self.assertRegex(report["rule_version"], r".+")
        self.assertRegex(report["input_sha256"], r"^[0-9a-f]{64}$")
        data["policy"]["max_regressions"] += 1
        self.assertNotEqual(compare(data)["input_sha256"], report["input_sha256"])

    def test_reject_ambiguous_or_malformed_inputs(self):
        raw_input = json.dumps(sample()).encode()
        duplicate = raw_input.replace(b'"quality": true', b'"quality": false, "quality": true', 1)
        for raw in (b"{", duplicate, b"[]", b"NaN", b"\xff"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                compare(load_input(raw))
        for path, value in (
            ("schema", True), ("schema", 2), ("policy.min_tasks", 0), ("policy.deadline_ms", False),
            ("policy.max_regressions", -1), ("policy.min_success_bps", 10001),
            ("candidate.variant", "<img>"), ("candidate.stable", 1), ("candidate.all_attempts", "true"),
            ("candidate.window_start", "2026-12-02T00:00:00Z"),
            ("candidate.window_end", "2026-12-32T00:00:00Z"),
            ("candidate.window_end", "2026-12-2T00:00:00Z"),
            ("task.id", "t01"), ("task.id", "x" * 97), ("task.quality", 1), ("task.latency_ms", -1),
            ("task.cost_microusd", True), ("task.cost_microusd", 0.1), ("task.cost_microusd", 2 ** 53),
            ("task.cost_microusd", float("inf")), ("task.prompt", "unexpected"),
        ):
            with self.subTest(path=path, value=value), self.assertRaises(ValueError):
                data = sample()
                group, _, field = path.rpartition(".")
                target = data["candidate"]["tasks"][0] if group == "task" else data.get(group, data)
                target[field] = value
                compare(load_input(json.dumps(data).encode()))

    def test_gate_and_localized_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.json"
            out = Path(tmp) / "out"
            command = [sys.executable, str(ROOT / "scripts/compare_runs.py"),
                       str(source), "--out-dir", str(out)]

            def invoke(expected, *args):
                source.write_text(json.dumps(data), encoding="utf-8")
                result = subprocess.run(command + list(args), cwd=tmp, capture_output=True)
                self.assertEqual(result.returncode, expected, result.stderr)

            data = sample()
            del data["candidate"]["tasks"][0]["quality"]
            invoke(2)
            self.assertFalse((out / "comparison.json").exists())
            data = sample()
            invoke(0, "--gate")
            data["candidate"]["tasks"][0]["cost_microusd"] += 40000
            invoke(0)
            invoke(1, "--gate")
            self.assertIn("Unfavorable", (out / "comparison.html").read_text(encoding="utf-8"))
            data["candidate"]["stable"] = False
            invoke(0)
            invoke(1, "--locale", "fr", "--gate")
            report = json.loads((out / "comparison.json").read_text(encoding="utf-8"))
            self.assertEqual(report, compare(data))
            html = (out / "comparison.html").read_text(encoding="utf-8")
            self.assertEqual(html.strip(), render(report, "fr").strip())
            for text in ('lang="fr"', "Indéterminé", "Prochaine vérification"):
                self.assertIn(text, html)
            self.assertNotIn("<script", html.lower())
            self.assertIn("What to check next", render(report, "en"))


if __name__ == "__main__":
    unittest.main()
