"""Verify cost coverage across export, rediscovery and budget planning."""
from __future__ import annotations

import copy
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from financial_coverage_invariants import budget, fixture, monetary  # noqa: E402
import discover  # noqa: E402
import forge_dashboards as f  # noqa: E402


def exported_names(path):
    return set(re.findall(r"^\s*- record: (\S+)", path.read_text(encoding="utf-8"), re.M))


def rediscover(cap, registry):
    """Rebuild the recorded entry from actual flat and Operator rule names."""
    updated = copy.deepcopy(cap)
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "rules.yml"
        f.emit_recording_rules(f.Ctx(cap, registry), str(path))
        names = exported_names(path)
        if names != exported_names(path.with_name("prometheusrule_llmops.yaml")):
            raise AssertionError("Flat and Kubernetes recording rules differ")
    updated["signals"]["prom-selftest"]["recorded"] = {"metric_names": sorted(names)}
    return updated


class RecordingCoverageTests(unittest.TestCase):
    def assert_subtotal(self, ctx):
        source = ctx.require_financial_source()
        self.assertEqual(source.mode, "recorded")
        self.assertTrue(source.is_subtotal)
        self.assertEqual(source.coverage["status"], "recorded_subtotal")
        self.assertFalse(source.coverage["budget_eligible"])
        self.assertIn("Budget omitted", source.coverage_note())
        self.assertFalse(budget(ctx))
        panels = monetary(f.bp_finops(ctx).d)
        self.assertTrue(panels)
        for panel in panels:
            self.assertIn("subtotal", panel["title"].lower())
            self.assertIn("subtotal", panel["description"].lower())

    def test_partial_or_uncertain_exports_do_not_gain_budget_eligibility(self):
        for reason in ("unpriced_model", "missing_direction", "unknown_discovery"):
            with self.subTest(reason=reason):
                cap, registry = fixture(1, int(reason == "unpriced_model"),
                                        metadata=reason != "unknown_discovery")
                if reason == "missing_direction":
                    registry["models"][0]["output_per_mtok"] = None
                self.assertFalse(budget(f.Ctx(cap, registry)))
                updated = rediscover(cap, registry)
                self.assert_subtotal(f.Ctx(updated, registry))
                # The marker survives even if both the registry and OTel scope change.
                signals = updated["signals"]["prom-selftest"]
                self.assertIn(f.COST_INCOMPLETE, signals["recorded"]["metric_names"])
                del signals["otel_genai"]
                self.assert_subtotal(f.Ctx(updated, fixture(2)[1], "recorded"))

    def test_complete_zero_price_and_large_full_scopes_are_eligible(self):
        for n in (1, 41, 61):
            with self.subTest(models=n):
                cap, registry = fixture(n)
                registry["models"][0]["input_per_mtok"] = 0
                updated = rediscover(cap, registry)
                names = updated["signals"]["prom-selftest"]["recorded"]["metric_names"]
                self.assertNotIn(f.COST_INCOMPLETE, names)
                ctx = f.Ctx(updated, registry, "recorded")
                self.assertEqual(ctx.cost_source.coverage["status"], "recorded_upstream_unverified")
                self.assertEqual(len(budget(ctx)), 1)

    def test_new_unknown_model_and_stale_price_scope_block_budget(self):
        cap, registry = fixture()
        updated = rediscover(cap, registry)
        signals = updated["signals"]["prom-selftest"]
        otel = signals["otel_genai"]
        otel["models_seen"].append("model-001")
        otel["discovery_coverage"] = discover.returned_values_coverage(otel)
        self.assert_subtotal(f.Ctx(updated, registry))
        signals["recorded"].update(model_label=otel["model_label"], models_seen=["model-000"])
        self.assert_subtotal(f.Ctx(updated, fixture(2)[1]))

    def test_recorded_model_must_follow_the_actual_otel_model_dimension(self):
        cap, registry = fixture(2)
        signals = cap["signals"]["prom-selftest"]
        otel = signals["otel_genai"]
        for label in discover.MODEL_LABEL_CANDIDATES["otel_genai"]:
            with self.subTest(label=label):
                otel["model_label"] = label
                updated = rediscover(cap, registry)
                rec = updated["signals"]["prom-selftest"]["recorded"]
                for observed_label, names, complete in (
                        (label, otel["models_seen"], True), (label, ["model-000"], False),
                        ("model", otel["models_seen"], False), (None, [], False)):
                    entry = {"metric_names": rec["metric_names"]}
                    discover.enrich_signal_entry(
                        entry, "recorded", lambda key, _: names if key == observed_label else [], "all")
                    updated["signals"]["prom-selftest"]["recorded"] = entry
                    ctx = f.Ctx(updated, registry)
                    if complete:
                        self.assertEqual(len(budget(ctx)), 1)
                    else:
                        self.assert_subtotal(ctx)

    def test_legacy_partial_rule_detection_is_datasource_scoped(self):
        cap, registry = fixture(1, 1)
        updated = rediscover(cap, registry)
        signals = updated["signals"]["prom-selftest"]
        recorded = signals["recorded"]
        recorded["metric_names"].remove(f.COST_INCOMPLETE)
        self.assert_subtotal(f.Ctx(updated, registry))
        # A standalone external total must not inherit another datasource's gaps.
        signals["recorded"] = {"metric_names": [f.COST_INCOMPLETE, f.PRICE_IN]}
        updated["signals"]["other"] = {"recorded": {"metric_names": [f.COST_RECORDED]}}
        ctx = f.Ctx(updated, registry)
        self.assertEqual(ctx.cost_source.ds_uid, "other")
        self.assertEqual(len(budget(ctx)), 1)

    def test_real_cli_round_trip_keeps_budget_pause_plan(self):
        cap = f.selftest_capability()
        signals = cap["signals"]["prom-selftest"]
        entry = signals["otel_genai"]
        entry["models_seen"] = ["gpt-5.4", "modele-maison-x"]
        entry["discovery_coverage"] = discover.returned_values_coverage(entry)
        cap["signals"]["prom-selftest"] = {"otel_genai": entry}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "cap.json"
            for mode in ("inline", "recorded"):
                out = path.parent / mode
                path.write_text(json.dumps(cap), encoding="utf-8")
                result = subprocess.run([
                    sys.executable, str(ROOT / "scripts" / "forge_dashboards.py"),
                    "--capability", str(path), "--out-dir", str(out), "--blueprints", "finops",
                    "--dry-run", "--with-alerts"], cwd=tmp, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                m = json.loads((out / "deploy_manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(m["financial_source"]["mode"], mode)
                self.assertEqual(m["budget_alert"]["action"], "pause")
                self.assertFalse(m["financial_source"]["coverage"]["budget_eligible"])
                names = exported_names(out / "prometheus_rules_llmops.yml")
                cap["signals"]["prom-selftest"]["recorded"] = {"metric_names": sorted(names)}


if __name__ == "__main__":
    unittest.main()
