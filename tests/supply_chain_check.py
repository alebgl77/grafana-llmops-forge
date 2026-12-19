#!/usr/bin/env python3
"""Contrôles autonomes de reproductibilité du paquet et de son SBOM."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import warnings
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "tools" / "package.py"
SBOM = ROOT / "tools" / "sbom.py"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def run(*args: object, expect: int = 0) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONUTF8="1")
    result = subprocess.run(
        [sys.executable, *(str(arg) for arg in args)], cwd=ROOT, env=env,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if result.returncode != expect:
        raise AssertionError(
            f"code {result.returncode}, attendu {expect}: {' '.join(map(str, args))}\n"
            f"{result.stdout}"
        )
    return result


def verification_code(files: list[dict[str, object]]) -> str:
    sha1s = []
    for entry in files:
        checksums = entry["checksums"]
        assert isinstance(checksums, list)
        by_algorithm = {item["algorithm"]: item["checksumValue"]
                        for item in checksums}
        assert set(by_algorithm) == {"SHA1", "SHA256"}
        sha1s.append(by_algorithm["SHA1"])
    return hashlib.sha1("".join(sorted(sha1s)).encode("ascii")).hexdigest()


def verify_release_workflow() -> None:
    workflow = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    ci_workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    lines = workflow.splitlines()
    starts = [index for index, line in enumerate(lines)
              if line.strip() == "python - <<'PY'"]
    assert len(starts) == 1, "freshness check Python introuvable ou ambigu"
    start = starts[0]
    end = next(index for index in range(start + 1, len(lines))
               if lines[index].strip() == "PY")
    fragment = textwrap.dedent("\n".join(lines[start + 1:end]))
    compile(fragment, f"{RELEASE_WORKFLOW}:freshness-check", "exec")

    assert "--clobber" not in workflow
    assert "workflow_call:" in ci_workflow
    assert "group: ci-${{ github.ref }}" in ci_workflow
    assert "uses: ./.github/workflows/ci.yml" in workflow
    assert "needs: ci" in workflow
    ci_job = workflow.index("  ci:")
    package_job = workflow.index("  package:")
    assert ci_job < package_job
    assert "contents: write" not in workflow[ci_job:package_job]
    draft = workflow.index("gh release create \"${GITHUB_REF_NAME}\" --draft")
    attest_build = workflow.index("- name: Attest build provenance")
    attest_sbom = workflow.index("- name: Attest SPDX SBOM")
    publish = workflow.index("- name: Publish only after both attestations succeed")
    assert draft < attest_build < attest_sbom < publish
    assert workflow.count("--draft=false") == 1
    upload = workflow[draft:attest_build]
    for asset in ("dist/grafana-llmops-forge.skill",
                  "dist/grafana-llmops-forge.spdx.json", "dist/SHA256SUMS"):
        assert asset in upload, f"asset de release manquant: {asset}"


def main() -> int:
    verify_release_workflow()
    with tempfile.TemporaryDirectory(prefix="forge-supply-chain-") as tmp_name:
        tmp = pathlib.Path(tmp_name)
        first = tmp / "package.skill"
        second = tmp / "second.skill"
        sbom_a = tmp / "sbom-a.json"
        sbom_b = tmp / "sbom-b.json"

        run(PACKAGE, "--out", first)
        run(PACKAGE, "--out", second)
        assert first.read_bytes() == second.read_bytes(), "paquets non reproductibles"
        run(PACKAGE, "--out", first, "--verify")

        run(SBOM, first, "--out", sbom_a)
        run(SBOM, first, "--out", sbom_b)
        assert sbom_a.read_bytes() == sbom_b.read_bytes(), "SBOM non reproductible"
        run(SBOM, first, "--out", sbom_a, "--verify")

        document = json.loads(sbom_a.read_text(encoding="utf-8"))
        assert document["spdxVersion"] == "SPDX-2.3"
        assert document["creationInfo"]["created"] == "1980-01-01T00:00:00Z"
        with zipfile.ZipFile(first) as package:
            members = sorted(package.namelist())
        expected = {"SKILL.md"}
        expected.update("scripts/" + name + ".py" for name in (
            "compare_runs", "comparison_report", "discover", "forge_dashboards", "grafana_client",
            "pricing_sources", "review", "visual_audit", "export_state",
            "telemetry_diff", "reconcile_costs", "hosting_scenario", "pr_report"))
        expected.update("references/" + name for name in (
            "ai_governance_frameworks.md", "comparison.example.json", "comparison.md",
            "dashboard_blueprints.md", "eu_ai_act_observability.md",
            "grafana_api_compat.md", "instrumentation_guide.md", "locale.fr.json", "model_registry.json",
            "pricing_provenance.md", "query_library.md", "visual_verification.md",
            "otel_counters.md", "telemetry.before.example.json", "telemetry.after.example.json",
            "telemetry_diff.md", "reconciliation.example.json", "reconciliation.md",
            "hosting.example.json", "hosting.md", "pr_report.md"))
        expected_paths = sorted("grafana-llmops-forge/" + name for name in expected)
        assert members == expected_paths, f"unexpected package diff: {set(members) ^ set(expected_paths)}"
        # Exercise the documented quick starts with the actual archive only.
        # The exact member list above is checked before extraction.
        with zipfile.ZipFile(first) as package:
            package.extractall(tmp / "extracted")
        installed = tmp / "extracted" / "grafana-llmops-forge"
        for script, args in (
                ("forge_dashboards.py", ["--selftest", "--blueprints", "finops", "--review"]),
                ("pr_report.py", ["--demo"])):
            subprocess.run([sys.executable, "-I", str(installed / "scripts" / script), *args],
                           cwd=installed, check=True, stdout=subprocess.PIPE)
        assert (installed / "selftest_output" / "review.html").is_file()
        assert not any(name.endswith(("model_registry.local.json",
                                      "model_registry.artificial-analysis.cache.json"))
                       for name in members), (
            "aucun registre local ou cache de prix tiers ne doit etre redistribue")
        files = document["files"]
        assert [entry["fileName"][2:] for entry in files] == members
        assert document["packages"][0]["packageVerificationCode"][
            "packageVerificationCodeValue"] == verification_code(files)
        relationship_types = [item["relationshipType"]
                              for item in document["relationships"]]
        assert relationship_types.count("DESCRIBES") == 1
        assert relationship_types.count("CONTAINS") == len(members)

        tampered = json.loads(sbom_a.read_text(encoding="utf-8"))
        tampered["files"][0]["checksums"][0]["checksumValue"] = "0" * 40
        bad_sbom = tmp / "tampered.json"
        bad_sbom.write_text(json.dumps(tampered), encoding="utf-8")
        run(SBOM, first, "--out", bad_sbom, "--verify", expect=1)

        duplicate = tmp / "duplicate.skill"
        shutil.copyfile(first, duplicate)
        with zipfile.ZipFile(first) as package:
            member = package.infolist()[0]
            content = package.read(member)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(duplicate, "a") as package:
                package.writestr(member.filename, content)
        run(PACKAGE, "--out", duplicate, "--verify", expect=1)
        run(SBOM, duplicate, "--out", tmp / "duplicate.json", expect=1)

        generated_dir = ROOT / "scripts" / "selftest_output"
        generated_existed = generated_dir.exists()
        generated_dir.mkdir(exist_ok=True)
        generated = generated_dir / "package-exclusion-probe.json"
        generated.write_text("generated", encoding="utf-8")
        try:
            excluded = tmp / "excluded.skill"
            run(PACKAGE, "--out", excluded)
            with zipfile.ZipFile(excluded) as package:
                assert not any("selftest_output" in name
                               for name in package.namelist())
        finally:
            generated.unlink(missing_ok=True)
            if not generated_existed:
                generated_dir.rmdir()

        outside = tmp / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        link = ROOT / "scripts" / "package-symlink-probe.py"
        try:
            link.symlink_to(outside)
        except (NotImplementedError, OSError):
            print("symlink probe skipped: platform does not permit symlinks")
        else:
            try:
                run(PACKAGE, "--out", tmp / "symlink.skill", expect=1)
            finally:
                link.unlink(missing_ok=True)

    print("SUPPLY CHAIN PROPRE: paquet + SPDX reproductibles et vérifiés")
    return 0


if __name__ == "__main__":
    sys.exit(main())
