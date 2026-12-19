"""Exercise the actual isolated CLI used by the composite action."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pr_report.py"
REF = ROOT / "references"


class PRTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.summary = self.directory / "summary.md"
        self.summary.write_text("Existing\n", encoding="utf-8")

    def cli(self, *args, status=0, target=None):
        p = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *map(str, args)],
                           cwd=self.directory, capture_output=True, encoding="utf-8",
                           env=dict(os.environ, GITHUB_STEP_SUMMARY=str(target or self.summary)))
        self.assertEqual(p.returncode, status, p.stderr + p.stdout)
        return p.stdout + p.stderr

    def test_examples_are_not_a_release_decision(self):
        text = self.cli("--demo", "--github-summary")
        self.assertIn("synthetic", text)
        self.assertIn("38/40 to 36/40", text)
        self.assertIn("budget_lost", text)
        self.assertIn("Matched 3/3", text)
        self.assertIn("GPU scenario", text)
        self.assertTrue(self.summary.read_text(encoding="utf-8").startswith("Existing\n"))
        self.cli("--gate", "--demo", status=2)

    def test_gate_requires_selected_evidence(self):
        self.cli("--gate", status=2)
        self.cli("--before", REF / "telemetry.before.example.json", status=2)
        self.cli("--gate", "--hosting", REF / "hosting.example.json", status=1)
        self.assertIn("**PASS**", self.cli("--gate", "--reconciliation", REF / "reconciliation.example.json",
                                           "--hosting", REF / "hosting.example.json"))
        self.assertIn("**BLOCK**", self.cli("--before", REF / "telemetry.before.example.json",
                                            "--after", REF / "telemetry.after.example.json",
                                            "--reconciliation", REF / "reconciliation.example.json",
                                            "--gate", status=1))

    def test_redaction_and_incomplete_evidence(self):
        path = self.directory / "private.json"
        data = json.loads((REF / "comparison.example.json").read_text(encoding="utf-8"))
        data["candidate"]["variant"] = "private-model"
        data["candidate"]["tasks"][0]["cost_microusd"] = None
        path.write_text(json.dumps(data), encoding="utf-8")
        text = self.cli("--comparison", path, "--github-summary", "--gate", status=1)
        self.assertIn("**REVIEW**", text)
        self.assertIn("missing_cost", text)
        for word in ("case-14", "private-model", "private.json", "support-demo"):
            self.assertNotIn(word, text + self.summary.read_text(encoding="utf-8"))
        self.assertIn("::notice", text)
        self.cli("--comparison", path, "--github-summary", target=path, status=2)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), data)

    def test_no_trust_in_stale_verdict_or_user_markdown(self):
        path = self.directory / "comparison.json"
        path.write_text('{"verdict":"favorable","private":"::error::secret"}', encoding="utf-8")
        text = self.cli("--comparison", path, "--github-summary", "--gate", status=2)
        self.assertNotIn("secret", text)
        self.assertEqual(self.summary.read_text(encoding="utf-8"), "Existing\n")

    def test_scope_and_queries_never_appear_in_summary(self):
        src = json.loads((REF / "telemetry.before.example.json").read_text(encoding="utf-8"))
        src["instance"]["url"] = "https://private.internal/::error::injected"
        path = self.directory / "map.json"
        path.write_text(json.dumps(src), encoding="utf-8")
        text = self.cli("--before", path, "--after", path, "--gate", "--github-summary")
        self.assertIn("**PASS**", text)
        for value in ("private.internal", "::error::", "gen_ai_", "injected"):
            self.assertNotIn(value, text)


if __name__ == "__main__":
    unittest.main()
