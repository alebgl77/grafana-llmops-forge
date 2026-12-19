"""Verify inference usage resolution from discovery through rendered queries."""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import discover  # noqa: E402
import forge_dashboards as forge  # noqa: E402
from grafana_client import promql_matcher  # noqa: E402

PREFIX = "gen_ai.client.inference.usage."
TOTALS = [PREFIX + part + "_tokens" for part in ("input", "output")]
SUBSETS = [PREFIX + part for part in ("cache_read.input_tokens", "cache_write.input_tokens",
                                      "reasoning.output_tokens")]
OLD = ["gen_ai_client_token_usage_token_" + member for member in ("bucket", "sum", "count")]
DURATION = ["gen_ai_client_operation_duration_seconds_" + member for member in ("bucket", "count")]
REGISTRY = {"models": [{"id": "m", "vendor": "v", "input_per_mtok": 1, "output_per_mtok": 2}]}


def fixture(names, *, bare=False):
    names = list(names)
    labels = {"gen_ai_request_model": ["m"], "gen_ai_provider_name": ["v"],
              "gen_ai_agent_name": ["agent"], "team": ["team1", "team2"], "job": ["single"],
              "gen_ai_operation_name": ["chat"], "gen_ai_token_type": ["input", "output"]}
    exact = {promql_matcher("__name__", "=", m) for m in names}

    def values(label, matcher):
        if matcher == "all":
            # A broad sample cannot establish the labels of an individual series.
            return {"gen_ai_response_model": ["irrelevant"]}.get(label, [])
        assert matcher in exact
        return [] if bare else labels.get(label, [])

    entry = discover.enrich_signal_entry({"metric_names": names}, "otel_genai", values, "all")
    return {"org_id": 1, "signals": {"usage": {"otel_genai": entry}}}


def panel(board, title):
    return next(p for p in board.d["panels"] if p["title"] == title)


class InferenceCounterTests(unittest.TestCase):
    def test_exact_names_in_queries_with_and_without_prometheus_translation(self):
        for prefix, suffix in (("", ""), ("tenant_", "_total"), ("", "_token_total"), ("", "_token")):
            names = [prefix + m.replace(".", "_") + suffix for m in TOTALS]
            for metrics in (names, TOTALS):
                with self.subTest(metrics=metrics):
                    cap = fixture(metrics)
                    entry = cap["signals"]["usage"]["otel_genai"]
                    self.assertEqual(entry["models_seen"], ["m"])
                    self.assertEqual(entry["providers_seen"], ["v"])
                    q = forge.Ctx(cap, REGISTRY).primary
                    self.assertEqual(q.token_format, "counters")
                    self.assertIsNone(q.s.token_type_label)
                    for direction, name in zip(("input", "output"), metrics):
                        self.assertNotIn("token_type", entry["label_bindings"][name])
                        selector = '{"' + name + '"}' if "." in name else name
                        self.assertEqual(q.tokens_rate(direction, w="5m"), f"sum(rate({selector}[5m]))")

    def test_subsets_are_never_used_as_totals(self):
        for metric, role in zip(SUBSETS, ("cache_read", "cache_write", "reasoning")):
            self.assertEqual(discover.otel_usage_role(metric), role)
            self.assertEqual(discover.otel_usage_role(metric.replace(".", "_") + "_total"), role)
        for names in (SUBSETS, SUBSETS + OLD):
            ctx = forge.Ctx(fixture(names), REGISTRY)
            self.assertIsNone(ctx.primary.tokens_rate("input"))
            self.assertIsNone(ctx.primary.tokens_rate("output"))
            self.assertFalse(ctx.primary.usage_counters)
            self.assertIsNone(ctx.cost_source)
            self.assertFalse(forge.bp_adoption(ctx).d["panels"])
        for name in (PREFIX + "cached.input_tokens", PREFIX + "input_tokens_created",
                     PREFIX + "input_tokens_bucket", PREFIX + "output_tokens_total_extra",
                     "gen_ai.client.inference.operation.input_tokens_sum", "other" + TOTALS[1]):
            self.assertIsNone(discover.otel_usage_role(name))

    def test_mixed_and_partial_do_not_backfill_or_price(self):
        for names in (TOTALS, TOTALS[:1], TOTALS[1:]):
            cap = fixture(OLD + names + SUBSETS)
            ctx = forge.Ctx(cap, REGISTRY)
            q = ctx.primary
            self.assertEqual(q.token_format, "mixed")
            self.assertIsNone(q.tok)
            self.assertIsNone(ctx.cost_source)
            self.assertEqual(ctx.pricing_models(), [])
            self.assertEqual(forge._rule_lines(ctx, "", "5m"), ([], 0))
            self.assertFalse(any("budget" in a["uid"] for a in forge.build_alerts(ctx, "folder", 100)))
            for gaps in (ctx.telemetry_gaps, cap["signals"]["usage"]["otel_genai"]["binding_gaps"]):
                self.assertIn("Mixed OTel", " ".join(gaps))
                for d, name in zip(("input", "output"), TOTALS):
                    if name not in names:
                        self.assertIn(f"No {d} inference total", " ".join(gaps))
                        self.assertIsNone(q.tokens_rate(d))
            board = forge.bp_adoption(ctx)
            self.assertFalse(forge.validate(board))
            total = panel(board, "Inference tokens/s")
            self.assertEqual(len(total["targets"]), len(names))
            self.assertIn("Legacy histograms are excluded", total["description"])
            for p in board.d["panels"]:
                for target in p["targets"]:
                    self.assertNotRegex(target["expr"], r"token_usage|cache_read|cache_write|reasoning|vector\(0\)")

    def test_legacy_remains_priceable(self):
        ctx = forge.Ctx(fixture(OLD), REGISTRY)
        self.assertEqual(ctx.primary.token_format, "legacy")
        self.assertIn(OLD[1], ctx.primary.tokens_rate("input"))
        self.assertEqual(ctx.cost_source.mode, "inline")

    def test_separate_discovery_maps_keep_independent_queries(self):
        before, after = fixture(OLD), fixture(TOTALS + SUBSETS)
        previous = forge.Ctx(before, REGISTRY).primary
        current = forge.Ctx(after, REGISTRY).primary
        for direction, metric in zip(("input", "output"), TOTALS):
            old_query, new_query = previous.tokens_rate(direction), current.tokens_rate(direction)
            self.assertIn(OLD[1], old_query)
            self.assertIn(f'gen_ai_token_type="{direction}"', old_query)
            self.assertNotIn(PREFIX, old_query)
            self.assertIn(metric, new_query)
            self.assertNotIn("token_usage", new_query)
        self.assertEqual(previous.token_format, "legacy")
        self.assertEqual(current.token_format, "counters")

    def test_ambiguous_names_and_namespaces_rejected_in_any_order(self):
        for names in (TOTALS + [TOTALS[0].replace(".", "_") + "_total"],
                      [TOTALS[0], "other_" + TOTALS[1]],
                      TOTALS + ["other_" + m for m in DURATION]):
            messages = []
            for order in (names, reversed(names)):
                with self.assertRaisesRegex(ValueError, "rediscover") as caught:
                    forge.Ctx(fixture(order), REGISTRY)
                messages.append(str(caught.exception))
            self.assertEqual(messages[0], messages[1])

    def test_group_only_with_observed_labels(self):
        cap = fixture(TOTALS + DURATION)
        cap["signals"] = {"unrelated": {"otel_genai": {"metric_names": ["gen_ai_evaluation_score"]}},
                          **cap["signals"]}
        ctx = forge.Ctx(cap, REGISTRY)
        agents = forge.bp_agents(ctx)
        self.assertFalse(forge.validate(agents))
        for d in ("Input", "Output"):
            expr = panel(agents, d + " tokens per agent/s")["targets"][0]["expr"]
            self.assertIn("by(gen_ai_agent_name)", expr)
            self.assertIn(d.lower() + "_tokens", expr)
            self.assertIn("by(team)", panel(forge.bp_adoption(ctx), d + " tokens/s by team")["targets"][0]["expr"])
        for bare in (fixture(TOTALS, bare=True),
                     {"signals": {"p": {"otel_genai": {"metric_names": TOTALS, "model_label": "guessed"}}}}):
            q = forge.Ctx(bare, REGISTRY)
            self.assertEqual(len(forge.bp_adoption(q).d["panels"]), 1)
            self.assertIsNone(q.primary.s.model_label)

    def test_no_arbitrary_cross_source_selection(self):
        cap = fixture(TOTALS)
        cap["signals"] = {"unrelated": {"otel_genai": {"metric_names": ["gen_ai_evaluation_score"]}},
                          **cap["signals"], "gateway": {"litellm": {"metric_names": [
                              "litellm_proxy_total_requests_metric_total", "litellm_spend_metric_total"]}}}
        ctx = forge.Ctx(cap, REGISTRY)
        self.assertEqual(ctx.cost_source.ds_uid, "gateway")
        board = forge.bp_adoption(ctx)
        self.assertEqual(panel(board, "Inference tokens/s")["datasource"]["uid"], "usage")
        self.assertEqual(panel(board, "Requests/s (total)")["datasource"]["uid"], "gateway")
        cap["signals"]["other"] = cap["signals"]["usage"]
        ctx = forge.Ctx(cap, REGISTRY)
        self.assertIsNone(ctx.inference_usage)
        self.assertIn("Multiple OTel inference", " ".join(ctx.telemetry_gaps))

    def test_service_precedes_scrape_job_but_respects_the_cardinality_limit(self):
        cap = fixture(TOTALS + DURATION)
        bindings = cap["signals"]["usage"]["otel_genai"]["label_bindings"]
        for labels in bindings.values():
            labels["group_labels"] = [{"label": "service_name", "cardinality": 5},
                                      {"label": "job", "cardinality": 1}]
        self.assertEqual(forge.Ctx(cap, REGISTRY).primary.s.group_label, "service_name")
        bindings[TOTALS[0]]["group_labels"][0]["cardinality"] = forge.CARDINALITY_LIMIT + 1
        self.assertEqual(forge.Ctx(cap, REGISTRY).primary.s.group_label, "job")

    def test_cli_mixed_data_keeps_an_explicit_warning_in_the_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            path, out = root / "cap.json", root / "output"
            path.write_text(json.dumps(fixture(OLD + TOTALS[:1] + SUBSETS)), encoding="utf-8")
            result = subprocess.run([sys.executable, str(ROOT / "scripts/forge_dashboards.py"),
                                     "--capability", str(path), "--blueprints", "adoption",
                                     "--with-alerts", "--dry-run", "--review", "--locale", "fr",
                                     "--out-dir", str(out)], capture_output=True)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            manifest = json.loads((out / "deploy_manifest.json").read_text(encoding="utf-8"))
            self.assertIn("No output inference total", " ".join(manifest["telemetry_gaps"]))
            self.assertEqual(manifest["budget_alert"]["action"], "pause")
            self.assertEqual(manifest["budget_alert"]["result"], "not_executed")
            self.assertFalse((out / "prometheus_rules_llmops.yml").exists())
            text = (out / "adoption.json").read_text(encoding="utf-8")
            self.assertIn("anciens histogrammes", text)
            self.assertNotIn("cache_read", text)


def check_promql(promtool):
    """Run the actual generated queries against dual-emitted usage and subset samples."""
    scenarios = []
    for dotted in (False, True):
        names = TOTALS + SUBSETS
        if not dotted:
            names = [m.replace(".", "_") + "_total" for m in names]
        ctx = forge.Ctx(fixture(OLD + names), REGISTRY)
        series = [{"series": forge.msel(m), "values": f"0+{rate * 60}x10"}
                  for m, rate in zip(names, (23, 6, 8, 1, 2))]
        series.append({"series": OLD[1] + '{gen_ai_token_type="input"}', "values": "0+9000x10"})
        tests = [{"expr": ctx.primary.tokens_rate(d, w="5m"), "eval_time": "10m",
                  "exp_samples": [{"labels": "{}", "value": v}]} for d, v in (("input", 23), ("output", 6))]
        scenarios.append({"name": f"dual emission dotted={dotted}", "interval": "1m",
                          "input_series": series, "promql_expr_test": tests})
    # Separate discovery snapshots around a cutover. Every five-minute
    # lookback falls entirely inside the old or the new measurement period.
    before = forge.Ctx(fixture(OLD), REGISTRY).primary.tokens_rate("input", w="5m")
    after = forge.Ctx(fixture(TOTALS), REGISTRY).primary.tokens_rate("input", w="5m")
    points = [str(60 * 23 * i) for i in range(11)]
    missing = ["_"] * 20
    scenarios.append({
        "name": "disjoint export windows", "interval": "1m",
        "input_series": [
            {"series": OLD[1] + '{gen_ai_token_type="input"}', "values": " ".join(points + missing)},
            {"series": forge.msel(TOTALS[0]), "values": " ".join(missing + points)}],
        "promql_expr_test": [
            {"expr": expr, "eval_time": when,
             "exp_samples": [{"labels": "{}", "value": 23}] if present else []}
            for expr, when, present in ((before, "10m", True), (after, "10m", False),
                                        (before, "30m", False), (after, "30m", True))]})
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "inference.json"
        path.write_text(json.dumps({"evaluation_interval": "1m", "tests": scenarios}), encoding="utf-8")
        subprocess.run([promtool, "test", "rules", str(path)], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--promtool", help="Also run numeric PromQL tests with this executable.")
    args, rest = parser.parse_known_args()
    if args.promtool:
        check_promql(args.promtool)
    unittest.main(argv=[sys.argv[0], *rest])
