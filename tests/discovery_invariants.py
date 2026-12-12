"""Offline discovery-to-budget checks for datasource scope and mixed OTel signals."""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import discover  # noqa: E402
import forge_dashboards as forge  # noqa: E402
from grafana_client import GrafanaClient, GrafanaError, promql_matcher  # noqa: E402


def discover_tokens(labels, broad, *, dotted=False):
    family = "gen_ai.client.token.usage" if dotted else "gen_ai_client_token_usage"
    metric = family + "_sum"
    entry = {"metric_names": [family + "_bucket", metric, "gen_ai_evaluation_score_count"]}
    exact = promql_matcher("__name__", "=", metric)

    def values(label, matcher):
        return (labels if matcher == exact else broad).get(label, [])

    discover.enrich_signal_entry(entry, "otel_genai", values, "all")
    registry = {"models": [{"id": "billable", "input_per_mtok": 1, "output_per_mtok": 2}]}
    ctx = forge.Ctx({"org_id": 1, "signals": {"p": {"otel_genai": entry}}}, registry)
    return entry, ctx


def budgets(ctx):
    return [rule for rule in forge.build_alerts(ctx, "folder", 100)
            if "llm-daily-budget" in rule["uid"]]


class DiscoveryTests(unittest.TestCase):
    def test_uid_precedes_a_different_datasource_with_that_name(self):
        sources = [{"uid": "a", "name": "production", "type": "prometheus"},
                   {"uid": "b", "name": "a", "type": "prometheus"}]
        for selected in ("a", "production"):
            client = mock.Mock()
            client.datasources.return_value = sources
            with mock.patch.object(discover, "probe_prometheus", return_value={}) as probe:
                cap = discover.build_capability_map(client, selected)
                probe.assert_called_once_with(client, sources[0])
            self.assertEqual([d["uid"] for d in cap["datasources"]["prometheus"]], ["a"])
            original = {"datasources": {"prometheus": sources}}
            forged = forge.filter_capability_datasource(original, selected)
            self.assertEqual(forged["datasources"]["prometheus"], sources[:1])

    def test_ambiguous_or_empty_selector_stops_before_probing(self):
        client = mock.Mock()
        client.datasources.return_value = [
            {"uid": uid, "name": "shared", "type": "prometheus"} for uid in ("a", "b")]
        for selector, status in (("shared", 409), ("", 404)):
            with self.subTest(selector=selector), mock.patch.object(discover, "probe_prometheus") as probe:
                with self.assertRaises(GrafanaError) as error:
                    discover.build_capability_map(client, selector, tolerate_datasource_errors=True)
                self.assertEqual(error.exception.status, status)
                probe.assert_not_called()

    def test_unrelated_request_model_cannot_mask_unpriced_response_model(self):
        for dotted in (False, True):
            with self.subTest(dotted=dotted):
                model = "gen_ai.response.model" if dotted else "gen_ai_response_model"
                labels = {model: ["unpriced", "billable"], "gen_ai_system": ["gateway"],
                          "gen_ai_token_type": ["input", "output"]}
                entry, ctx = discover_tokens(labels, {
                    **labels, "gen_ai_request_model": ["billable"],
                    "gen_ai_provider_name": ["evaluator"]}, dotted=dotted)
                self.assertEqual(entry["model_label"], model)
                self.assertEqual(entry["models_seen"], ["billable", "unpriced"])
                self.assertEqual(entry["providers_seen"], ["gateway"])
                self.assertEqual(entry["discovery_coverage"]["counts"]["models_seen"], 2)
                self.assertEqual(ctx.cost_source.coverage["status"], "partial_prices")
                self.assertEqual(budgets(ctx), [])

    def test_exact_and_dialect_wide_values_are_merged_once_for_the_same_label(self):
        labels = {"gen_ai_request_model": ["billable", "new"],
                  "gen_ai_response_model": ["unrelated"], "gen_ai_token_type": ["input"]}
        entry, ctx = discover_tokens(labels, {**labels, "gen_ai_request_model": ["old", "billable"]})
        self.assertEqual(entry["model_label"], "gen_ai_request_model")
        self.assertEqual(entry["models_seen"], ["billable", "new", "old"])
        self.assertEqual(ctx.cost_source.coverage["unpriced_models"], 2)
        self.assertEqual(budgets(ctx), [])

    def test_unsupported_directions_do_not_enable_prices_or_alerts(self):
        for values in (["prompt", "completion"], ["input", "completion"]):
            with self.subTest(values=values):
                labels = {"gen_ai_request_model": ["billable"], "gen_ai_usage_type": values}
                entry, ctx = discover_tokens(labels, {**labels, "gen_ai_token_type": ["input"]})
                self.assertIsNone(ctx.cost_source)
                self.assertNotIn("token_type_label", entry)
                self.assertTrue(any("input" in gap and "output" in gap
                                    for gap in entry["binding_gaps"]))
                self.assertEqual(forge._rule_lines(ctx, "", "5m"), ([], 0))
                self.assertEqual(budgets(ctx), [])

    def test_one_known_direction_is_still_supported(self):
        labels = {"gen_ai_request_model": ["billable"], "token_type": ["output"]}
        entry, ctx = discover_tokens(labels, labels)
        self.assertEqual(entry["token_type_label"], "token_type")
        self.assertEqual(ctx.cost_source.coverage["status"], "all_returned_models_priced")
        self.assertEqual(len(budgets(ctx)), 1)

    def test_conflicting_token_labels_still_fail_closed(self):
        labels = {"gen_ai_request_model": ["billable"], "gen_ai_token_type": ["input"],
                  "token_type": ["prompt"]}
        with self.assertRaisesRegex(ValueError, "ambiguous label bindings"):
            discover_tokens(labels, labels)

    def test_malformed_proxy_lists_fail_in_discovery(self):
        for body in ({"data": [{"model": "bad"}]}, {"data": ["valid", None]},
                     {"data": [], "status": "failed"}):
            with self.subTest(body=body), self.assertRaises(GrafanaError):
                GrafanaClient._proxy_list(body, "label")
        for body in ({"data": []}, {"status": "success", "data": ["valid"]}):
            self.assertEqual(GrafanaClient._proxy_list(body, "label"), body["data"])


if __name__ == "__main__":
    unittest.main()
