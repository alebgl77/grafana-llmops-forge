"""Verify discovery, dashboard scope and operational alerts without a network."""
from __future__ import annotations

import contextlib
import io
import json
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import discover  # noqa: E402
import forge_dashboards as forge  # noqa: E402
from grafana_client import promql_matcher  # noqa: E402


SPEND = "litellm_spend_metric_total"
REQUESTS = "litellm_proxy_total_requests_metric_total"
FAILURES = "litellm_proxy_failed_requests_metric_total"
DURATION = "gen_ai_client_operation_duration_seconds"
SCORE = "gen_ai_evaluation_score"
TEAMS = ["team-" + str(i) for i in range(6)]
LITE = {
    SPEND: {"team": TEAMS, "job": ["gateway"]},
    REQUESTS: {"model": ["alpha"], "team": TEAMS, "job": ["gateway"]},
    FAILURES: {"model": ["alpha"]},
    "litellm_request_total_latency_metric_bucket": {"model": ["alpha"]},
}


class Metrics:
    """Mirror label-values queries on a whole dialect or an exact metric."""
    def __init__(self, data):
        self.data = data
        self.matches = {promql_matcher("__name__", "=", m): [m] for m in data}

    def prom_metric_names(self, ds, pattern):
        names = [name for name in self.data if re.fullmatch(pattern, name)]
        self.matches[promql_matcher("__name__", "=~", pattern)] = names
        return names

    def prom_label_values(self, ds, label, match):
        return sorted({v for m in self.matches[match] for v in self.data[m].get(label, [])})


def signals(data):
    return discover.probe_prometheus(Metrics(data), {"uid": "p"})


def context(data):
    return forge.Ctx({"org_id": 1, "signals": {"p": signals(data)}}, {"models": []})


def alerts(ctx):
    return {rule["uid"]: rule["data"][0] for rule in forge.build_alerts(ctx, "folder", 100)}


def expressions(board):
    return {panel["title"]: panel["targets"][0]["expr"]
            for panel in board.d["panels"] if panel["targets"]}


def histogram(labels):
    return {SCORE + suffix: labels for suffix in ("_bucket", "_count", "_sum")}


class OperationalTests(unittest.TestCase):
    def test_tied_traffic_sources_preserve_independent_budget_and_explain_choice(self):
        traffic = signals({REQUESTS: {}, FAILURES: {}})
        billing = signals({SPEND: {}})
        for uids in (("a", "b"), ("b", "a")):
            cap = {"org_id": 1, "signals": {uid: traffic for uid in uids}}
            cap["signals"]["billing"] = billing
            ctx = forge.Ctx(cap, {"models": []})
            self.assertIsNone(ctx.operational)
            self.assertIsNone(forge.bp_gateway(ctx))
            self.assertIsNone(forge.bp_adoption(ctx))
            self.assertEqual(ctx.operational_source["candidates"], ["a", "b"])
            self.assertIn("--datasource", ctx.operational_source["reason"])
            self.assertEqual(ctx.cost_source.ds_uid, "billing")
            self.assertEqual(len(alerts(ctx)), 1)
            self.assertTrue(any("daily-budget" in uid for uid in alerts(ctx)))
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            source = root / "cap.json"

            def open_input(path, *args, **kwargs):
                # Exercise the real CLI parser and manifest writer with an in-memory discovery.
                if pathlib.Path(path) == source:
                    return io.StringIO(json.dumps(cap))
                return open(path, *args, **kwargs)

            for name, options, code in (("gateway", [], 2), ("finops", [], 0),
                                        ("gateway", ["--datasource", "b"], 0)):
                out = root / (name + str(code))
                argv = ["forge", "--dry-run", "--capability", str(source), "--out-dir", str(out),
                        "--blueprints", name, *options]
                errors = io.StringIO()
                with mock.patch.object(forge, "open", open_input, create=True), mock.patch.object(sys, "argv", argv), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
                    self.assertEqual(forge.main(), code, errors.getvalue())
                self.assertFalse(source.exists())
                m = json.loads((out / "deploy_manifest.json").read_text(encoding="utf-8"))
                diag = m["operational_source"]
                self.assertEqual(diag["dialect"], "litellm")
                self.assertTrue(diag["reason"])
                self.assertEqual(diag["status"], "selected" if options else "ambiguous")
                self.assertEqual(diag["datasource_uid"], "b" if options else None)

    def test_tied_otel_traffic_does_not_fall_back_to_the_first_source(self):
        src = signals({DURATION + suffix: {"gen_ai_operation_name": ["invoke_agent"],
                                         "error_type": ["http"]} for suffix in ("_bucket", "_count")})
        ctx = forge.Ctx({"org_id": 1, "signals": {"a": src, "b": src}}, {"models": []})
        self.assertEqual(ctx.operational_source["dialect"], "otel_genai")
        for build in (forge.bp_agents, forge.bp_gateway, forge.bp_adoption):
            self.assertIsNone(build(ctx))
        self.assertFalse(alerts(ctx))

    def test_evaluations_do_not_displace_gateway_or_adoption(self):
        before = context(LITE)
        after = context({**LITE, **histogram({"evaluator": ["judge"]})})
        self.assertIn("otel_genai", after.by_datasource["p"])
        self.assertEqual(after.operational.s.dialect, "litellm")
        for build in (forge.bp_gateway, forge.bp_adoption):
            expected = expressions(build(before))
            self.assertTrue(expected)
            self.assertEqual(expressions(build(after)), expected)
        original, current = alerts(before), alerts(after)
        self.assertEqual(sum("burn-" in uid or "signal-lost" in uid for uid in original), 3)
        for uid, rule in original.items():
            self.assertEqual(current[uid], rule)

    def test_latency_bucket_is_not_proof_of_a_request_counter(self):
        ctx = context({**LITE, DURATION + "_bucket": {"error_type": ["http"]}})
        self.assertEqual(ctx.operational.s.dialect, "litellm")
        self.assertIsNone(ctx.q["otel_genai"].req_rate())
        self.assertIsNone(ctx.q["otel_genai"].err_rate())
        self.assertIn(REQUESTS, expressions(forge.bp_gateway(ctx))["Requests/s"])

    def test_traffic_and_price_rules_can_use_different_sources(self):
        tokens = "gen_ai_client_token_usage_token"
        data = {tokens + suffix: {"gen_ai_request_model": ["alpha"],
                                  "gen_ai_token_type": ["input", "output"]}
                for suffix in ("_sum", "_bucket", "_count")}
        cap = {"org_id": 1, "signals": {"billing": signals(data), "gateway": signals(LITE)}}
        registry = {"models": [{"id": "alpha", "input_per_mtok": 1, "output_per_mtok": 2}]}
        ctx = forge.Ctx(cap, registry)
        self.assertEqual(ctx.primary.s.ds_uid, "billing")
        self.assertEqual(ctx.operational.s.ds_uid, "gateway")
        self.assertIn(tokens + "_sum", "\n".join(forge._rule_lines(ctx, "", "5m")[0]))
        for build in (forge.bp_gateway, forge.bp_adoption):
            for panel in build(ctx).d["panels"]:
                if panel["targets"]:
                    self.assertEqual(panel["datasource"]["uid"], "gateway")
        for rule in alerts(ctx).values():
            self.assertEqual(rule["datasourceUid"], "gateway")

    def test_counters_from_different_sources_cannot_produce_a_burn_ratio(self):
        cap = {"org_id": 1, "signals": {"a": signals({FAILURES: {}}),
                                         "b": signals({REQUESTS: {}})}}
        ctx = forge.Ctx(cap, {"models": []})
        self.assertEqual(ctx.operational.s.ds_uid, "b")
        self.assertFalse(any("burn-" in uid for uid in alerts(ctx)))
        self.assertTrue(any("signal-lost" in uid for uid in alerts(ctx)))

    def test_team_precedes_lower_cardinality_job(self):
        ctx = context(LITE)
        spend = expressions(forge.bp_finops(ctx))["Spend by team (USD/s)"]
        self.assertIn("sum by(team)", spend)
        self.assertIn(SPEND, spend)
        self.assertIn("Traffic by team", expressions(forge.bp_adoption(ctx)))

    def test_spend_labels_cannot_filter_requests_or_latency(self):
        data = {**LITE, SPEND: {"model": ["alpha"], "team": TEAMS, "api_provider": ["p"]},
                REQUESTS: {"job": ["gateway"]}, "litellm_request_total_latency_metric_bucket": {},
                "litellm_remaining_requests_metric": {}, "litellm_output_tokens_metric_total": {}}
        ctx = context(data)
        gateway = forge.bp_gateway(ctx)
        self.assertFalse(gateway.d["templating"]["list"])
        self.assertNotIn("$model", json.dumps(gateway.d))
        self.assertNotIn("Requests/s by provider", expressions(gateway))
        self.assertNotIn("Remaining quota (min per provider)", expressions(gateway))
        self.assertNotIn("Distinct models in use", expressions(forge.bp_adoption(ctx)))
        self.assertNotIn("Output tokens by model/s", expressions(forge.bp_finops(ctx)))

    def test_request_filter_and_quota_keep_their_own_dimensions(self):
        ctx = context({**LITE, "litellm_request_total_latency_metric_bucket": {"job": ["gateway"]},
                       "litellm_remaining_requests_metric": {"llm_provider": ["p"]},
                       "litellm_output_tokens_metric_total": {"model_group": ["model-a"]}})
        gateway = expressions(forge.bp_gateway(ctx))
        self.assertIn("$model", gateway["Requests/s"])
        self.assertNotIn("$model", gateway["Latency p95"])
        self.assertIn("min by(llm_provider)", gateway["Remaining quota (min per provider)"])
        self.assertIn("sum by(model_group)", expressions(forge.bp_finops(ctx))["Output tokens by model/s"])

    def test_spend_uses_only_groups_from_its_own_metric(self):
        for labels, group in (({"job": ["gateway"]}, "job"),
                              ({"job": ["gateway"], "team_alias": TEAMS}, "team_alias"),
                              ({"team": list(map(str, range(301))), "job": ["gateway"]}, "job"),
                              ({}, None)):
            with self.subTest(group=group):
                ctx = context({**LITE, SPEND: labels})
                exprs = expressions(forge.bp_finops(ctx))
                self.assertNotIn("Spend by team (USD/s)", exprs)
                self.assertIn("Traffic by team", expressions(forge.bp_adoption(ctx)))
                if group:
                    expr = exprs[f"Spend by {group} (USD/s)"]
                    self.assertIn(f"sum by({group})", expr)
                else:
                    self.assertFalse(any(title.startswith("Spend by ") for title in exprs))

    def test_evaluator_identity_never_becomes_a_model(self):
        ctx = context({**histogram({"evaluator": ["judge"]}), "guardrail_blocked_total": {
            "model": ["only-the-guardrail"]}})
        exprs = expressions(forge.bp_quality(ctx))
        self.assertNotIn("Score by model (p50)", exprs)
        self.assertIn("Median score", exprs)
        self.assertFalse(any("quality-drop" in uid for uid in alerts(ctx)))
        legacy = {"metric_names": list(histogram({})), "model_label": "evaluator"}
        ctx = forge.Ctx({"signals": {"p": {"evals": legacy}}}, {"models": []})
        self.assertNotIn("Score by model (p50)", expressions(forge.bp_quality(ctx)))
        self.assertFalse(any("quality-drop" in uid for uid in alerts(ctx)))

    def test_split_histograms_do_not_generate_a_pooled_alert(self):
        for label in ("evaluator", "gen_ai.evaluation.name"):
            with self.subTest(label=label):
                ctx = context(histogram({"model": ["a"], label: ["judge-one", "judge-two"]}))
                board = forge.bp_quality(ctx)
                self.assertEqual(forge.validate(board), [])
                exprs = expressions(board)
                self.assertNotIn("Median score", exprs)
                self.assertNotIn("Score by model (p50)", exprs)
                self.assertIn(f"sum by(le,{forge.qlbl(label)})", exprs["Median score by evaluator"])
                self.assertIn("Evaluation volume/s", exprs)
                self.assertFalse(any("quality-drop" in uid for uid in alerts(ctx)))
                self.assertNotIn("judge-one", json.dumps(ctx.cap))

    def test_mixed_rubric_versions_are_never_pooled(self):
        for label in ("rubric_version", "gen_ai.evaluation.version", "evaluator_version"):
            labels = {"model": ["alpha"], "evaluator": ["judge"], label: ["v1"]}
            single = context(histogram(labels))
            self.assertIn("Score by model (p50)", expressions(forge.bp_quality(single)))
            self.assertTrue(any("quality-drop" in uid for uid in alerts(single)))
            labels[label].append("v2")
            mixed = context(histogram(labels))
            self.assertEqual(set(expressions(forge.bp_quality(mixed))), {"Evaluation volume/s"})
            self.assertFalse(any("quality-drop" in uid for uid in alerts(mixed)))
            self.assertIn("rubric version", " ".join(mixed.telemetry_gaps))

    def test_gauge_split_and_unsafe_population(self):
        ctx = context({SCORE: {"evaluator": ["a", "b"]}})
        exprs = expressions(forge.bp_quality(ctx))
        self.assertEqual(exprs["Mean score by evaluator"], f"avg by(evaluator)({SCORE})")
        self.assertEqual(exprs["Minimum score by evaluator"], f"min by(evaluator)({SCORE})")
        for labels in ({"evaluator": list(map(str, range(501)))},
                       {"evaluator": ["a"], "gen_ai_evaluation_name": ["b"]},
                       {"evaluator": ["a", "b"], "gen_ai_evaluation_name": ["c", "d"]}):
            ctx = context(histogram(labels))
            self.assertEqual(set(expressions(forge.bp_quality(ctx))), {"Evaluation volume/s"})
            self.assertFalse(any("quality-drop" in uid for uid in alerts(ctx)))


if __name__ == "__main__":
    unittest.main()
