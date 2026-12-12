"""Verify offline review semantics using generated panels and untrusted labels."""
import copy
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import forge_dashboards as forge
from review import render_review


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class ReviewTests(unittest.TestCase):
    def setUp(self):
        ctx = forge.Ctx(forge.selftest_capability(), forge.load_registry())
        self.boards = [(name, make(ctx)) for name, make in forge.BLUEPRINTS.items()]
        self.manifest = {
            "org_id": 1, "folder_title": "AI Observability", "generated_at": "2026-10-10T12:00:00Z",
            "financial_source": ctx.financial_manifest(),
            "budget_alert": {"action": "upsert", "daily_budget_usd": 125.0},
            "registry": {"verified_at": "2026-08-15", "status": "stale"},
        }

    def test_real_layout_queries_and_sources_are_preserved(self):
        before = copy.deepcopy([board.d for _, board in self.boards])
        html = render_review(self.boards, self.manifest, [], "en")
        self.assertIn("No live data or Grafana rendering checks", html)
        self.assertIn("Generated · 125 USD", html)
        self.assertIn("2026-10-10 12:00:00 UTC", html)
        self.assertNotIn("2026-08-15", html, "native spend has no registry provenance")
        panels = [p for d in before for p in d["panels"]]
        tags = Elements(html).tags
        self.assertEqual(sum(tag == "article" for tag, _ in tags), len(panels))
        self.assertEqual(sum(tag == "rect" for tag, _ in tags), len(panels))
        self.assertEqual(sum(tag == "section" for tag, _ in tags), len(before))
        ids = {attrs["id"] for _, attrs in tags if "id" in attrs}
        for tag, attrs in tags:
            if tag == "a":
                self.assertIn(attrs["href"], {"#" + name for name in ids})
        for p in panels:
            self.assertIn(escape(p["title"]), html)
            self.assertIn(escape(p.get("datasource", {}).get("uid", "")), html)
            pos = p["gridPos"]
            self.assertIn(f'--area:{pos["y"]+1}/{pos["x"]+1}/span {pos["h"]}/span {pos["w"]}', html)
            for target in p["targets"]:
                self.assertIn(escape(target.get("expr") or target["query"]), html)
        self.assertEqual(before, [board.d for _, board in self.boards])

    def test_cli_reviews_only_this_generation_and_rejects_deployment(self):
        command = [sys.executable, forge.__file__, "--review"]
        with tempfile.TemporaryDirectory() as tmp:
            refused = subprocess.run(command + ["--deploy"], cwd=tmp, capture_output=True)
            self.assertEqual(refused.returncode, 2)
            self.assertIn(b"--review", refused.stderr)
            subprocess.run(command + ["--selftest", "--locale", "fr", "--blueprints", "finops"],
                           cwd=tmp, check=True, capture_output=True)
            out = Path(tmp) / "selftest_output"
            html = (out / "review.html").read_text(encoding="utf-8")
            board = json.loads((out / "finops.json").read_text(encoding="utf-8"))
            self.assertIn(escape(board["title"]), html)
            self.assertIn('lang="fr"', html)
            self.assertIn("Non demandée", html)
            self.assertEqual(html.count("<article "), len(board["panels"]))
            subprocess.run(command + ["--selftest", "--blueprints", "agents", "--with-alerts"],
                           cwd=tmp, check=True, capture_output=True)
            html = (out / "review.html").read_text(encoding="utf-8")
            self.assertNotIn(escape(board["title"]), html)
            self.assertIn("Generated · 100 USD", html)

    def test_localized_partial_costs_and_omissions(self):
        self.manifest["financial_source"].update(
            mode="inline", coverage={"models_seen": 4, "priced_models": 3,
                                     "budget_omission_reason": "Missing output price"})
        self.manifest["budget_alert"] = {"action": "pause", "daily_budget_usd": 1.25}
        html = render_review([], self.manifest, [("agents", "missing signal")], "fr")
        for expected in ('lang="fr"', "Suspendrait l’alerte existante · 1.25 USD", "3 / 4", "Missing output price",
                         "2026-08-15", "Vérifiez les tarifs", "agents · missing signal"):
            self.assertIn(expected, html)
        self.assertNotIn("<section", html)

    def test_untrusted_text_never_becomes_markup_or_navigation(self):
        payload = '"></pre><img src="//example.invalid"><script>alert(1)</script><a href="x">'
        self.manifest.update(folder_title=payload)
        self.manifest["budget_alert"]["reason"] = payload
        _, board = self.boards[0]
        board.d.update(uid=payload, title=payload)
        p = board.d["panels"][0]
        p["targets"][0]["expr"] = payload
        p["datasource"]["uid"] = payload
        board.text(payload, payload)
        html = render_review([(payload, board)], self.manifest, [(payload, payload)], payload)
        self.assertIn("default-src 'none'", html)
        self.assertGreaterEqual(html.count(escape(payload)), 10)
        for tag, attrs in Elements(html).tags:
            self.assertNotIn(tag, {"script", "img", "iframe", "link", "object", "base", "form"})
            self.assertNotIn("src", attrs)
            if "href" in attrs:
                self.assertIn(attrs["href"], {"#board-0", "#index"})


if __name__ == "__main__":
    unittest.main()
