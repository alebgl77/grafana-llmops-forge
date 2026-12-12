"""Verify generated Grafana layouts and filter scope without a running instance."""

import copy
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import forge_dashboards as f  # noqa: E402


REGISTRY = {"models": [{"id": "gpt-5.4", "region": "us", "vendor": "example",
                        "input_per_mtok": 1, "output_per_mtok": 2}]}


def capability_variants():
    full = f.selftest_capability()
    yield "full", full
    yield "empty", {}
    yield "queue only", {"signals": {"p": {"tgi": {"metric_names": ["tgi_queue_size"]}}}}
    # Exercise optional panels individually and together, including final rows.
    for dialect, entry in full["signals"]["prom-selftest"].items():
        yield dialect, {"signals": {"p": {dialect: entry}}}
        for metric in entry["metric_names"]:
            sparse = copy.deepcopy(entry)
            sparse["metric_names"].remove(metric)
            yield "missing " + metric, {"signals": {"p": {dialect: sparse}}}
        yield "unlabelled " + dialect, {"signals": {"p": {
            dialect: {"metric_names": entry["metric_names"]}}}}


class DashboardLayoutTests(unittest.TestCase):
    def assert_full_rows(self, board):
        self.assertEqual(f.validate(board), [])
        x = y = height = 0
        for panel in board.d["panels"]:
            pos = panel["gridPos"]
            if x == 24:
                x, y, height = 0, y + height, 0
            self.assertEqual((pos["x"], pos["y"]), (x, y), panel["title"])
            x += pos["w"]
            height = max(height, pos["h"])
        if board.d["panels"]:
            self.assertEqual(x, 24)

    def test_complete_and_partial_signal_maps(self):
        for variant, cap in capability_variants():
            ctx = f.Ctx(cap, REGISTRY)
            for name, build in f.BLUEPRINTS.items():
                with self.subTest(variant=variant, dashboard=name):
                    board = build(ctx)
                    if board is not None:
                        self.assert_full_rows(board)

    def test_automatic_wrap_scales_shared_edges(self):
        board = f.Board("grid", "Test", "", [])
        for width in (4, 8, 5, 24):
            board.text("Test", "content", width, 5)
        self.assert_full_rows(board)
        self.assertEqual([p["gridPos"]["w"] for p in board.d["panels"]], [5, 11, 8, 24])

    def test_governance_keeps_panel_links_when_moving_references(self):
        ctx = f.Ctx(f.selftest_capability(), REGISTRY)
        for frameworks, reference_ids in [(["eu-ai-act"], [1]), (list(f.FRAMEWORKS), [1, 2, 3, 4])]:
            ctx.frameworks = frameworks
            board = f.bp_governance(ctx)
            self.assert_full_rows(board)
            panels = board.d["panels"]
            self.assertEqual(panels[0]["type"], "timeseries")
            self.assertEqual(panels[0]["id"], len(reference_ids) + 1)
            self.assertEqual([p["id"] for p in panels[-len(reference_ids):]], reference_ids)

    def test_request_rate_gap_does_not_push_tokens_onto_another_row(self):
        cap = {"signals": {"p": {"litellm": {"metric_names": [
            "litellm_spend_metric_total", "litellm_output_tokens_metric_total"]}}}}
        panels = f.bp_finops(f.Ctx(cap, REGISTRY)).d["panels"]
        self.assertEqual([p["type"] for p in panels], ["stat", "stat", "text", "stat"])
        self.assertEqual([p["gridPos"]["y"] for p in panels], [0, 0, 0, 0])

    def test_instant_cost_and_comparison_tooltips(self):
        ctx = f.Ctx(f.selftest_capability(), REGISTRY)
        costs = {p["title"]: p for p in f.bp_finops(ctx).d["panels"]}
        ratio = costs["Average cost per request"]
        self.assertEqual(ratio["options"]["graphMode"], "none")
        self.assertEqual(ratio["fieldConfig"]["defaults"]["decimals"], 6)
        self.assertEqual(costs["Spend by team (USD/s)"]["options"]["tooltip"]["mode"], "multi")
        self.assertNotIn("tooltip", costs["Output tokens by model/s"]["options"])
        latency = next(p for p in f.bp_gateway(ctx).d["panels"] if p["title"] == "Latency p50 / p95 / p99")
        self.assertEqual(latency["options"]["tooltip"], {"mode": "multi", "sort": "desc"})

    def test_gateway_filter_uses_discovered_series_and_states_scope(self):
        req = "litellm_proxy_total_requests_metric_total"
        bucket = "litellm_request_total_latency_metric_bucket"
        for names, metric in [([bucket, req], req), ([bucket], bucket), ([req], req)]:
            cap = {"signals": {"p": {"litellm": {"metric_names": names, "model_label": "model"}}}}
            ctx = f.Ctx(cap, REGISTRY)
            ctx.locale_table = f.load_locale("fr")
            board = f.localize(f.bp_gateway(ctx).d, ctx.locale_table)
            variable, = board["templating"]["list"]
            self.assertEqual(variable["query"]["query"], f"label_values({metric}, model)")
            self.assertIn("Modèle", variable["label"])
            self.assertIn("tous les modèles", variable["description"])
        board = f.bp_gateway(f.Ctx(f.selftest_capability(), REGISTRY)).d
        filtered = {p["title"] for p in board["panels"] if any(
            "$model" in t["expr"] for t in p["targets"])}
        self.assertEqual(filtered, {"Requests/s", "Latency p95", "Requests/s by model",
                                    "Latency p50 / p95 / p99"})

    def test_inference_omits_incomplete_prices_and_retains_zero(self):
        cap = {"signals": {"p": {"gpu_dcgm": {"metric_names": ["DCGM_FI_DEV_GPU_UTIL"]}}}}
        partial = [{"id": "out", "output_per_mtok": 4}, {"id": "in", "input_per_mtok": 1},
                   {"id": "unknown", "input_per_mtok": None, "output_per_mtok": 4}]
        complete = {"id": "a|b", "input_per_mtok": 0, "output_per_mtok": 0}
        for models in (partial, partial + [complete]):
            board = f.bp_inference(f.Ctx(cap, {"models": models}))
            self.assert_full_rows(board)
            notes = [p["options"]["content"] for p in board.d["panels"] if p["type"] == "text"]
            if complete in models:
                self.assertIn(r"`a\|b`", notes[0])
                self.assertIn("0$ | 0$", notes[0])
                self.assertNotIn("None$", notes[0])
            else:
                self.assertEqual(notes, [])


if __name__ == "__main__":
    unittest.main()
