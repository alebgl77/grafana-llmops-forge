"""Exercise renderer integrity and dashboard/panel identity without a browser."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import visual_audit as audit


class RendererTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.png = (Path(__file__).resolve().parents[1]
                   / "docs/assets/dashboard-finops.png").read_bytes()

    def test_probe_rejects_non_png_and_corrupt_payloads(self):
        client = Mock()
        client.get_bytes.return_value = (self.png, "Image/PNG; charset=binary")
        self.assertTrue(audit.renderer_available(client, "a"))
        damaged = bytearray(self.png)
        damaged[damaged.index(b"IDAT") + 4] ^= 1
        for data, mime in [
                (b"<svg>" + b" " * 1024 + b"</svg>", "image/svg+xml"),
                (self.png, "image/jpeg"),
                (b"<html>" * 200, "image/png"),
                (self.png[:8] + b"x" * 1024, "image/png"),
                (self.png[:-12], "image/png"),
                (self.png[:33] + self.png[-12:], "image/png"),
                (damaged, "image/png")]:
            with self.subTest(mime=mime, size=len(data)):
                client.get_bytes.return_value = (data, mime)
                with self.assertRaises(audit.GrafanaError) as caught:
                    audit.renderer_available(client, "a")
                self.assertEqual(caught.exception.status, 502)

    def test_invalid_images_are_rejected_before_writing(self):
        dash = {"uid": "a", "panels": [{"id": 7, "title": "Spend", "type": "stat"}]}
        args = SimpleNamespace(resolved_org_id=3, width=1600, full_height=2200,
                               time_from="now-24h", time_to="now")
        good = (self.png, "image/png")
        bad = (self.png[:-1], "image/png")
        for responses, target, files in [([bad], "full dashboard", []),
                                         ([good, bad], "panel 7", ["full.png"])]:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                client = Mock()
                client.get_bytes.side_effect = responses
                with self.assertRaisesRegex(audit.GrafanaError, target):
                    audit.capture_renderer(client, dash, tmp, args)
                self.assertEqual([p.name for p in Path(tmp).iterdir()], files)


class BrowserTests(unittest.TestCase):
    base = "https://grafana.example/d/proxy/d/a/"

    def test_capture_identity_survives_canonicalization_but_not_scope_changes(self):
        url = self.base + "x?orgId=3&viewPanel=7"
        audit._check_capture_url(url, self.base + "slug?viewPanel=panel-7&orgId=3")
        for query in ("orgId=4&viewPanel=7", "viewPanel=7", "orgId=3", "orgId=3&viewPanel=8",
                      "orgId=3&orgId=4&viewPanel=7", "orgId=3&viewPanel=7&viewPanel=8"):
            with self.subTest(query=query), self.assertRaises(audit.GrafanaError):
                audit._check_capture_url(url, self.base + "slug?" + query)
        with self.assertRaises(audit.GrafanaError):
            audit._check_capture_url(url, url.replace("/d/a/", "/d/b/"))
        with self.assertRaises(audit.GrafanaError):
            audit._check_capture_url(self.base + "x?orgId=3", url)

    def test_time_bounds_are_encoded_as_values(self):
        args = SimpleNamespace(resolved_org_id=3, time_from="now-1h+5m", time_to="now&orgId=4")
        url = audit.playwright_dashboard_url(SimpleNamespace(base="https://grafana.example"),
                                            {"uid": "a"}, args)
        self.assertEqual(parse_qs(urlsplit(url).query),
                         {"orgId": ["3"], "from": [args.time_from], "to": [args.time_to]})

    def test_client_side_redirect_after_goto_is_not_captured(self):
        page = Mock(url=self.base + "x?orgId=3&viewPanel=7")
        page.goto.return_value.status = 200
        page.wait_for_timeout.side_effect = lambda _: setattr(page, "url", self.base + "x?orgId=3")
        with self.assertRaisesRegex(audit.GrafanaError, "panel selection"):
            audit._capture_page(page, page.url, "panel.png", 5, {}, full_page=False)
        page.screenshot.assert_not_called()

    def test_dom_findings_keep_totals_and_identify_affected_files(self):
        page = Mock(url=self.base + "x?orgId=3")
        page.goto.return_value.status = 200
        page.inner_text.side_effect = ["No data", "No data\nUnauthorized"]
        result = {"files": [], "dom_findings": {}, "dom_findings_by_file": {}}
        audit._capture_page(page, page.url, "out/full.png", 1, result, full_page=True)
        page.url += "&viewPanel=7"
        audit._capture_page(page, page.url, "out/panel_07.png", 1, result, full_page=False)
        self.assertEqual(result["dom_findings"], {"No data": 2, "Unauthorized": 1})
        self.assertEqual(result["dom_findings_by_file"], {
            "full.png": {"No data": 1}, "panel_07.png": {"No data": 1, "Unauthorized": 1}})


class CaptureIdentityTests(unittest.TestCase):
    def test_plan_ignores_blank_uids_and_preserves_manifest_panels(self):
        with tempfile.TemporaryDirectory() as tmp:
            dash = {"uid": "a", "title": "FinOps", "panels": [
                {"id": 1, "type": "stat", "title": "Spend"}]}
            Path(tmp, "deploy_manifest.json").write_text(
                json.dumps({"dashboards": [dash]}), encoding="utf-8")
            plan = audit.load_plan(SimpleNamespace(dashboards=tmp, uids="a,, b, b, "))
            self.assertEqual(plan, [dash, {"uid": "b", "title": "b", "panels": []}])

    def test_title_slug_collisions_do_not_overwrite_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            dashboards = [{"uid": uid, "title": title, "panels": []}
                          for uid, title in [("one", "FinOps"), ("two", "FinOps"),
                                             ("three", "FinOps!")]]
            client = SimpleNamespace(base="https://grafana.example", resolve_org=lambda _: 7)

            def capture(_client, dash, out, _args):
                path = Path(out, "full.png")
                path.write_bytes(dash["uid"].encode())
                return {"engine": "renderer", "files": [str(path)], "warnings": []}

            with patch.object(audit, "load_plan", return_value=dashboards), \
                    patch.object(audit, "GrafanaClient", return_value=client), \
                    patch.object(audit, "capture_renderer", side_effect=capture), \
                    patch.object(audit.time, "sleep"), \
                    patch.object(sys, "argv", ["visual_audit", "--engine", "renderer", "--out", tmp]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(audit.main(), 0)
            manifest = json.loads(Path(tmp, "audit_manifest.json").read_text(encoding="utf-8"))
            paths = [entry["files"][0] for entry in manifest["dashboards"]]
            self.assertEqual(len(set(paths)), 3)
            for entry in manifest["dashboards"]:
                self.assertEqual(Path(entry["files"][0]).read_bytes(), entry["uid"].encode())

    def test_instance_org_and_uid_are_part_of_capture_identity(self):
        dash = {"title": "A / ../ title", "uid": "stable"}
        first = audit.capture_directory("https://grafana.example", 1, dash)
        self.assertEqual(first, audit.capture_directory("https://grafana.example/", 1, dash))
        self.assertNotEqual(first, audit.capture_directory("https://grafana.example", 2, dash))
        self.assertNotEqual(first, audit.capture_directory("https://other.example", 1, dash))
        self.assertNotEqual(first, audit.capture_directory("https://grafana.example/subpath", 1, dash))
        self.assertNotEqual(first, audit.capture_directory("https://grafana.example", 1, {**dash, "uid": "other"}))
        self.assertRegex(first, r"^[a-z0-9-]+--[0-9a-f]{16}$")


if __name__ == "__main__":
    unittest.main()
