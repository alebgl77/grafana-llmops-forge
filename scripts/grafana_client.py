"""Client Grafana universel : OSS / Cloud / Enterprise, Grafana 9 → 13+.

Zéro dépendance externe (stdlib uniquement) : portable partout où Python 3.8+ existe.
Auth : GRAFANA_TOKEN (service account, recommandé) ou GRAFANA_USER/GRAFANA_PASSWORD.
Gère les deux générations d'API :
  - legacy      /api/...                          (universelle, v9+)
  - resource    /apis/dashboard.grafana.app/...   (K8s-style, v12+, namespacée)
Le token n'est jamais loggé.
"""

from __future__ import annotations

import argparse
import base64
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request


class GrafanaError(RuntimeError):
    def __init__(self, status, message, body=""):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body


def prometheus_uid_matches(proms: list, selector: str, signal_uids=()) -> set[str]:
    """Prefer a literal UID over a display name, including in legacy signal maps."""
    if not selector:
        return set()
    if selector in signal_uids or any(d.get("uid") == selector for d in proms):
        return {selector}
    return {d["uid"] for d in proms if d.get("uid") and d.get("name") == selector}


def normalized_http_origin(url: str) -> tuple[str, str, int]:
    """Retourne une origine HTTP canonique, ports implicites compris."""
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError
        hostname = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        port = parsed.port or (443 if scheme == "https" else 80)
    except (UnicodeError, ValueError):
        raise GrafanaError(502, "redirect blocked") from None
    return scheme, hostname, port


class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Autorise uniquement les redirections restant sur l'origine Grafana."""

    def __init__(self, allowed_origin: tuple[str, str, int]):
        super().__init__()
        self.allowed_origin = allowed_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            absolute = urllib.parse.urljoin(req.full_url, newurl)
        except ValueError:
            raise GrafanaError(502, "redirect blocked") from None
        if normalized_http_origin(absolute) != self.allowed_origin:
            raise GrafanaError(502, "redirect blocked")
        return super().redirect_request(req, fp, code, msg, headers, absolute)


_PROMQL_LEGACY_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_PROMQL_CONTROL_ESCAPES = {
    "\b": r"\b",
    "\f": r"\f",
    "\n": r"\n",
    "\r": r"\r",
    "\t": r"\t",
}


def promql_string_content(value: object) -> str:
    """Encode le contenu d'une chaine PromQL sans guillemets bruts."""
    out = []
    for char in str(value):
        if char == "\\":
            out.append(r"\\")
        elif char == '"':
            out.append(r'\"')
        elif char in _PROMQL_CONTROL_ESCAPES:
            out.append(_PROMQL_CONTROL_ESCAPES[char])
        elif unicodedata.category(char) in ("Cc", "Cs"):
            point = ord(char)
            if point <= 0xFF:
                out.append(f"\\x{point:02x}")
            elif point <= 0xFFFF:
                out.append(f"\\u{point:04x}")
            else:
                out.append(f"\\U{point:08x}")
        else:
            out.append(char)
    return "".join(out)


def promql_string(value: object) -> str:
    return '"' + promql_string_content(value) + '"'


def promql_name(value: object) -> str:
    name = str(value)
    return name if _PROMQL_LEGACY_NAME.fullmatch(name) else promql_string(name)


def promql_metric_selector(metric: object, selector: str = "") -> str:
    """Rend un nom de metrique, y compris UTF-8, avec son selecteur."""
    name = str(metric)
    if not name:
        return name
    if _PROMQL_LEGACY_NAME.fullmatch(name):
        return name + selector
    inner = (selector[1:-1].strip()
             if selector.startswith("{") and selector.endswith("}") else "")
    return "{" + promql_string(name) + ("," + inner if inner else "") + "}"


def promql_matcher(label: object, operator: str, value: object) -> str:
    if operator not in ("=", "!=", "=~", "!~"):
        raise ValueError("invalid PromQL matcher operator")
    return "{" + promql_name(label) + operator + promql_string(value) + "}"


def det_uid(name: str, prefix: str = "llmops", scope: str | None = None) -> str:
    """UID déterministe (≤40 chars), compatible legacy sans ``scope``.

    Un scope explicite sépare les mêmes blueprints déployés dans plusieurs
    dossiers. Il n'est volontairement pas ajouté au slug : seul le digest
    change, ce qui garde des UIDs courts et lisibles.
    """
    seed = name if scope is None else f"{scope}\0{name}"
    # SHA-1 ne protege aucun secret : il conserve des UIDs publics et deterministes.
    h = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:26]
    return f"{prefix}-{slug}-{h}"[:40]


def alert_logical_identity(uid_name: str) -> str:
    """Identité complète d'une règle, indépendante de l'UID Grafana tronqué."""
    return hashlib.sha256(uid_name.encode("utf-8")).hexdigest()


def _is_forge_budget(rule: dict) -> bool:
    labels = rule.get("labels")
    return (isinstance(labels, dict) and labels.get("origin") == "llmops-forge"
            and labels.get("llmops_rule_identity") == alert_logical_identity("llm-daily-budget")
            and rule.get("ruleGroup") == "llmops-slo")


def _assert_alert_ownership(existing, rule: dict):
    """Shared upsert/pause collision guard; never infer ownership from an UID alone."""
    uid = rule["uid"]
    labels = rule.get("labels") or {}
    expected_identity = labels.get("llmops_rule_identity")
    if not isinstance(expected_identity, str) or not expected_identity:
        raise GrafanaError(400, f"alert rule {uid} has no logical identity; refusing write")
    if not isinstance(existing, dict):
        raise GrafanaError(409, f"alert rule UID {uid}: identity response is not an object; "
                           "refusing overwrite (use --uid-scope)")
    existing_labels = existing.get("labels")
    if not isinstance(existing_labels, dict):
        existing_labels = {}
    def org(value):
        if _is_forge_budget(rule) and (isinstance(value, bool) or not isinstance(value, (int, str))):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    conflicts = [field for field in ("uid", "folderUID", "ruleGroup") if existing.get(field) != rule.get(field)]
    if org(existing.get("orgID")) != org(rule.get("orgID")) or org(rule.get("orgID")) is None:
        conflicts.append("orgID")
    if not labels.get("origin") or existing_labels.get("origin") != labels["origin"]:
        conflicts.append("origin")
    if existing_labels.get("llmops_rule_identity") != expected_identity:
        conflicts.append("logical identity")
    if conflicts:
        raise GrafanaError(409, f"alert rule UID {uid} already belongs to an incompatible rule "
                           f"({', '.join(conflicts)}); refusing overwrite (use --uid-scope)")


def _assert_budget_response(existing, rule: dict):
    _assert_alert_ownership(existing, rule)
    if (type(existing.get("isPaused")) is not bool
            or any(not isinstance(existing.get(key), str) or not existing[key]
                   for key in ("title", "condition", "for", "noDataState", "execErrState"))
            or not isinstance(existing.get("data"), list) or not existing["data"]
            or any(not isinstance(query, dict) for query in existing["data"])
            or not isinstance(existing.get("annotations"), dict)):
        raise GrafanaError(502, f"budget alert {rule['uid']} returned an incomplete rule or ambiguous pause state")


class GrafanaClient:
    def __init__(self, url: str | None = None, token: str | None = None,
                 timeout: int = 20, retries: int = 3, insecure: bool = False):
        self.base = (url or os.environ.get("GRAFANA_URL", "")).rstrip("/")
        if not self.base:
            raise SystemExit("GRAFANA_URL manquant (export GRAFANA_URL=https://...)")
        self.token = token or os.environ.get("GRAFANA_TOKEN", "")
        self.user = os.environ.get("GRAFANA_USER", "")
        self.password = os.environ.get("GRAFANA_PASSWORD", "")
        if not self.token and not (self.user and self.password):
            raise SystemExit("Auth manquante : GRAFANA_TOKEN ou GRAFANA_USER/GRAFANA_PASSWORD")
        self.timeout = timeout
        self.retries = retries
        self.ctx = ssl._create_unverified_context() if insecure else None
        self._origin = normalized_http_origin(self.base)
        handlers = [SameOriginRedirectHandler(self._origin)]
        if self.ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=self.ctx))
        self._opener = urllib.request.build_opener(*handlers)
        self._health = None
        self._namespace = None
        self._scoped_org_id = None

    # ------------------------------------------------------------------ HTTP
    def _headers(self) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        else:
            cred = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            h["Authorization"] = f"Basic {cred}"
        if self._scoped_org_id is not None:
            h["X-Grafana-Org-Id"] = str(self._scoped_org_id)
        return h

    def request(self, method: str, path: str, payload=None, params: dict | None = None,
                raw: bool = False):
        method = method.upper()
        url = self.base + path
        if params:
            sep = "&" if "?" in url else "?"
            url += sep + urllib.parse.urlencode(params, doseq=True)
        data = json.dumps(payload).encode() if payload is not None else None
        last_err = None
        retryable = method in {"GET", "HEAD", "OPTIONS", "PUT"}
        attempts = max(1, self.retries) if retryable else 1
        for attempt in range(attempts):
            req = urllib.request.Request(url, data=data, method=method, headers=self._headers())
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    body = resp.read().decode("utf-8", "replace")
                    if raw:
                        return body
                    if not body.strip():
                        return {}
                    try:
                        return json.loads(body)
                    except json.JSONDecodeError as e:
                        raise GrafanaError(resp.status, "invalid JSON response",
                                           body[:2000]) from e
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:2000]
                if (e.code in (429, 500, 502, 503, 504)
                        and attempt < attempts - 1):
                    time.sleep(1.5 * (attempt + 1))
                    last_err = GrafanaError(e.code, "request failed", body)
                    continue
                raise GrafanaError(e.code, "request failed", body)
            except (urllib.error.URLError, TimeoutError, ssl.SSLError) as e:
                if attempt < attempts - 1:
                    time.sleep(1.5 * (attempt + 1))
                    last_err = e
                    continue
                raise SystemExit("Instance Grafana injoignable") from None
        raise last_err  # pragma: no cover

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def get_bytes(self, path, params: dict | None = None) -> tuple[bytes, str]:
        """GET binaire (rendus PNG). → (bytes, content_type)."""
        url = self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with self._opener.open(req, timeout=max(self.timeout, 90)) as resp:
                return resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            raise GrafanaError(e.code, "request failed",
                               e.read().decode("utf-8", "replace")[:500])
        except (urllib.error.URLError, TimeoutError, ssl.SSLError):
            raise SystemExit("Instance Grafana injoignable") from None

    def post(self, path, payload=None, **kw):
        return self.request("POST", path, payload=payload, **kw)

    def put(self, path, payload=None, **kw):
        return self.request("PUT", path, payload=payload, **kw)

    # Pas de méthode delete() : le client ne peut physiquement pas supprimer un
    # dashboard, un dossier, une datasource ni une règle. La garantie de rayon de
    # souffle devient structurelle plutôt que conventionnelle ; un comité de
    # changement peut le vérifier en lisant ce fichier. Le retour arrière est une
    # action de l'exploitant (README, « What it touches »).

    # -------------------------------------------------------- Identité instance
    def health(self) -> dict:
        if self._health is None:
            self._health = self.get("/api/health")
        return self._health

    def version(self) -> str:
        return str(self.health().get("version", "unknown"))

    def major_version(self) -> int:
        m = re.match(r"(\d+)", self.version())
        return int(m.group(1)) if m else 0

    def _is_grafana_cloud_host(self) -> bool:
        hostname = self._origin[1].lower().rstrip(".")
        return hostname == "grafana.net" or hostname.endswith(".grafana.net")

    def edition(self) -> str:
        """oss | enterprise | cloud (heuristique robuste)."""
        if self._is_grafana_cloud_host():
            return "cloud"
        try:
            lic = self.get("/api/licensing/check")
            if isinstance(lic, dict) and lic.get("status") not in (None, 0, "", "invalid"):
                return "enterprise"
        except GrafanaError:
            pass
        try:
            fs = self.get("/api/frontend/settings")
            ed = str(fs.get("buildInfo", {}).get("edition", "")).lower()
            if "enterprise" in ed:
                return "enterprise"
        except GrafanaError:
            pass
        return "oss"

    def org_id(self) -> int:
        """Org courante du token ; ne jamais supposer 1 (multi-org Enterprise/Cloud)."""
        try:
            body = self.get("/api/org")
            org_id = int(body["id"])
        except KeyError as e:
            raise GrafanaError(502, "invalid /api/org response: missing id",
                               repr(body)) from e
        except (ValueError, TypeError) as e:
            raise GrafanaError(502, "invalid /api/org response: id is not an integer",
                               repr(body)) from e
        if org_id <= 0:
            raise GrafanaError(502, "invalid /api/org response: id must be positive",
                               repr(body))
        return org_id

    def resolve_org(self, requested_org_id: int | None = None) -> int:
        """Scope les requêtes et confirme l'organisation réellement effective.

        ``X-Grafana-Org-Id`` est supporté par les versions Grafana couvertes.
        Certains jetons restent néanmoins liés à leur organisation et ignorent
        l'en-tête. Le GET ``/api/org`` est donc obligatoire après sélection :
        aucune opération ne continue sur une organisation non confirmée.
        """
        previous = self._scoped_org_id
        if requested_org_id is not None:
            try:
                requested = int(requested_org_id)
            except (TypeError, ValueError) as e:
                raise GrafanaError(400, "org id must be an integer") from e
            if requested <= 0:
                raise GrafanaError(400, "org id must be a positive integer")
            self._scoped_org_id = requested
            try:
                effective = self.org_id()
            except GrafanaError as e:
                self._scoped_org_id = previous
                raise GrafanaError(
                    e.status, f"unable to confirm organization: {e}", e.body) from e
            except SystemExit:
                self._scoped_org_id = previous
                raise
            if effective != requested:
                self._scoped_org_id = previous
                raise GrafanaError(
                    409,
                    f"requested organization {requested}, but Grafana confirmed "
                    f"organization {effective}; refusing unscoped requests")
            return effective

        try:
            effective = self.org_id()
        except GrafanaError as e:
            raise GrafanaError(
                e.status, f"unable to confirm organization: {e}", e.body) from e
        self._scoped_org_id = effective
        return effective

    @staticmethod
    def has_exemplar_link(ds: dict) -> bool:
        """La datasource sait-elle router un exemplar vers Tempo ?"""
        dest = (ds.get("jsonData") or {}).get("exemplarTraceIdDestinations") or []
        return any(d.get("datasourceUid") or d.get("datasourceUID") for d in dest)

    def contact_points(self) -> list:
        try:
            return self.get("/api/v1/provisioning/contact-points") or []
        except GrafanaError:
            return []

    def namespace(self) -> str:
        """Namespace des APIs resource : 'default' (self-hosted) ou 'stacks-<id>' (Cloud)."""
        if self._namespace:
            return self._namespace
        if self._is_grafana_cloud_host():
            try:
                fs = self.get("/api/frontend/settings")
                ns = fs.get("namespace") or ""
                if ns:
                    self._namespace = ns
                    return ns
            except GrafanaError:
                pass
            self._namespace = "default"  # dernier recours ; l'API legacy reste utilisée
        else:
            self._namespace = "default"
        return self._namespace

    def has_resource_api(self) -> bool:
        try:
            self.get(f"/apis/dashboard.grafana.app/v1/namespaces/{self.namespace()}/dashboards",
                     params={"limit": 1})
            return True
        except (GrafanaError, SystemExit):
            return False

    # ---------------------------------------------------------------- Datasources
    def datasources(self) -> list:
        body = self.get("/api/datasources")
        if not isinstance(body, list):
            raise GrafanaError(502, "invalid datasource list response", repr(body)[:2000])
        return body

    def prometheus_like(self) -> list:
        return [d for d in self.datasources()
                if d.get("type") in ("prometheus", "grafana-amazonprometheus-datasource",
                                     "grafana-azureprometheus-datasource")
                or "mimir" in (d.get("type") or "")]

    def lokis(self) -> list:
        return [d for d in self.datasources() if d.get("type") == "loki"]

    def tempos(self) -> list:
        return [d for d in self.datasources() if d.get("type") == "tempo"]

    def ds_proxy(self, ds: dict, subpath: str, params: dict | None = None):
        """Requête via le proxy datasource. Préfère l'UID (stable), fallback ID (vieilles versions)."""
        uid = ds.get("uid")
        try:
            return self.get(f"/api/datasources/proxy/uid/{uid}/{subpath.lstrip('/')}", params=params)
        except GrafanaError as e:
            if e.status == 404 and ds.get("id"):
                return self.get(f"/api/datasources/proxy/{ds['id']}/{subpath.lstrip('/')}",
                                params=params)
            raise

    def prom_metric_names(self, ds: dict, match: str) -> list:
        """Noms de métriques matchant un sélecteur ; le cœur du discovery-first."""
        r = self.ds_proxy(ds, "api/v1/label/__name__/values",
                          params={"match[]": promql_matcher("__name__", "=~", match)})
        return sorted(self._proxy_list(r, "Prometheus metric names"))

    def prom_label_values(self, ds: dict, label: str, match: str | None = None) -> list:
        params = {"match[]": match} if match else None
        r = self.ds_proxy(ds, f"api/v1/label/{label}/values", params=params)
        return self._proxy_list(r, f"Prometheus label {label}")

    def loki_labels(self, ds: dict) -> list:
        r = self.ds_proxy(ds, "loki/api/v1/labels")
        return self._proxy_list(r, "Loki labels")

    @staticmethod
    def _proxy_list(body, operation: str) -> list:
        """Valide une réponse proxy : seul ``data: []`` est un vide sain."""
        if (not isinstance(body, dict) or body.get("status", "success") != "success"
                or not isinstance(body.get("data"), list)
                or not all(isinstance(value, str) for value in body["data"])):
            raise GrafanaError(502, f"invalid {operation} proxy response",
                               repr(body)[:2000])
        return body["data"]

    # ------------------------------------------------------------------ Folders
    def ensure_folder(self, title: str, uid: str | None = None) -> dict:
        uid = uid or det_uid(title, "fold")
        try:
            return self.get(f"/api/folders/{uid}")
        except GrafanaError as e:
            if e.status != 404:
                raise
        return self.post("/api/folders", {"uid": uid, "title": title})

    # --------------------------------------------------------------- Dashboards
    def upsert_dashboard(self, dashboard: dict, folder_uid: str, message: str = "forge") -> dict:
        """Upsert via API legacy (universelle). Fallback API resource si legacy indisponible."""
        uid = dashboard.get("uid") or det_uid(dashboard.get("title", "dash"))
        try:
            existing = self.get(f"/api/dashboards/uid/{uid}")
        except GrafanaError as e:
            if e.status != 404:
                raise
        else:
            existing_folder = ((existing.get("meta") or {}).get("folderUid")
                               if isinstance(existing, dict) else None)
            if existing_folder != folder_uid:
                detail = existing_folder if existing_folder is not None else "unknown"
                raise GrafanaError(
                    409,
                    f"dashboard UID {uid} already exists in folder {detail}; "
                    "refusing cross-folder overwrite (use --uid-scope)",
                    repr(existing)[:2000])
        payload = {"dashboard": dashboard, "folderUid": folder_uid,
                   "overwrite": True, "message": message}
        try:
            return self.post("/api/dashboards/db", payload)
        except GrafanaError as e:
            if e.status not in (404, 405):
                raise
        # Fallback K8s-style (instances futures où l'API legacy serait retirée)
        ns = self.namespace()
        name = uid
        body = {"metadata": {"name": name,
                             "annotations": {"grafana.app/folder": folder_uid,
                                             "grafana.app/message": message}},
                "spec": dashboard}
        try:
            return self.put(f"/apis/dashboard.grafana.app/v1/namespaces/{ns}/dashboards/{name}",
                            body)
        except GrafanaError as e:
            if e.status == 404:
                return self.post(f"/apis/dashboard.grafana.app/v1/namespaces/{ns}/dashboards", body)
            raise

    def dashboard_url(self, result: dict, dashboard: dict) -> str:
        if isinstance(result, dict) and result.get("url"):
            return self.base + result["url"]
        uid = (result.get("uid") if isinstance(result, dict) else None) or dashboard.get("uid", "")
        return f"{self.base}/d/{uid}"

    # ----------------------------------------------------------------- Alerting
    def upsert_alert_rule(self, rule: dict) -> dict:
        """Provisioning API (Grafana ≥ 9.4). Idempotent via UID déterministe."""
        uid = rule["uid"]
        expected_identity = (rule.get("labels") or {}).get("llmops_rule_identity")
        if not isinstance(expected_identity, str) or not expected_identity:
            raise GrafanaError(
                400, f"alert rule {uid} has no logical identity; refusing write")
        try:
            existing = self.get(f"/api/v1/provisioning/alert-rules/{uid}")
        except GrafanaError as e:
            if e.status == 404:
                return self.post("/api/v1/provisioning/alert-rules", rule)
            raise

        _assert_alert_ownership(existing, rule)
        if _is_forge_budget(rule):
            _assert_budget_response(existing, rule)
            # Coverage recovery updates the calculation but never silently resumes a budget.
            payload = dict(rule, isPaused=existing["isPaused"])
            result = self.put(f"/api/v1/provisioning/alert-rules/{uid}", payload)
            _assert_budget_response(result, rule)
            if result["isPaused"] != payload["isPaused"]:
                raise GrafanaError(502, f"budget alert {uid}: pause preservation was not confirmed")
            return result
        return self.put(f"/api/v1/provisioning/alert-rules/{uid}", rule)

    def pause_budget_alert_rule(self, rule: dict) -> str:
        """Pause one owned budget in its resolved scope; never create or list rules."""
        if not _is_forge_budget(rule):
            raise GrafanaError(400, "refusing to pause anything other than the Forge financial budget")
        uid = rule["uid"]
        path = f"/api/v1/provisioning/alert-rules/{uid}"
        try:
            existing = self.get(path)
        except GrafanaError as error:
            if error.status == 404:
                return "absent"
            raise
        _assert_budget_response(existing, rule)
        if existing["isPaused"]:
            return "already_paused"
        payload = copy.deepcopy(existing)
        payload["isPaused"] = True
        result = self.put(path, payload)
        _assert_budget_response(result, rule)
        if result["isPaused"] is not True:
            raise GrafanaError(502, f"budget alert {uid}: pause was not confirmed")
        return "paused"


_BOARD_NAMES = {
    "finops": "ai-executive-finops", "gateway": "ai-gateway-operations",
    "agents": "ai-agents-rag", "adoption": "ai-adoption",
    "inference": "ai-inference-selfhosted", "governance": "ai-governance-eu-ai-act",
    "quality": "ai-quality-evals",
}
_RULE_NAMES = ("llm-burn-fast", "llm-burn-slow", "llm-signal-lost", "llm-ttft-p95",
               "llm-daily-budget", "vllm-kv-cache", "llm-quality-drop")


class SnapshotError(ValueError):
    """Only fixed messages, safe to show without logging server responses."""


def _require(condition, message):
    if not condition:
        raise SnapshotError(message)


def _read_export(path):
    from export_state import _regular

    def unique_keys(pairs):
        data = dict(pairs)
        _require(len(data) == len(pairs), "duplicate JSON key")
        return data

    _require(_regular(path), "expected a regular export file")
    raw = path.read_bytes()
    obj = json.loads(raw, object_pairs_hook=unique_keys)
    _require(isinstance(obj, dict), "expected a JSON object")
    return obj, hashlib.sha256(raw).hexdigest()


def _check_board(board, uid, blueprint):
    _require(isinstance(board, dict) and board.get("uid") == uid
             and isinstance(board.get("tags"), list) and "llmops-forge" in board["tags"]
             and set(_BOARD_NAMES).intersection(board["tags"]) == {blueprint}
             and isinstance(board.get("panels"), list) and board["panels"]
             and all(isinstance(panel, dict) and isinstance(panel.get("type"), str)
                     and panel["type"] for panel in board["panels"])
             and isinstance(board.get("title"), str) and board["title"],
             "dashboard identity or content could not be verified")


def _snapshot_plan(path):
    """Validate every requested UID and file before making any HTTP requests."""
    manifest, digest = _read_export(path)
    _require(manifest["schema"] == "grafana-llmops-forge/deployment-manifest"
             and manifest["version"] == 2 and manifest["operation"] == "generate"
             and manifest["deployment_status"] == "success" and manifest["deployed"] is False
             and not manifest["errors"] and isinstance(manifest["export_sha256"], dict),
             "use a successful local generation with export checksums")
    org, scope = manifest["org_id"], manifest["uid_scope"]
    title, folder = manifest["folder_title"], manifest["folder_uid"]
    _require(type(org) is int and org > 0 and (scope is None or isinstance(scope, str))
             and isinstance(title, str) and title.strip() and folder == det_uid(title, "fold", scope),
             "invalid organization or folder scope")
    rules = {det_uid(name, "alr", scope): name for name in _RULE_NAMES}
    _require(len(rules) == len(_RULE_NAMES), "alert UID collision")

    def identity(uid):
        return {"uid": uid, "folderUID": folder, "orgID": org, "ruleGroup": "llmops-slo",
                "labels": {"origin": "llmops-forge",
                           "llmops_rule_identity": alert_logical_identity(rules[uid])}}

    skipped = [item["blueprint"] for item in manifest["skipped_blueprints"]]
    _require(len(set(skipped)) == len(skipped) and set(skipped) <= set(_BOARD_NAMES),
             "invalid skipped dashboard inventory")
    targets, files, seen = [], set(), set()
    for group, expected in (("folder", 0), ("dashboards", len(skipped)), ("alerts", 0)):
        counts = manifest["resources"][group]
        entries = [] if group == "folder" else manifest[group]
        _require(isinstance(entries, list) and all(type(counts[k]) is int for k in
                 ("succeeded", "failed", "skipped", "requested")) and counts["skipped"] == expected
                 and counts["succeeded"] == len(entries) and counts["requested"] == len(entries) + expected
                 and counts["failed"] == 0, "inconsistent resource inventory")
    for kind in ("dashboard", "alert"):
        for item in manifest[kind + "s"]:
            uid = item["uid"]
            _require(item["status"] == "succeeded" and uid not in seen and "action" not in item,
                     "duplicate, failed or unexpected resource")
            seen.add(uid)
            if kind == "dashboard":
                name = item["blueprint"]
                _require(name in _BOARD_NAMES and name not in skipped
                         and uid == det_uid(_BOARD_NAMES[name], scope=scope),
                         "dashboard UID outside scope")
                filename = name + ".json"
            else:
                _require(uid in rules, "alert UID outside scope")
                filename = f"alert_{uid}.json"
            desired, checksum = _read_export(path.parent / filename)
            _require(checksum == manifest["export_sha256"][filename] and desired["title"] == item["title"],
                     "export differs from manifest")
            files.add(filename)
            if kind == "dashboard":
                _check_board(desired, uid, name)
            else:
                _require(type(desired["orgID"]) is int, "invalid alert organization")
                _assert_alert_ownership(desired, identity(uid))
            targets.append((kind, uid, desired, name if kind == "dashboard" else None))
    _require(files == {f for f in manifest["export_sha256"]
                       if f.endswith(".json") and not f.endswith(".portable.json")},
             "incomplete resource inventory")
    budget = manifest["budget_alert"]
    uid = det_uid("llm-daily-budget", "alr", scope)
    _require(budget["uid"] == uid and type(budget["org_id"]) is int and budget["org_id"] == org
             and budget["folder_uid"] == folder
             and budget["action"] in ("upsert", "pause", "not_requested")
             and (budget["action"] == "upsert") == (uid in seen)
             and (budget["action"] != "not_requested" or not manifest["alerts"]),
             "inconsistent budget scope or action")
    if budget["action"] == "pause":
        targets.append(("alert", uid, identity(uid), "pause"))
    return org, folder, title, digest, targets


def _current(client, path):
    try:
        data = client.get(path)
    except GrafanaError as exc:
        if exc.status == 404:
            return None
        raise
    _require(isinstance(data, dict), "invalid Grafana resource response")
    return data


def _snapshot_resources(client, folder, title, targets):
    existing = _current(client, "/api/folders/" + folder)
    if existing is not None:
        _require(existing.get("uid") == folder and existing.get("title") == title
                 and not existing.get("parentUid"), "folder identity mismatch")
        existing = {k: existing[k] for k in ("uid", "title", "id", "version") if k in existing}
    yield {"kind": "folder", "uid": folder, "before": existing,
           "action": "create" if existing is None else "unchanged"}
    for kind, uid, desired, extra in targets:
        dashboard = kind == "dashboard"
        path = "/api/dashboards/uid/" if dashboard else "/api/v1/provisioning/alert-rules/"
        before = _current(client, path + uid)
        pause = not dashboard and extra == "pause"
        action = "absent" if pause else "create"
        if before is not None:
            _require(existing is not None, "found resource without its expected folder")
            if dashboard:
                _require(before["meta"]["folderUid"] == folder, "dashboard folder mismatch")
                before = before["dashboard"]
                _check_board(before, uid, extra)
            else:
                _require(type(before["orgID"]) is int, "invalid alert organization")
                # All Forge rules need the same complete provisioning response for rollback.
                _assert_budget_response(before, desired)
                _require(all(isinstance(q.get("refId"), str) and q["refId"]
                             and isinstance(q.get("datasourceUid"), str) and q["datasourceUid"]
                             and isinstance(q.get("model"), dict) and q["model"] for q in before["data"])
                         and before["condition"] in {q["refId"] for q in before["data"]},
                         "alert query or evaluation condition is incomplete")
                desired = dict(desired, isPaused=before["isPaused"] if _is_forge_budget(desired) else False)
            ignored = {"id", "version"} if dashboard else {"id", "updated", "provenance"}
            changed = any(k not in before or k not in desired or before[k] != desired[k]
                          for k in (before.keys() | desired.keys()) - ignored)
            action = "update" if changed else "unchanged"
            if pause:
                action = "unchanged" if before["isPaused"] else "pause"
        yield {"kind": kind, "uid": uid, "before": before, "action": action}


def snapshot(path, directory):
    """Read only the scoped resources in a local Forge plan and save their prior state."""
    _require(not any(p.drive.startswith("\\\\") for p in (path, directory)), "use local files")
    output = directory.resolve()
    _require(not os.path.lexists(directory) and output.parent.is_dir()
             and not output.is_relative_to(Path(__file__).resolve().parents[1])
             and not output.is_relative_to(path.parent.resolve()),
             "use a new directory outside the project and export, under an existing private parent")
    org, folder, title, checksum, targets = _snapshot_plan(path)
    client = GrafanaClient()
    address = urllib.parse.urlsplit(client.base)
    _require(address.username is None and not address.query and not address.fragment,
             "use a Grafana URL without credentials, query or fragment")
    scheme, host, port = client._origin
    authority = f"[{host}]" if ":" in host else host
    instance = f"{scheme}://{authority}:{port}{address.path.rstrip('/')}"
    # This one-use client must confirm an exact integer, without coercing booleans or floats.
    client._scoped_org_id = org
    effective = client.get("/api/org")
    _require(isinstance(effective, dict) and type(effective.get("id")) is int and effective["id"] == org,
             "Grafana did not confirm the requested organization")
    rows = list(_snapshot_resources(client, folder, title, targets))
    payload = json.dumps({"schema": "grafana-llmops-forge/snapshot", "version": 1,
                          "captured_at": datetime.now(timezone.utc).isoformat(),
                          "instance_sha256": hashlib.sha256(instance.encode()).hexdigest(),
                          "org_id": org, "folder_uid": folder, "manifest_sha256": checksum,
                          "resources": rows}, indent=2, allow_nan=False)
    secrets = (client.token, client.password, client._headers()["Authorization"].split(" ", 1)[1])
    _require(not any(s and json.dumps(s)[1:-1] in payload for s in secrets)
             and not re.search(r'(?i)"(?:authorization|(?:access[_-]?)?token|password|api[_-]?key|secret|secureJsonData)"\s*:'
                               r'|[?&](?:access[_-]?token|token|api[_-]?key|password)='
                               r'|(?:Bearer\s+|glsa_|glc_)[a-z0-9._/-]+', payload),
             "possible credentials in resource content, refusing to save")
    output.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(dir=output) as stage:
            with tempfile.NamedTemporaryFile(dir=stage, delete=False) as stream:
                stream.write((payload + "\n").encode())
            Path(stream.name).replace(output / "snapshot.json")
    except OSError:
        output.rmdir()
        raise
    for row in rows:
        print(f"{row['action']:9} {row['kind']:9} {row['uid']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect Grafana or snapshot a generated Forge plan.")
    parser.add_argument("--snapshot", type=Path, metavar="MANIFEST")
    parser.add_argument("--out-dir", type=Path, metavar="DIR")
    args = parser.parse_args(argv)
    if bool(args.snapshot) != bool(args.out_dir):
        parser.error("--snapshot and --out-dir must be used together")
    if not args.snapshot:
        c = GrafanaClient()
        print(json.dumps({"version": c.version(), "edition": c.edition(),
                          "namespace": c.namespace(),
                          "resource_api": c.has_resource_api()}, indent=2), file=sys.stdout)
        return
    try:
        snapshot(args.snapshot, args.out_dir)
    except SnapshotError as exc:
        parser.error(str(exc))
    except GrafanaError as exc:
        parser.error(f"Grafana read or ownership check failed (HTTP {exc.status})")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        parser.error("could not validate the plan, read Grafana resources or write the snapshot")


if __name__ == "__main__":
    main()
