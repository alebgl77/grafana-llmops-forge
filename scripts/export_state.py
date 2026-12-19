"""Commit a local export set. Only exact, unchanged Forge outputs can be retired."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

MANIFEST = "deploy_manifest.json"
RULES = {"prometheus_rules_llmops.yml", "prometheusrule_llmops.yaml"}


def _regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _previous(path):
    if not _regular(path) or path.stat().st_size > 16 * 1024 * 1024:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        return {}
    if (isinstance(data, dict) and data.get("schema") == "grafana-llmops-forge/deployment-manifest"
            and data.get("version") == 2 and isinstance(data.get("export_sha256"), dict)):
        previous = data.get("retained_sha256", {})
        return {**(previous if isinstance(previous, dict) else {}), **data["export_sha256"]}
    return {}


def preflight(directory, names, inputs):
    """Reject local collisions before the first remote write."""
    for name in names | RULES | {MANIFEST}:
        path = Path(directory) / name
        if os.path.lexists(path):
            if not _regular(path) or any(p and Path(p).exists() and path.samefile(p) for p in inputs):
                raise ValueError(f"Unsafe export target {name}")


def publish(directory, staging, manifest, blueprints, *, retire=True):
    """Move staged outputs into place, then publish the inventory last.

    Treat previous manifests as untrusted. Never glob-delete old dashboards,
    follow symlinks or accept arbitrary paths from the manifest. The two fixed
    rule filenames are reserved by the pre-existing rules export contract.
    """
    folder, stage = Path(directory), Path(staging)
    old = _previous(folder / MANIFEST)
    allowed = {b + ext for b in blueprints for ext in (".json", ".portable.json")}
    allowed.update(RULES | {"review.html"})

    def managed(name):
        return name in allowed or re.fullmatch(r"alert_alr-[a-z0-9-]{1,36}\.json", name)

    current = {}
    for path in sorted(stage.iterdir()):
        if not managed(path.name) or not _regular(path):
            raise ValueError("Invalid staged output")
        current[path.name] = _digest(path)
    manifest["export_sha256"] = current
    retained, obsolete, deferred = [], [], {}
    for name in sorted((set(old) | RULES) - set(current)):
        if not managed(name):
            continue
        path = folder / name
        if _regular(path):
            if not retire or manifest["deployment_status"] != "success":
                if name in old:
                    deferred[name] = old[name]
            elif name in RULES or _digest(path) == old.get(name):
                obsolete.append(name)
            else:
                retained.append(name)
    manifest["preserved_local_edits"] = retained
    manifest["retained_sha256"] = deferred
    # Readers validate both status and the inventory if publishing overlaps a read.
    (stage / MANIFEST).write_bytes((json.dumps(manifest, indent=2, ensure_ascii=False)
                                    + "\n").encode("utf-8"))
    preflight(folder, set(current), [])
    # Keep replaced files until all local writes succeed, including the
    # manifest. A crashed process may leave a recovery directory behind.
    backup = Path(tempfile.mkdtemp(dir=folder, prefix=".forge-backup-"))
    moved, installed = [], []
    try:
        for name in [*current, *obsolete, MANIFEST]:
            if _regular(folder / name):
                os.replace(folder / name, backup / name)
                moved.append(name)
            if name not in obsolete:
                os.replace(stage / name, folder / name)
                installed.append(name)
    except OSError:
        for name in reversed(installed):
            if name not in moved:
                (folder / name).unlink()
        for name in reversed(moved):
            os.replace(backup / name, folder / name)
        backup.rmdir()
        raise
    for name in moved:
        (backup / name).unlink()
    backup.rmdir()
