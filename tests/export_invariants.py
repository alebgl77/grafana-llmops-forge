"""Exercise repeated CLI exports and failure recovery without Grafana."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import forge_dashboards as forge


class ExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cap = self.root / "cap.json"
        self.out = self.root / "out"
        self.manifest = self.out / "deploy_manifest.json"
        self.cap.write_text(json.dumps(forge.selftest_capability()), encoding="utf-8")

    def run_cli(self, *args, status=0):
        argv = ["forge", "--capability", str(self.cap), "--out-dir", str(self.out), *args]
        errors = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stderr(errors), \
                contextlib.redirect_stdout(io.StringIO()), mock.patch.object(forge, "GrafanaClient") as client:
            client.return_value.resolve_org.return_value = 1
            self.assertEqual(forge.main(), status, errors.getvalue())
            if "--deploy" in args:
                client.return_value.ensure_folder.assert_not_called()
                client.return_value.upsert_dashboard.assert_not_called()
                client.return_value.upsert_alert_rule.assert_not_called()
                client.return_value.pause_budget_alert_rule.assert_not_called()
        return json.loads(self.manifest.read_text(encoding="utf-8")) if self.manifest.exists() else None

    def files(self):
        return {p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()}

    def test_explicit_miss_fails_and_counts_skips_before_writes(self):
        self.cap.write_text('{"org_id":1,"signals":{}}', encoding="utf-8")
        for options in (["--dry-run"], ["--deploy", "--best-effort"]):
            result = self.run_cli("--blueprints", "gateway,adoption", "--with-alerts", *options, status=2)
            self.assertEqual(result["deployment_status"], "failed")
            self.assertEqual(result["resources"]["dashboards"],
                             dict(requested=2, skipped=2, succeeded=0, failed=0))
            self.assertEqual(len(result["skipped_blueprints"]), 2)
            self.assertFalse(result["deployed"])
        auto = self.run_cli()
        self.assertEqual(auto["deployment_status"], "success")
        self.assertEqual(len(auto["skipped_blueprints"]), 6)
        self.assertEqual(auto["resources"]["dashboards"]["skipped"], 6)

    def test_reuse_removes_only_original_exports(self):
        first = self.run_cli("--with-alerts", "--review", "--export-portable")
        old = first["export_sha256"]
        self.assertTrue(any(f.startswith("alert_") for f in old))
        for name, digest in old.items():
            self.assertEqual(hashlib.sha256((self.out / name).read_bytes()).hexdigest(), digest)
        (self.out / "gateway.json").write_bytes(b"edited")
        (self.out / "manual.json").write_bytes(b"keep")
        self.cap.write_text('{"org_id":1,"signals":{}}', encoding="utf-8")
        second = self.run_cli("--blueprints", "governance")
        self.assertEqual(second["preserved_local_edits"], ["gateway.json"])
        self.assertEqual(set(self.files()), {"gateway.json", "manual.json", "governance.json", self.manifest.name})
        self.assertEqual(self.files()["gateway.json"], b"edited")
        self.assertEqual(set(second["export_sha256"]), {"governance.json"})

    def test_invalid_blueprint_or_non_file_keeps_previous_outputs(self):
        self.run_cli("--blueprints", "finops", "--review")
        original = self.files()
        self.run_cli("--blueprints", "finpos", status=2)
        self.assertEqual(original, self.files())
        (self.out / "gateway.json").mkdir()
        self.run_cli("--blueprints", "gateway", "--deploy", status=2)
        self.assertEqual(original, self.files())

    def test_failed_required_resource_does_not_prune_the_last_success(self):
        self.run_cli("--blueprints", "gateway")
        self.cap.write_text('{"org_id":1,"signals":{}}', encoding="utf-8")
        m = self.run_cli("--blueprints", "inference", status=2)
        self.assertIn("gateway.json", m["retained_sha256"])
        self.assertIn("gateway.json", self.files())
        self.run_cli("--blueprints", "governance")
        self.assertNotIn("gateway.json", self.files())

    def test_untrusted_manifest_cannot_retire_arbitrary_files(self):
        data = self.run_cli("--blueprints", "finops")
        for name in ("extra.json", "../unrelated.json", "alert_other.json"):
            (self.out / name).write_bytes(b"protected")
            data["export_sha256"][name] = hashlib.sha256(b"protected").hexdigest()
        self.manifest.write_text(json.dumps(data), encoding="utf-8")
        self.run_cli("--blueprints", "governance")
        for name in ("extra.json", "../unrelated.json", "alert_other.json"):
            self.assertEqual((self.out / name).read_bytes(), b"protected")

    def test_interrupted_publish_restores_files_and_inventory(self):
        self.run_cli("--with-alerts", "--export-portable", "--review")
        original = self.files()
        replace = os.replace

        def interrupted(src, dest):
            if Path(dest) == self.manifest and not Path(src).parent.name.startswith(".forge-backup-"):
                raise OSError("interrupted publish")
            return replace(src, dest)

        with mock.patch.object(os, "replace", interrupted):
            self.run_cli("--blueprints", "governance", status=2)
        self.assertEqual(self.files(), original)
        self.assertFalse(list(self.out.glob(".forge-*")))


if __name__ == "__main__":
    unittest.main()
