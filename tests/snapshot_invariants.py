"""Verify the read-only CLI against real dry-run exports and a simulated Grafana."""
from __future__ import annotations

import contextlib
import copy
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
import grafana_client as grafana


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan = self.root / "plan"
        self.manifest = self.plan / "deploy_manifest.json"
        self.out = self.root / "backup"
        self.token = "private-credential-for-tests"
        self.client = grafana.GrafanaClient("https://GRAFANA.example/metrics/", token=self.token)
        self.client.password = ""
        self.client.request = mock.Mock(side_effect=self.respond)
        m = self.generate()
        self.folder = "/api/folders/" + m["folder_uid"]
        self.remote = {"/api/org": {"id": m["org_id"]},
                       self.folder: {"uid": m["folder_uid"], "title": m["folder_title"]}}
        self.boards = []
        for item in m["dashboards"]:
            path = "/api/dashboards/uid/" + item["uid"]
            self.boards.append(path)
            board = self.read(self.plan / (item["blueprint"] + ".json"))
            self.remote[path] = {"dashboard": dict(board, version=7, id=31),
                                 "meta": {"folderUid": m["folder_uid"]}}
        for item in m["alerts"]:
            data = self.read(self.plan / f"alert_{item['uid']}.json")
            self.remote["/api/v1/provisioning/alert-rules/" + item["uid"]] = dict(data, isPaused=False)
        self.budget = "/api/v1/provisioning/alert-rules/" + m["budget_alert"]["uid"]

    def read(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def generate(self, *, pause=False, alerts=True):
        cap = forge.selftest_capability()
        if pause:
            del cap["signals"]["prom-selftest"]["litellm"]
        source = self.root / "cap.json"
        source.write_text(json.dumps(cap), encoding="utf-8")
        argv = ["forge", "--dry-run", "--capability", str(source), "--out-dir", str(self.plan),
                "--uid-scope", "pilot", "--export-portable"]
        if alerts:
            argv.append("--with-alerts")
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(forge.main(), 0)
        return self.read(self.manifest)

    def respond(self, method, path):
        self.assertEqual(method, "GET")
        self.assertEqual(self.client._headers()["X-Grafana-Org-Id"], "1")
        if path not in self.remote:
            raise grafana.GrafanaError(404, "absent")
        data = self.remote[path]
        if isinstance(data, Exception):
            raise data
        return copy.deepcopy(data)

    def run_cli(self, *, success=True):
        output = io.StringIO()
        self.client.request.reset_mock()
        with mock.patch.object(grafana, "GrafanaClient", return_value=self.client), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            args = ["--snapshot", str(self.manifest), "--out-dir", str(self.out)]
            if success:
                grafana.main(args)
            else:
                with self.assertRaises(SystemExit) as exc:
                    grafana.main(args)
                self.assertEqual(exc.exception.code, 2)
        self.assertNotIn(self.token, output.getvalue())
        if success:
            path = self.out / "snapshot.json"
            self.assertNotIn(self.token, path.read_text(encoding="utf-8"))
            self.assertIn("folder", output.getvalue())
            return {row["uid"]: row for row in self.read(path)["resources"]}

    def test_scoped_read_only_snapshot_and_diff(self):
        manifest = self.read(self.manifest)
        manifest["dashboards"][0]["url"] = "https://other.invalid/private"
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        expected = set(self.remote)
        self.remote[self.boards[0]]["dashboard"]["title"] = "Before"
        del self.remote[self.boards[1]]
        self.remote[self.budget]["isPaused"] = True
        rows = self.run_cli()
        self.assertCountEqual([c.args[1] for c in self.client.request.call_args_list], expected)
        self.assertEqual(len(rows), len(expected) - 1)
        first, second = [entry["uid"] for entry in manifest["dashboards"][:2]]
        self.assertEqual(rows[first]["action"], "update")
        self.assertEqual(rows[first]["before"]["title"], "Before")
        self.assertEqual(rows[first]["before"]["version"], 7)
        self.assertEqual(rows[second]["action"], "create")
        self.assertIsNone(rows[second]["before"])
        self.assertEqual(rows[manifest["budget_alert"]["uid"]]["action"], "unchanged")
        path = self.out / "snapshot.json"
        self.assertEqual(self.read(path)["manifest_sha256"], hashlib.sha256(self.manifest.read_bytes()).hexdigest())
        self.assertEqual(self.read(path)["instance_sha256"],
                         hashlib.sha256(b"https://grafana.example:443/metrics").hexdigest())
        self.assertNotIn("grafana.example", path.read_text(encoding="utf-8").lower())
        self.assertNotIn("other.invalid", path.read_text(encoding="utf-8"))
        if os.name == "posix":
            self.assertEqual((self.out.stat().st_mode | path.stat().st_mode) & 0o077, 0)

    def test_implicit_budget_pause_and_absence(self):
        m = self.generate(pause=True)
        self.assertEqual(m["budget_alert"]["action"], "pause")
        uid = m["budget_alert"]["uid"]
        for state, action in ((False, "pause"), (True, "unchanged"), (None, "absent")):
            self.out = self.root / action
            if state is None:
                del self.remote[self.budget]
            else:
                self.remote[self.budget]["isPaused"] = state
            row = self.run_cli()[uid]
            self.assertEqual(row["action"], action)
            if state is not None:
                self.assertIs(row["before"]["isPaused"], state)

    def test_no_alerts_no_folder(self):
        self.generate(alerts=False)
        self.remote = {"/api/org": {"id": 1}}
        rows = self.run_cli()
        self.assertEqual({row["action"] for row in rows.values()}, {"create"})
        self.assertEqual({row["kind"] for row in rows.values()}, {"folder", "dashboard"})

    def test_reject_incomplete_or_foreign_exports_before_http(self):
        original = self.read(self.manifest)
        for change in (lambda m: m.update(org_id=True), lambda m: m.update(uid_scope="other"),
                       lambda m: m.update(operation="deploy"), lambda m: m.update(deployment_status="failed"),
                       lambda m: m["dashboards"][0].update(uid="../../other"),
                       lambda m: m["alerts"][0].update(uid=m["alerts"][1]["uid"]),
                       lambda m: m["budget_alert"].update(action="pause"),
                       lambda m: m["budget_alert"].update(org_id=True),
                       lambda m: m["resources"]["alerts"].update(skipped=-1, requested=len(m["alerts"]) - 1),
                       lambda m: m["resources"]["folder"].update(succeeded=False),
                       lambda m: m["export_sha256"].update({"finops.json": "bad"})):
            m = copy.deepcopy(original)
            change(m)
            self.manifest.write_text(json.dumps(m), encoding="utf-8")
            self.run_cli(success=False)
            self.client.request.assert_not_called()
            self.assertFalse(self.out.exists())

    def test_ambiguous_ownership_or_reads_publish_nothing(self):
        for path, replacement in (
                ("/api/org", {"id": 2}), ("/api/org", {"id": True}), ("/api/org", {"id": 1.5}),
                (self.folder, dict(self.remote[self.folder], title="other")),
                (self.boards[0], dict(self.remote[self.boards[0]], meta={"folderUid": "foreign"})),
                (self.boards[0], dict(self.remote[self.boards[0]],
                                      dashboard=dict(self.remote[self.boards[0]]["dashboard"], tags=[]))),
                (self.boards[0], dict(self.remote[self.boards[0]], dashboard=dict(
                    self.remote[self.boards[0]]["dashboard"], tags=["llmops-forge", "finops", "gateway"]))),
                (self.boards[0], dict(self.remote[self.boards[0]], dashboard=dict(
                    self.remote[self.boards[0]]["dashboard"], panels=[None]))),
                (self.budget, dict(self.remote[self.budget], labels={"origin": "llmops-forge"})),
                (self.budget, dict(self.remote[self.budget], data=[{}])),
                (self.budget, dict(self.remote[self.budget], isPaused="false")),
                (self.budget, dict(self.remote[self.budget], annotations={"detail": self.token})),
                (self.budget, dict(self.remote[self.budget], annotations={"url": "https://a/?token=another"})),
                (self.budget, dict(self.remote[self.budget], password="other")),
                (self.budget, grafana.GrafanaError(403, self.token, self.token))):
            with self.subTest(path=path), mock.patch.dict(self.remote, {path: replacement}):
                self.run_cli(success=False)
                self.assertFalse(self.out.exists())

    def test_existing_or_packaged_destination_is_rejected(self):
        for self.out in (self.root, self.plan / "backup", ROOT / "snapshot-test-forbidden"):
            self.run_cli(success=False)
            self.client.request.assert_not_called()

    def test_failed_publication_cleans_private_staging_area(self):
        with mock.patch.object(Path, "replace", side_effect=OSError("write failed")):
            self.run_cli(success=False)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
