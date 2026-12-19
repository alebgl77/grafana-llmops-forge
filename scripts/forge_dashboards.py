"""Forge : generation + déploiement de dashboards LLMOps sur Grafana.

Traduit 7 blueprints (finops, gateway, agents, adoption, inference, quality, governance)
dans le dialecte de télémétrie détecté par discover.py, compose les expressions
de coût à partir du registre de modèles, déploie (API legacy, fallback resource),
et provisionne les alertes SLO. Schéma classique v41 = compatible OSS/Cloud/
Enterprise, Grafana 9 → 13+. Python stdlib uniquement.

Usage :
    python3 forge_dashboards.py --capability capability_map.json --blueprints auto --deploy --with-alerts
    python3 forge_dashboards.py --selftest
"""

from __future__ import annotations

import argparse
import copy
import html
import json
import math
import os
import re
import stat
import sys
import tempfile
import unicodedata
from datetime import date, datetime, timezone
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from discover import EVALUATOR_LABELS, otel_usage_profile  # noqa: E402
from grafana_client import (GrafanaClient, GrafanaError, alert_logical_identity,
                            det_uid, prometheus_uid_matches, promql_metric_selector, promql_name,
                            promql_string, promql_string_content)  # noqa: E402
import pricing_sources  # noqa: E402
import export_state  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
BUNDLED_REGISTRY = os.path.join(HERE, "..", "references", "model_registry.json")
FOLDER_TITLE_DEFAULT = "AI Observability"
RATE = "$__rate_interval"

# --------------------------------------------------------------------------- #
#  Résolution des signaux : la capability map fait foi, pas la théorie.       #
# --------------------------------------------------------------------------- #

class Signals:
    """Résout les noms réels de métriques + labels pour un dialecte donné."""

    def __init__(self, dialect: str, entry: dict, ds_uid: str):
        self.dialect = dialect
        self.ds_uid = ds_uid
        self.names = entry.get("metric_names", [])
        self.model_label = entry.get("model_label")
        self.provider_label = entry.get("provider_label")
        self.token_type_label = entry.get("token_type_label") or "gen_ai_token_type"
        self.models_seen = entry.get("models_seen", [])
        if (not isinstance(self.models_seen, list)
                or not all(isinstance(m, str) and m for m in self.models_seen)
                or len(self.models_seen) != len(set(self.models_seen))):
            raise ValueError(f"{ds_uid}/{dialect}: models_seen must contain distinct nonempty names. "
                             "Re-run discovery to avoid double counting.")
        self.providers_seen = entry.get("providers_seen", [])
        self.discovery_coverage = entry.get("discovery_coverage")
        self.label_bindings = entry.get("label_bindings")
        self.score_bindings = entry.get("score_bindings")
        self.gaps = []
        if dialect == "evals" and (self.model_label in EVALUATOR_LABELS or
                any(not self.score_scope(metric)[0] for metric in self.score_bindings or {})):
            self.gaps.append(
                f"[{ds_uid}/evals] Check model, evaluator and rubric version. No pooled quality "
                "threshold for missing model bindings or mixed scores. Review existing alerts separately.")
        if dialect == "litellm" and self.label_bindings is None and entry.get("group_labels"):
            self.gaps.append(
                f"[{ds_uid}/litellm] Legacy group labels are inferred. "
                "Run discovery again to verify team attribution on the spend counter.")
        self.groups = entry.get("group_labels", [])
        self.group_label, self.group_card = self.group_for(None)

    def group_for(self, metric):
        """Prefer team identity within the series actually being aggregated."""
        groups = (self.label_bindings.get(metric, {}).get("group_labels", [])
                  if self.label_bindings is not None and metric else self.groups)
        return self.preferred_group(groups)

    @staticmethod
    def preferred_group(groups):
        # A scrape job can cover several services on the same gateway.
        priority = {"team": 0, "team_alias": 1, "service_name": 2, "service.name": 2,
                    "service": 3, "app": 3}
        usable = (g for g in groups if 0 < g["cardinality"] <= CARDINALITY_LIMIT)
        group = min(usable, key=lambda g: (priority.get(g["label"], 4), g["cardinality"],
                                          g["label"]), default=None)
        return (group["label"], group["cardinality"]) if group else (None, 0)

    def score_scope(self, metric):
        """Return the model dimension, whether pooling is unsafe and a safe split."""
        if self.score_bindings is None:
            # Older discovery could label an evaluator as the model.
            if self.model_label in EVALUATOR_LABELS:
                return None, True, None
            return self.model_label, False, None
        binding = self.score_bindings.get(metric)
        if not binding or binding.get("model") in EVALUATOR_LABELS:
            return None, True, None
        dimensions = binding["evaluators"]
        versions = binding.get("rubric_versions", [])
        if len(dimensions) > 1 or len(versions) > 1 or any(v["cardinality"] != 1 for v in versions):
            return None, True, None
        if dimensions and dimensions[0]["cardinality"] > 1:
            group = dimensions[0]
            return None, True, group["label"] if group["cardinality"] <= CARDINALITY_LIMIT else None
        return binding["model"], False, None

    @staticmethod
    def family(metric: str) -> str:
        for suffix in ("_bucket", "_count", "_sum", "_total", "_created"):
            if metric.endswith(suffix):
                return metric[:-len(suffix)]
        return metric

    def reject(self, role: str, candidates, reason="ambiguous metric families"):
        raise ValueError(
            f"Telemetry {reason}: datasource={self.ds_uid!r}, dialect={self.dialect!r}, "
            f"role={role!r}, candidates={sorted(set(candidates))!r}. "
            "Isolate the intended datasource/metric family and rediscover; "
            "--datasource selects a datasource, not a metric family within it.")

    def find(self, substr: str, suffix: str | None = None, aliases=()) -> str | None:
        """Recherche par sous-chaîne, insensible au séparateur : un nom conservé
        en UTF-8 (`gen_ai.client.operation.duration`) doit répondre aux mêmes
        clés que sa forme classique. On compare une forme normalisée mais on
        retourne toujours le nom RÉEL, seul interrogeable."""
        keys = [key.replace(".", "_") for key in (substr, *aliases)]
        cands = [n for n in self.names if any(key in n.replace(".", "_") for key in keys)]
        if suffix:
            cands = [n for n in cands if n.endswith(suffix)]
        if len({self.family(n) for n in cands}) > 1:
            self.reject("/".join(keys), cands)
        # Pick a member only AFTER proving that there is one logical family.
        order = ("", "_total", "_sum", "_count", "_bucket", "_created")
        return min(cands, key=lambda n: (order.index(n[len(self.family(n)):]), n)) if cands else None

    def hist_base(self, substr: str, *aliases) -> str | None:
        b = self.find(substr, "_bucket", aliases)
        return b[:-len("_bucket")] if b else None

    def counter(self, substr: str, *aliases) -> str | None:
        # Inspect the full family set before preferring the counter member.
        self.find(substr, aliases=aliases)
        return self.find(substr, "_total", aliases) or self.find(substr, aliases=aliases)

    def request_counter(self) -> str | None:
        # Classify whole LiteLLM families, not the shared requests_metric suffix:
        # remaining/failed/success request metrics describe different signals.
        role = re.compile(r"(?:^|_)litellm_(?:proxy_total_requests(?:_metric)?|requests_metric)$")
        names = self.names
        try:
            self.names = [n for n in names if role.search(self.family(n.replace(".", "_")))]
            return self.counter("proxy_total_requests", "requests_metric")
        finally:
            self.names = names

    def label(self, role: str, metric: str | None) -> str | None:
        if not metric:
            return None
        if self.label_bindings is not None:
            candidates = self.label_bindings.get(metric, {}).get(role, [])
            # Request and response models may legitimately coexist. Keep the
            # existing request-first contract; translation variants of that
            # same semantic attribute still require an unambiguous binding.
            tiers = {"model": (("gen_ai_request_model",), ("gen_ai_response_model",), ("gen_ai_model",)),
                     "provider": (("gen_ai_provider_name",), ("gen_ai_system",))}.get(role, ())
            for tier in tiers:
                preferred = [label for label in candidates if label.replace(".", "_") in tier]
                if preferred:
                    candidates = preferred
                    break
            if len(candidates) > 1:
                self.reject(f"{metric}:{role}", candidates, "ambiguous label bindings")
            if not candidates:
                gap = f"[{self.ds_uid}/{self.dialect}] {metric}: {role} label unknown; dependent panels/queries omitted."
                if gap not in self.gaps:
                    self.gaps.append(gap)
            return candidates[0] if candidates else None
        # Backward compatibility for maps predating per-metric discovery.
        if role in ("model", "provider"):
            return getattr(self, role + "_label")
        dotted = "." in metric or any("." in label for label in (
            self.model_label, self.provider_label, self.token_type_label) if label)
        if role == "token_type":
            return "gen_ai.token.type" if dotted and self.token_type_label == "gen_ai_token_type" else self.token_type_label
        return {"operation": "gen_ai.operation.name" if dotted else "gen_ai_operation_name",
                "error": "error.type" if dotted else "error_type",
                "tool": "gen_ai.tool.name" if dotted else "gen_ai_tool_name",
                "agent": "gen_ai.agent.name" if dotted else "gen_ai_agent_name"}.get(role)


def _esc(v: str) -> str:
    return promql_string_content(v)


RE2_META = set(r".+*?()[]{}|\\^$")
Q1, B1, B2 = chr(34), chr(123), chr(125)


def msel(metric: str, sel: str = "") -> str:
    """Rend `metric{...}` ou, pour un nom UTF-8 (points conservés par
    translation_strategy: NoTranslation), la forme `{"metric",...}`, un nom
    pointé nu fait renvoyer 400 par Prometheus. Vérifié sur instance réelle."""
    return promql_metric_selector(metric, sel)


def qlbl(label: str | None) -> str:
    """Nom de label utilisable dans by()/matcher : quoté s'il n'est pas legacy."""
    return promql_name(label) if label else ""


def _rx(s: str) -> str:
    r"""Échappe une valeur pour une regex RE2 placée dans un littéral PromQL.

    Deux couches empilées : la chaîne entre guillemets consomme un niveau
    d'échappement avant que RE2 ne voie la regex. D'où le doublement. Et la
    valeur vient d'un label applicatif : un guillemet non échappé permettrait
    de sortir du sélecteur et d'injecter du PromQL arbitraire dans un panneau.
    """
    out = []
    for c in s:
        if c in RE2_META:
            out.append("\\" + c)
        else:
            out.append(c)
    return promql_string_content("".join(out))


def _md(s: str) -> str:
    """Neutralise ce qui casserait un tableau markdown de panneau texte."""
    return s.replace("|", "\\|").replace("`", "'").replace("\n", " ")


INVENTORY_MAX_BYTES = 1024 * 1024
INVENTORY_MAX_DEPLOYMENTS = 500
INVENTORY_FIELDS = {
    "deployment_id": 128, "datasource_uid": 128, "model": 256,
    "serving_provider": 128, "endpoint_host": 253, "processing_region": 128,
    "storage_region": 128, "evidence_ref": 512, "evidence_date": 10,
}
INVENTORY_REQUIRED = {"deployment_id", "datasource_uid", "model"}
PROVIDER_ORIGIN_NOTE = ("Registry provider region describes provider origin; it does not "
                        "establish processing or storage locations.")


def _capability_datasource_uids(cap: dict, prometheus_only: bool = False) -> set:
    kinds = cap.get("datasources", {})
    lists = [kinds.get("prometheus", [])] if prometheus_only else kinds.values()
    return set(cap.get("signals", {})) | {
        item["uid"] for items in lists for item in items
        if isinstance(item, dict) and isinstance(item.get("uid"), str)}


def _inventory_object(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def validate_deployment_inventory(inventory: object, cap: dict) -> dict:
    """Strict, bounded declarations only; neither network nor location inference."""
    if (not isinstance(inventory, dict) or set(inventory) != {"schema_version", "deployments"}
            or type(inventory.get("schema_version")) is not int or inventory["schema_version"] != 1):
        raise ValueError("expected only schema_version=1 and deployments")
    records = inventory["deployments"]
    if not isinstance(records, list) or len(records) > INVENTORY_MAX_DEPLOYMENTS:
        raise ValueError(f"deployments must be a list of at most {INVENTORY_MAX_DEPLOYMENTS} records")
    known_ds, identifiers = _capability_datasource_uids(cap), set()
    for index, record in enumerate(records):
        where = f"deployments[{index}]"
        if (not isinstance(record, dict) or not INVENTORY_REQUIRED <= set(record)
                or set(record) - set(INVENTORY_FIELDS)):
            raise ValueError(f"{where}: missing required fields or unknown fields")
        for key, value in record.items():
            if (not isinstance(value, str) or not value.strip() or len(value) > INVENTORY_FIELDS[key]
                    or any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in value)):
                raise ValueError(f"{where}.{key}: expected non-empty single-line text, "
                                 f"max {INVENTORY_FIELDS[key]} characters, without control characters")
        if record["deployment_id"] in identifiers:
            raise ValueError(f"{where}.deployment_id: duplicate identifier")
        identifiers.add(record["deployment_id"])
        if record["datasource_uid"] not in known_ds:
            raise ValueError(f"{where}.datasource_uid: absent from the complete capability map")
        if "endpoint_host" in record:
            host = record["endpoint_host"]
            labels = host.removesuffix(".").split(".")
            if (any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                    for label in labels) or all(label.isdigit() for label in labels)):
                raise ValueError(f"{where}.endpoint_host: expected a DNS hostname (local names allowed), "
                                 "without URL, IP address, credentials, port, path or query")
        if "evidence_date" in record:
            value = record["evidence_date"]
            try:
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                    raise ValueError
                date.fromisoformat(value)
            except ValueError:
                raise ValueError(f"{where}.evidence_date: expected a valid ISO YYYY-MM-DD date") from None
    return copy.deepcopy(inventory)


def load_deployment_inventory(path: str | None, cap: dict) -> dict | None:
    if path is None:
        return None
    # Reject network/device syntax lexically, before stat/open can initiate I/O.
    normalized = path.replace("\\", "/")
    if (not normalized or normalized.startswith(("//", "/??/"))
            or ":" in re.sub(r"^[A-Za-z]:/", "", normalized)
            or any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in normalized)
            or any(re.fullmatch(r"(?i:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])",
                                part.rstrip(" .").split(".")[0]) for part in normalized.split("/"))):
        raise ValueError("expected a local file path; UNC, device, URI and alternate-stream paths are forbidden")
    try:
        before = os.lstat(path)
        if (not stat.S_ISREG(before.st_mode) or
                getattr(before, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValueError("expected a local regular JSON file, without symbolic links or reparse points")
        if before.st_size > INVENTORY_MAX_BYTES:
            raise ValueError(f"inventory exceeds {INVENTORY_MAX_BYTES} bytes")
        with open(path, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("expected a local regular JSON file")
            raw = stream.read(INVENTORY_MAX_BYTES + 1)
        if len(raw) > INVENTORY_MAX_BYTES:
            raise ValueError(f"inventory exceeds {INVENTORY_MAX_BYTES} bytes")
        inventory = json.loads(raw.decode("utf-8"), object_pairs_hook=_inventory_object)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("cannot read a valid UTF-8 JSON inventory file") from None
    return validate_deployment_inventory(inventory, cap)


def _inventory_text(value: str) -> str:
    """HTML text inside code cells; Markdown/link syntax is never interpreted."""
    return html.escape(value, quote=True).replace("|", "&#124;").replace("\r", "&#13;").replace("\n", "&#10;")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


class Q:
    """Fabrique de requêtes canoniques par dialecte. None = signal indisponible."""

    def __init__(self, sig: Signals):
        self.s = sig
        d = sig.dialect
        if d == "otel_genai":
            self.dur = sig.hist_base("operation_duration")
            self.token_format, counters, gaps = otel_usage_profile(sig.names)
            sig.gaps.extend(f"[{sig.ds_uid}/otel_genai] {gap}" for gap in gaps)
            # Only legacy histograms can feed the legacy price calculation.
            # Never complete a missing direction with a different instrument.
            self.tok = None if counters else sig.hist_base("token_usage")
            self.usage_counters = {}
            for direction in ("input", "output"):
                candidates = counters.get(direction, [])
                if len(candidates) > 1:
                    sig.reject(f"inference {direction} counters", candidates)
                if candidates:
                    self.usage_counters[direction] = candidates[0]
            self.ttft = sig.hist_base("time_to_first_token")
            self.tpot = sig.hist_base("time_per_output_token")
            client_metrics = [m for m in (self.dur, self.tok, *self.usage_counters.values()) if m]
            namespaces = {m.replace(".", "_").split("gen_ai_", 1)[0] for m in client_metrics}
            if len(namespaces) > 1:
                sig.reject("client duration/token usage", client_metrics, "incompatible namespaces")
            count = self.dur + "_count" if self.dur else None
            bucket = self.dur + "_bucket" if self.dur else None
            tokens = self.tok + "_sum" if self.tok else None
            self.operation_label = sig.label("operation", count)
            self.hist_operation_label = sig.label("operation", bucket)
            self.error_label = sig.label("error", count)
            self.tool_label = sig.label("tool", count)
            self.agent_label = sig.label("agent", tokens)
            self.usage_agents = {}
            if sig.label_bindings is not None:
                self.usage_agents = {d: sig.label("agent", metric)
                                     for d, metric in self.usage_counters.items()}
                usage = [tokens] if tokens else list(self.usage_counters.values())
                for role in ("model", "provider"):
                    bindings = {m: sig.label(role, m) for m in (count, bucket, *usage) if m}
                    if len({label for label in bindings.values() if label is not None}) > 1:
                        sig.reject(role, [f"{m}: {v!r}" for m, v in bindings.items()],
                                   "incompatible per-metric labels")
                    # Unknown is not a conflicting label. Disable the shared
                    # dimension instead of guessing it for another metric.
                    setattr(sig, role + "_label", None if None in bindings.values()
                            else next(iter(bindings.values()), None))
                groups_by_metric = [sig.label_bindings.get(m, {}).get("group_labels", [])
                                    for m in (count, *usage) if m]
                common = set.intersection(*(set(g["label"] for g in groups)
                                            for groups in groups_by_metric)) if groups_by_metric else set()
                groups = [{"label": label, "cardinality": max(
                    g["cardinality"] for items in groups_by_metric for g in items if g["label"] == label)}
                    for label in common]
                sig.group_label, sig.group_card = sig.preferred_group(groups)
            elif counters:
                # Old capability maps never bound these counters individually.
                # Show their totals without inheriting labels from other metrics.
                sig.model_label = sig.provider_label = sig.group_label = None
                sig.group_card = 0
            sig.token_type_label = sig.label("token_type", tokens)
        elif d == "litellm":
            self.dur = sig.hist_base("request_total_latency", "llm_api_latency")
            self.spend = sig.counter("spend")
            self.req = sig.request_counter()
            sig.group_label, sig.group_card = sig.group_for(self.req)
            self.spend_group, _ = sig.group_for(self.spend)
            self.fail = sig.counter("proxy_failed_requests", "api_failed_requests")
            self.tok_in = sig.counter("input_tokens")
            self.tok_out = sig.counter("output_tokens")
            self.remaining_req = sig.find("remaining_requests")
            bucket = self.dur + "_bucket" if self.dur else None
            self.latency_model = sig.label("model", bucket)
            self.input_model = sig.label("model", self.tok_in)
            self.output_model = sig.label("model", self.tok_out)
            self.quota_provider = sig.label("provider", self.remaining_req)
            sig.model_label = sig.label("model", self.req or bucket)
            sig.provider_label = sig.label("provider", self.req)
        elif d == "vllm":
            self.ttft = sig.hist_base("time_to_first_token_seconds")
            self.tpot = sig.hist_base("time_per_output_token_seconds")
            self.e2e = sig.hist_base("e2e_request_latency_seconds")
            self.running = sig.find("num_requests_running")
            self.waiting = sig.find("num_requests_waiting")
            self.preempt = sig.counter("num_preemptions")
            self.kv = sig.find("gpu_cache_usage_perc") or sig.find("kv_cache_usage")
            self.tok_prompt = sig.counter("prompt_tokens")
            self.tok_gen = sig.counter("generation_tokens")
        elif d == "tgi":
            self.dur = sig.hist_base("request_inference_duration", "request_duration")
            self.tpot = sig.hist_base("request_mean_time_per_token_duration")
            self.queue = sig.find("queue_size")
        elif d in ("gpu_dcgm", "gpu_smi"):
            self.gpu_util = sig.find("GPU_UTIL") or sig.find("utilization")
            self.vram = sig.find("FB_USED") or sig.find("memory_used")
            self.power = sig.find("POWER_USAGE") or sig.find("power")

    # -- primitives --------------------------------------------------------
    def by(self, label: str | None) -> str:
        return f" by({qlbl(label)})" if label else ""

    def pXX(self, base: str, q: float, sel: str = "", by: str | None = None,
            w: str = RATE) -> str:
        grp = f"le,{qlbl(by)}" if by else "le"
        return (f"histogram_quantile({q}, sum by({grp})"
                f"(rate({msel(base + '_bucket', sel)}[{w}])))")

    def req_rate(self, by: str | None = None, sel: str = "", w: str = RATE) -> str | None:
        d = self.s.dialect
        if d in ("otel_genai", "tgi") and getattr(self, "dur", None):
            if d == "otel_genai" and self.dur + "_count" not in self.s.names:
                return None
            return f"sum{self.by(by)}(rate({msel(self.dur + chr(95) + 'count', sel)}[{w}]))"
        if d == "litellm" and getattr(self, "req", None):
            return f"sum{self.by(by)}(rate({msel(self.req, sel)}[{w}]))"
        if d == "vllm" and getattr(self, "e2e", None):
            return f"sum{self.by(by)}(rate({msel(self.e2e + chr(95) + 'count', sel)}[{w}]))"
        return None

    def err_rate(self, by: str | None = None, w: str = RATE) -> str | None:
        d = self.s.dialect
        if d == "otel_genai" and self.dur and self.error_label and self.dur + "_count" in self.s.names:
            selector = "{" + qlbl(self.error_label) + '!=""}'
            return f"sum{self.by(by)}(rate({msel(self.dur + '_count', selector)}[{w}]))"
        if d == "litellm" and getattr(self, "fail", None):
            return f"sum{self.by(by)}(rate({msel(self.fail)}[{w}]))"
        return None

    def error_ratio(self, w: str = RATE) -> str | None:
        e, r = self.err_rate(w=w), self.req_rate(w=w)
        if e and r:
            return f"({e}) / clamp_min({r}, 1e-9)"
        return None

    def tokens_rate(self, direction: str, by: str | None = None, sel_extra: str = "",
                    w: str = RATE) -> str | None:
        d = self.s.dialect
        if d == "otel_genai" and self.usage_counters:
            metric = self.usage_counters.get(direction)
            if not metric:
                return None
            sel = f"{{{sel_extra.lstrip(',')}}}" if sel_extra else ""
            return f"sum{self.by(by)}(rate({msel(metric, sel)}[{w}]))"
        if d == "otel_genai" and self.tok and self.s.token_type_label:
            sel = f'{{{qlbl(self.s.token_type_label)}={promql_string(direction)}{sel_extra}}}'
            return f"sum{self.by(by)}(rate({msel(self.tok + chr(95) + 'sum', sel)}[{w}]))"
        if d == "litellm":
            m = self.tok_in if direction == "input" else self.tok_out
            if m:
                sel = f"{{{sel_extra.lstrip(',')}}}" if sel_extra else ""
                return f"sum{self.by(by)}(rate({msel(m, sel)}[{w}]))"
        if d == "vllm":
            m = self.tok_prompt if direction == "input" else self.tok_gen
            if m:
                return f"sum{self.by(by)}(rate({msel(m)}[{w}]))"
        return None


# --------------------------------------------------------------------------- #
#  Registre de modèles → expressions de coût                                  #
# --------------------------------------------------------------------------- #

def load_registry(path_override: str | None = None,
                  local_path: str | None = None) -> dict:
    # An explicit contract price list must never fall back to public prices.
    paths = ([path_override] if path_override is not None else
             [local_path or "model_registry.local.json", BUNDLED_REGISTRY])
    for path in dict.fromkeys(paths):
        if path is None:
            continue
        try:
            with open(path, encoding="utf-8") as f:
                return pricing_sources.validate_registry(json.load(f))
        except FileNotFoundError:
            if path_override is not None:
                raise
    return {"_meta": {"verified_at": "unknown"}, "models": []}


def match_models(models_seen: list, registry: dict) -> tuple[list, list]:
    """Associe les modèles observés aux entrées du registre. → (matched, unmatched).

    IDs/alias normalisés exacts, puis suffixe daté valide et délimité
    (ex. claude-opus-4-8-20260115). Aucune correspondance par sous-chaîne.
    """
    matched, unmatched = [], []
    for seen in models_seen:
        _, best, status = pricing_sources.resolve_registry_model(
            seen, registry.get("models", []))
        if (status == "matched" and best
                and any(best.get(k) is not None for k in pricing_sources.STANDARD_PRICE_KEYS)):
            matched.append({"seen": seen, "reg": best})
        else:
            unmatched.append(seen)
    return matched, unmatched


COST_RECORDED = "llm:cost_usd_per_second"
PRICE_IN, PRICE_OUT = "llm:price_input_usd_per_token", "llm:price_output_usd_per_token"
COST_INCOMPLETE = "llm:forge_cost:incomplete"
INLINE_MODEL_CAP = 40


def _preserved_models(sig: Signals) -> bool:
    info = sig.discovery_coverage
    counts = {"metric_names": len(sig.names), "models_seen": len(sig.models_seen),
              "providers_seen": len(sig.providers_seen)}
    return (isinstance(info, dict) and info.get("scope") == "backend_returned_values"
            and info.get("local_truncation") is False and info.get("counts") == counts
            and all(type(n) is int for n in info["counts"].values())
            and info.get("backend_completeness") == "unknown")


def _incomplete_rules(sig: Signals, matched: list, unmatched: list) -> bool:
    # The inline expression size limit has no bearing on recorded coverage.
    return (not _preserved_models(sig) or not matched or bool(unmatched)
            or any(item["reg"].get(k) is None for item in matched
                   for k in pricing_sources.STANDARD_PRICE_KEYS))


def _recorded_budget_gap(queries: dict, registry: dict) -> str | None:
    """Keep Forge subtotals ineligible, without repricing a standalone external total."""
    names = {name for q in queries.values() for name in q.s.names}
    if COST_INCOMPLETE in names:
        # Discovery can return old series too. Never silently choose the newest set.
        return ("An incomplete Forge rule set was observed. Verify both prices for every "
                "model, replace incomplete rules and rediscover without stale markers.")
    components = {COST_RECORDED + ":input", COST_RECORDED + ":output"}
    prices = {PRICE_IN, PRICE_OUT}
    if not (names & components and names & prices):
        return None
    # Older Forge rules have no marker. Only check the selected datasource.
    otel = queries.get("otel_genai")
    if (not prices <= names or not otel or not otel.tok
            or not otel.s.token_type_label or not otel.s.model_label):
        return "Cannot verify the Forge price join. Check both price series and OTel token bindings."
    if _incomplete_rules(otel.s, *match_models(otel.s.models_seen, registry)):
        return "Incomplete model or price coverage for the Forge rules. Refresh prices, rules and discovery."
    recorded = queries.get("recorded")
    if recorded and (recorded.s.model_label or recorded.s.discovery_coverage is not None):
        if recorded.s.model_label != otel.s.model_label:
            return "The recorded and OTel model labels do not match. Check the recording rule target."
        if not set(otel.s.models_seen).issubset(recorded.s.models_seen):
            return "OTel models are missing from the recorded scope. Regenerate the rules and rediscover."
    return None


def _duration_milliseconds(value: str) -> int:
    """Parse only positive, ordered Prometheus duration literals (no macros)."""
    pattern = (r"(?:([0-9]+)y)?(?:([0-9]+)w)?(?:([0-9]+)d)?(?:([0-9]+)h)?"
               r"(?:([0-9]+)m)?(?:([0-9]+)s)?(?:([0-9]+)ms)?")
    match = re.fullmatch(pattern, value) if isinstance(value, str) and len(value) <= 64 else None
    if not match:
        raise ValueError("expected a positive Prometheus duration, e.g. 1m or 1h30m")
    units = (31536000000, 604800000, 86400000, 3600000, 60000, 1000, 1)
    milliseconds = sum(int(n or 0) * unit for n, unit in zip(match.groups(), units))
    if not 0 < milliseconds <= 9223372036854:
        raise ValueError("Prometheus duration must be positive and within its int64 limit")
    return milliseconds


def _seconds_literal(milliseconds: int) -> str:
    seconds, remainder = divmod(milliseconds, 1000)
    return (f"{seconds}.{remainder:03d}".rstrip("0") if remainder else str(seconds))


def _recorded_cost_total_expr(selector: str, window: str, interval: str) -> str:
    """Estimate USD from a USD/s gauge, requiring every aggregate grid point.

    Sum models BEFORE temporal averaging: a model born halfway through the
    range must not have its own average extrapolated over the whole range.
    The grid is at least 1m, or the installed recording cadence if slower.
    last_over_time bounds freshness to one grid cell, avoiding Prometheus's
    implicit 5m lookback across gaps. Counts use the SAME aligned subquery
    grid, including its boundary points; averaging then multiplying seconds
    avoids a one-sample overcharge on a constant rate.

    This is a sampled estimate, not a billing ledger. Complete aggregate
    coverage does not establish per-model completeness. A shorter window or
    any missing aggregate cell yields no result, never a synthetic zero.
    """
    cadence_ms = _duration_milliseconds(interval)
    step = interval if cadence_ms >= 60000 else "1m"
    step_seconds = _seconds_literal(max(cadence_ms, 60000))
    seconds = ("$__range_s" if window == "$__range"
               else _seconds_literal(_duration_milliseconds(window)))
    samples = f"(sum(last_over_time({selector}[{step}])))[{window}:{step}]"
    expected = f"count_over_time((vector(1))[{window}:{step}])"
    return (f"(avg_over_time({samples}) * {seconds}) "
            f"and (count_over_time({samples}) == {expected}) "
            f"and (vector({seconds}) >= {step_seconds})")


def cost_rate_expr(q: Q, matched: list, region: str | None = None,
                   window: str = RATE, agg: str = "rate",
                   recorded: bool = False, recorded_interval: str = "1m") -> str | None:
    """Coût USD/s. Trois voies, par ordre de préférence :

    1. recording rules `llm:cost_usd_per_second` (requête plus courte, travail
       dépendant des séries et de la fenêtre interrogées) ;
    2. spend natif de la passerelle LiteLLM (USD déjà agrégé) ;
    3. on-the-fly composition depuis le registre (bootstrap ; coûteux au-delà
       de ~15 modèles, d'où la voie 1).
    """
    if recorded:
        sel = f'{{region={promql_string(region)}}}' if region else ""
        if agg == "increase":  # intégrer un taux enregistré sur la période
            return _recorded_cost_total_expr(COST_RECORDED + sel, window, recorded_interval)
        return f"sum({COST_RECORDED}{sel})"
    if q.s.dialect == "litellm" and getattr(q, "spend", None):
        if region:
            return None  # la ventilation régionale passe par la voie otel/registre
        return f"sum({agg}({msel(q.spend)}[{window}]))"
    if q.s.dialect != "otel_genai" or not q.tok or not q.s.model_label or not q.s.token_type_label:
        return None
    if len(matched) > INLINE_MODEL_CAP:
        return None  # la couche FinancialSource explique le refus; jamais les 40 premiers
    terms, available = [], []
    for it in matched:
        if region and it["reg"].get("region") != region:
            continue
        m, lbl = it["reg"], promql_string(it["seen"])
        for direction, price in (("input", m.get("input_per_mtok")),
                                 ("output", m.get("output_per_mtok"))):
            if price is None:
                continue
            sel = (f'{{{qlbl(q.s.token_type_label)}={promql_string(direction)},'
                   f'{qlbl(q.s.model_label)}={lbl}}}')
            measured = f'sum({agg}({msel(q.tok + "_sum", sel)}[{window}]))'
            available.append(measured)
            terms.append(f'({measured} or vector(0)) * {price / 1e6:.9g}')
    # Fill missing sides only while at least one priced side is calculable.
    # A complete collection gap must remain absent, including for budget alerts.
    return ("((" + " + ".join(terms) + ") and (" + " or ".join(available) + "))"
            if terms else None)


RULES_HEADER = """# Generated by grafana-llmops-forge: LLM cost recording rules.
# Price registry verified {verified}.
# Standard input/output prices only. Cache discounts and long-context tiers are not applied.
#
# ONE GROUP, deliberately: rules inside a group evaluate sequentially, so the
# price series exist before the cost rule joins them. Two groups evaluate
# concurrently with staggered starts and the cost rule would emit nothing.
#
# Compatibility: this is the portable rule-file format, accepted by:
#   Prometheus            rule_files: [prometheus_rules_llmops.yml]
#   Thanos Ruler          --rule-file=prometheus_rules_llmops.yml
#   Grafana Mimir/Cortex  mimirtool rules load prometheus_rules_llmops.yml
#   VictoriaMetrics       vmalert -rule=prometheus_rules_llmops.yml
#   AWS AMP               aws amp create-rule-groups-namespace --data file://...
#   Grafana Cloud         mimirtool, same as Mimir
# On Kubernetes with the Prometheus Operator (kube-prometheus-stack) apply the
# PrometheusRule manifest emitted alongside this file instead.
#
# WINDOW: rate() uses [{window}]. Keep it at four times your scrape interval or
# more; at a 60s scrape, 5m gives five points, which is the practical floor.
# Regenerate with --rules-window if your scrape interval is longer.
# INTERVAL: the group evaluates every {interval}. Managed backends enforce
# minimums (AMP and Mimir reject sub-minute groups on default limits).
"""


def _rule_lines(ctx, indent: str, window: str) -> list:
    """Corps des règles, indenté pour un fichier plat ou pour un CRD."""
    q = ctx.primary
    if not q or not getattr(q, "tok", None) or not q.s.model_label or not q.s.token_type_label:
        return [], 0
    ml, tt = q.s.model_label, q.s.token_type_label
    ml_q = qlbl(ml)
    L, n = [], 0
    for it in ctx.matched:
        m, seen = it["reg"], it["seen"]
        for rec, key in ((PRICE_IN, "input_per_mtok"), (PRICE_OUT, "output_per_mtok")):
            if m.get(key) is None:
                continue
            field_sources = m.get("pricing_field_sources")
            field_source = (field_sources.get(key)
                            if isinstance(field_sources, dict) else None)
            provenance = field_source if isinstance(field_source, dict) else m
            labels = {
                ml: seen,
                "region": m.get("region", "?"),
                "vendor": m.get("vendor", "?"),
                "pricing_source_kind": provenance.get(
                    "pricing_source_kind", "unknown"),
                "price_estimate": "true" if provenance.get("estimate") else "false",
            }
            if isinstance(provenance.get("pricing_source_url"), str):
                labels["pricing_source_url"] = provenance["pricing_source_url"]
            if isinstance(provenance.get("attribution"), str):
                labels["pricing_attribution"] = provenance["attribution"]
            lab = json.dumps(labels, ensure_ascii=False)
            L += [f"{indent}- record: {rec}", f"{indent}  expr: {m[key] / 1e6:.12g}",
                  f"{indent}  labels: {lab}"]
            n += 1
    if not n:
        return [], 0
    if _incomplete_rules(q.s, ctx.matched, ctx.unmatched):
        # A constant marker survives a name-only capability export. Keep the
        # existing numeric series available for dashboards and integrations.
        L += [f"{indent}# Subtotal only. This marker prevents a global budget on rediscovery.",
              f"{indent}- record: {COST_INCOMPLETE}", f"{indent}  expr: vector(1)"]

    def side(direction):
        sel = B1 + qlbl(tt) + "=" + promql_string(direction) + B2
        price = PRICE_IN if direction == "input" else PRICE_OUT
        # Source region/vendor may describe deployments. Aggregate them away
        # before attaching provider-origin labels from the unique model price.
        return [f"{indent}    sum by({ml_q}) (",
                f"{indent}      rate({msel(q.tok + '_sum', sel)}[{window}])",
                f"{indent}    ) * on({ml_q}) "
                f"group_left(region, vendor, pricing_source_kind, price_estimate, "
                f"pricing_source_url, pricing_attribution) {price}"]

    L += [f"{indent}- record: {COST_RECORDED}:input", f"{indent}  expr: |"] + side("input")
    L += [f"{indent}- record: {COST_RECORDED}:output", f"{indent}  expr: |"] + side("output")
    # somme tolérante aux séries manquantes : `X or Y * 0` fabrique un zéro
    # portant les labels de Y quand X n'existe pas pour ce modèle.
    L += [f"{indent}- record: {COST_RECORDED}", f"{indent}  expr: |",
          f"{indent}    ({COST_RECORDED}:input or {COST_RECORDED}:output * 0)",
          f"{indent}    + ({COST_RECORDED}:output or {COST_RECORDED}:input * 0)"]
    return L, n


def emit_recording_rules(ctx, path: str, window: str = "5m",
                         interval: str = "1m") -> tuple[str, int]:
    """Écrit le fichier de règles portable ET le manifeste PrometheusRule.

    Le format plat couvre Prometheus, Thanos, Mimir, VictoriaMetrics et les
    offres managées. Kubernetes sous Prometheus Operator attend un CRD : c'est
    la majorité des déploiements d'entreprise, et le même contenu ne s'y
    applique pas tel quel.
    """
    q = ctx.primary
    if not q or q.s.dialect != "otel_genai" or not q.tok or not q.s.model_label or not q.s.token_type_label:
        return "", 0
    body, n = _rule_lines(ctx, "      ", window)
    if not n:
        return "", 0
    head = RULES_HEADER.format(verified=ctx.verified, window=window, interval=interval)
    flat = (head + "groups:\n"
            + f"  - name: llmops-forge-cost\n    interval: {interval}\n    rules:\n"
            + "\n".join(body) + "\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write(flat)

    crd_body, _ = _rule_lines(ctx, "          ", window)
    crd = ("# Generated by grafana-llmops-forge: Kubernetes Prometheus Operator.\n"
           "# kubectl apply -f prometheusrule_llmops.yaml\n"
           "# The labels below must match your Prometheus ruleSelector; on\n"
           "# kube-prometheus-stack that is usually `release: <helm release name>`.\n"
           "apiVersion: monitoring.coreos.com/v1\n"
           "kind: PrometheusRule\n"
           "metadata:\n"
           "  name: llmops-forge-cost\n"
           "  labels:\n"
           "    app.kubernetes.io/name: grafana-llmops-forge\n"
           "    app.kubernetes.io/component: recording-rules\n"
           "    prometheus: kube-prometheus\n"
           "    role: alert-rules\n"
           "spec:\n"
           "  groups:\n"
           f"    - name: llmops-forge-cost\n      interval: {interval}\n      rules:\n"
           + "\n".join(crd_body) + "\n")
    crd_path = os.path.join(os.path.dirname(path) or ".", "prometheusrule_llmops.yaml")
    with open(crd_path, "w", encoding="utf-8") as f:
        f.write(crd)
    return flat, n


# --------------------------------------------------------------------------- #
#  Fabrique de panels / dashboards (schéma classique v41)                     #
# --------------------------------------------------------------------------- #

class Board:
    def __init__(self, uid: str, title: str, description: str, tags: list):
        self.d = {"uid": uid, "title": title, "description": description,
                  "tags": ["llmops-forge"] + tags, "timezone": "", "editable": True,
                  "schemaVersion": 41, "version": 0, "refresh": "1m",
                  "time": {"from": "now-24h", "to": "now"},
                  "templating": {"list": []}, "annotations": {"list": []},
                  "panels": []}
        self._id = 0
        self._x, self._y, self._rowh = 0, 0, 0

    def _place(self, w: int, h: int) -> dict:
        if self._x + w > 24:
            self.row_break()
        pos = {"x": self._x, "y": self._y, "w": w, "h": h}
        self._x += w
        self._rowh = max(self._rowh, h)
        return pos

    def row_break(self):
        """Expand sparse rows after signal selection, preserving relative widths."""
        if not self._x:
            return
        if self._x < 24:
            # Scale shared edges, not widths. Rounding then leaves no gaps.
            for panel in reversed(self.d["panels"]):
                pos = panel["gridPos"]
                if pos["y"] != self._y:
                    break
                left = pos["x"] * 24 // self._x
                right = (pos["x"] + pos["w"]) * 24 // self._x
                pos.update(x=left, w=right - left)
        self._x, self._y = 0, self._y + self._rowh
        self._rowh = 0

    def move_intro_to_end(self, count: int):
        """Move complete reference rows below operational panels without changing IDs."""
        self.row_break()
        panels = self.d["panels"]
        if not 0 < count < len(panels):
            return
        intro, live = panels[:count], panels[count:]
        height = live[0]["gridPos"]["y"]
        for panel in live:
            panel["gridPos"]["y"] -= height
        for panel in intro:
            panel["gridPos"]["y"] += self._y - height
        self.d["panels"] = live + intro

    def add_model_variable(self, q: Q, locale_table=None):
        if q.s.dialect not in ("otel_genai", "litellm") or not q.s.model_label:
            return
        # Histogram base names are not queryable series. Prefer the request
        # counter, then use an observed histogram member for latency-only maps.
        metric = getattr(q, "req", None)
        if not metric and q.dur:
            metric = next((q.dur + suffix for suffix in ("_count", "_bucket")
                           if q.dur + suffix in q.s.names), None)
        if not metric:
            return
        metric = msel(metric)
        label = "Model (requests and latency)"
        self.d["templating"]["list"].append({
            "name": "model", "label": (locale_table or {}).get(label, label), "type": "query",
            "description": ("Filters request rate, requests by model and latency where available. "
                            "Availability, TTFT, errors and provider panels include all models."),
            "datasource": {"type": "prometheus", "uid": q.s.ds_uid},
            "query": {"query": f"label_values({metric}, {qlbl(q.s.model_label)})",
                      "refId": "V"},
            "includeAll": True, "multi": True, "refresh": 2,
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]}})

    def model_sel(self, q: Q) -> str:
        if any(v["name"] == "model" for v in self.d["templating"]["list"]):
            return f'{{{qlbl(q.s.model_label)}=~"$model"}}'
        return ""

    def panel(self, ptype: str, title: str, w: int, h: int, ds_uid: str | None,
              targets: list | None = None, unit: str | None = None,
              description: str = "", options: dict | None = None,
              overrides: dict | None = None, dstype: str | None = None) -> dict:
        self._id += 1
        p = {"id": self._id, "type": ptype, "title": title,
             "gridPos": self._place(w, h), "description": description,
             "fieldConfig": {"defaults": {}, "overrides": []},
             "options": options or {}, "targets": targets or []}
        if ds_uid:
            dstype = dstype or ("loki" if ptype == "logs" else
                                "tempo" if ptype == "traces" else "prometheus")
            p["datasource"] = {"type": dstype, "uid": ds_uid}
        if unit:
            p["fieldConfig"]["defaults"]["unit"] = unit
        if overrides:
            p["fieldConfig"]["defaults"].update(overrides)
        if ptype == "stat":
            p["options"].setdefault("reduceOptions",
                                    {"calcs": ["lastNotNull"], "fields": "", "values": False})
            has_history = any(t.get("range") for t in p["targets"])
            p["options"].setdefault("graphMode", "area" if has_history else "none")
            p["options"].setdefault("colorMode", "none")
        if ptype == "timeseries":
            p["fieldConfig"]["defaults"].setdefault(
                "custom", {"fillOpacity": 12, "lineWidth": 1, "showPoints": "never"})
        self.d["panels"].append(p)
        return p

    def ts(self, title, ds, exprs, w=12, h=8, unit=None, stacked=False, desc="",
           exemplar=False, trace_link=None, dstype=None, topk=0):
        if topk:
            exprs = [((f"topk({topk}, {e[0]})" if e[0] else None), e[1]) for e in exprs]
        targets = [{"refId": chr(65 + i), "expr": e[0], "legendFormat": e[1],
                    "range": True, "instant": False,
                    **({"exemplar": True} if exemplar else {})}
                   for i, e in enumerate(exprs) if e[0]]
        if not targets:
            return None
        p = self.panel("timeseries", title, w, h, ds, targets, unit, desc,
                       dstype=dstype)
        p["maxDataPoints"] = 500   # borne le coût de requête sur les longues plages
        # Compare values at one instant without listing unbounded dimensions.
        if topk or (len(targets) > 1 and all("{{" not in t["legendFormat"] for t in targets)):
            p["options"]["tooltip"] = {"mode": "multi", "sort": "desc"}
        if trace_link:
            p["links"] = [trace_link]
        if stacked:
            p["fieldConfig"]["defaults"]["custom"]["stacking"] = {"mode": "normal"}
            p["fieldConfig"]["defaults"]["custom"]["fillOpacity"] = 55
        return p

    def stat(self, title, ds, expr, w=6, h=5, unit="short", desc="", instant=True):
        if not expr:
            return None
        t = [{"refId": "A", "expr": expr, "instant": instant, "range": not instant}]
        return self.panel("stat", title, w, h, ds, t, unit, desc)

    def table(self, title, ds, expr, w=12, h=9, unit="short", desc=""):
        if not expr:
            return None
        t = [{"refId": "A", "expr": expr, "instant": True, "range": False,
              "format": "table"}]
        return self.panel("table", title, w, h, ds, t, unit, desc)

    def text(self, title, markdown, w=24, h=8):
        return self.panel("text", title, w, h, None,
                          options={"mode": "markdown", "content": markdown})

    def traces(self, title, tempo_uid, traceql, w=24, h=10, desc=""):
        t = [{"refId": "A", "queryType": "traceql", "query": traceql, "limit": 20}]
        return self.panel("traces", title, w, h, tempo_uid, t, description=desc)

    def alertlist(self, title, w=12, h=9):
        return self.panel("alertlist", title, w, h, None,
                          options={"maxItems": 20, "sortOrder": 1,
                                   "stateFilter": {"firing": True, "pending": True,
                                                   "noData": False, "normal": False,
                                                   "error": True}})


# --------------------------------------------------------------------------- #
#  Contexte de generation                                                     #
# --------------------------------------------------------------------------- #

def tempo_link(tempo_uid: str | None, traceql: str, title: str = "Voir les traces",
               major: int = 12) -> dict | None:
    """Lien de panel vers Explore/Tempo. Format `panes` (Grafana >= 10)."""
    if not tempo_uid or major < 10:
        return None
    import urllib.parse
    panes = json.dumps({"a": {"datasource": tempo_uid,
                              "queries": [{"refId": "A", "datasource":
                                           {"type": "tempo", "uid": tempo_uid},
                                           "queryType": "traceql", "query": traceql}],
                              "range": {"from": "now-1h", "to": "now"}}},
                       separators=(",", ":"))
    return {"title": title, "targetBlank": True,
            "url": "/explore?schemaVersion=1&panes="
                   + urllib.parse.quote(panes, safe="")}


CARDINALITY_LIMIT = 300   # au-delà, un group-by fabrique plus de séries que de sens


def filter_capability_datasource(cap: dict, selector: str | None = None) -> dict:
    """Return an independent map, resolving a UID first or a unique Prometheus name."""
    filtered = copy.deepcopy(cap)
    if selector is None:
        return filtered
    proms = cap.get("datasources", {}).get("prometheus", [])
    matches = prometheus_uid_matches(proms, selector, cap.get("signals", {}))
    if len(matches) != 1:
        uids = {d["uid"] for d in proms if d.get("uid")} | set(cap.get("signals", {}))
        reason = "is ambiguous" if matches else "does not match a Prometheus datasource"
        raise ValueError(f"--datasource {selector!r} {reason}; select a UID "
                         f"from {sorted(uids)} or re-run discovery with --datasource.")
    uid = next(iter(matches))
    filtered["signals"] = {key: value for key, value in filtered.get("signals", {}).items()
                           if key == uid}
    filtered.setdefault("datasources", {})["prometheus"] = [
        d for d in filtered.get("datasources", {}).get("prometheus", []) if d.get("uid") == uid]
    return filtered


class FinancialSource:
    """A single financial scope; registry pricing is only provenance for inline costs."""
    def __init__(self, mode: str, q: Q, operational: Q | None, registry: dict,
                 recorded_gap: str | None = None):
        self.mode, self.q, self.operational = mode, q, operational
        self.ds_uid = q.s.ds_uid
        self.provenance = "estimate" if mode == "inline" else mode
        self.matched, self.unmatched = (match_models(q.s.models_seen, registry)
                                        if mode == "inline" else ([], []))
        self.third_party_prices = [item for item in self.matched
                                   if item["reg"].get("pricing_source_kind") == "artificial_analysis"]
        self.partially_priced = [item["seen"] for item in self.matched
                                 if any(item["reg"].get(k) is None for k in pricing_sources.STANDARD_PRICE_KEYS)]
        self.is_subtotal = bool(recorded_gap) or (
            mode == "inline" and bool(self.unmatched or self.partially_priced))
        self.coverage = self._coverage(recorded_gap)

    def _coverage(self, recorded_gap: str | None = None) -> dict:
        if self.mode != "inline":
            return {"status": "recorded_subtotal" if recorded_gap else f"{self.mode}_upstream_unverified",
                    "registry_applicable": False,
                    "models_seen": None, "priced_models": None, "partially_priced_models": None,
                    "unpriced_models": None, "backend_completeness": "unknown",
                    "budget_eligible": recorded_gap is None, "budget_omission_reason": recorded_gap}
        preserved = _preserved_models(self.q.s)
        reason = None
        if len(self.matched) > INLINE_MODEL_CAP:
            status = "inline_limit_exceeded"
            reason = (f"{len(self.matched)} models have usable prices; the inline limit is "
                      f"{INLINE_MODEL_CAP}. No monetary subtotal is calculated. Re-run forge "
                      f"with --datasource {self.ds_uid!r}, load the generated "
                      "prometheus_rules_llmops.yml into that backend, then re-run discover and forge.")
        elif not self.matched:
            status = "unpriced"
            reason = "No usable model prices; add prices to model_registry.local.json and re-run forge."
        elif self.is_subtotal:
            status = "partial_prices"
            reason = ("Known prices cover only part of the listed usage; a subtotal cannot "
                      "monitor the full budget. Add missing input/output prices and re-run forge.")
        elif not preserved:
            status = "discovery_unknown"
            reason = ("Discovery coverage metadata is missing or inconsistent; the estimate "
                      "is limited to listed models. Re-run discover, then forge, before enabling the budget.")
        else:
            status = "all_returned_models_priced"
        if reason and not preserved and status != "discovery_unknown":
            reason += " Discovery metadata is also unknown; re-run discover before enabling the budget."
        return {"status": status, "registry_applicable": True,
                "models_seen": len(self.q.s.models_seen),
                "priced_models": len(self.matched) - len(self.partially_priced),
                "partially_priced_models": len(self.partially_priced),
                "unpriced_models": len(self.unmatched), "inline_limit": INLINE_MODEL_CAP,
                "discovery_scope": "backend_returned_values" if preserved else "listed_models",
                "local_preservation": "not_truncated" if preserved else "unknown",
                "backend_completeness": "unknown", "budget_eligible": reason is None,
                "budget_omission_reason": reason}

    def coverage_note(self) -> str:
        coverage = self.coverage
        if coverage["status"] == "recorded_subtotal":
            return "Recorded subtotal. Budget omitted: " + coverage["budget_omission_reason"]
        if self.mode != "inline":
            return (f"Coverage: {coverage['status']}; registry coverage is not applicable. "
                    "Upstream completeness is unverified.")
        note = (f"Coverage: {coverage['status']}. Listed models: {coverage['models_seen']}; "
                f"fully priced: {coverage['priced_models']}; partially priced: "
                f"{coverage['partially_priced_models']}; unpriced: {coverage['unpriced_models']}. "
                f"Local discovery preservation: {coverage['local_preservation']}. "
                "The scope is limited to listed/backend-returned values; backend completeness is unknown. "
                "Standard input/output prices only. Cache discounts and long-context tiers are not applied.")
        if coverage["budget_omission_reason"]:
            note += " Budget omitted: " + coverage["budget_omission_reason"]
        return note

    def expr(self, *, region=None, window=RATE, agg="rate", interval="1m"):
        return cost_rate_expr(self.q, self.matched, region=region, window=window,
                              agg=agg, recorded=self.mode == "recorded",
                              recorded_interval=interval)


def _operational_query(candidates, diagnostic=None) -> Q | None:
    """Keep both sides of each SLO on one source, preferring usable counters."""
    def rank(q):
        requests = bool(q.req_rate())
        errors = bool(q.err_rate())
        latency = bool(q.dur or getattr(q, "ttft", None))
        return (requests, errors, latency, q.s.dialect == "otel_genai")

    ranked = [(rank(q), q) for q in candidates if q and (q.req_rate() or q.err_rate() or q.dur
              or getattr(q, "ttft", None) or getattr(q, "remaining_req", None))]
    best = max((key for key, _ in ranked), default=None)
    ties = {q.s.ds_uid: q for key, q in ranked if key == best}
    selected = next(iter(ties.values())) if len(ties) == 1 else None
    if diagnostic is not None:
        dialect = next(iter(ties.values())).s.dialect if ties else None
        if selected:
            signals = [name for name, present in zip(("requests", "errors", "latency"), best) if present]
            reason = "Best available traffic signals: " + (", ".join(signals) or "quota")
            status = "selected"
        elif ties:
            reason = (f"Ambiguous {dialect} traffic sources {sorted(ties)}. "
                      "Select --datasource to generate traffic panels and alerts.")
            status = "ambiguous"
        else:
            reason, status = "No usable traffic signals.", "unavailable"
        diagnostic.update(status=status, datasource_uid=selected.s.ds_uid if selected else None,
                          dialect=dialect, candidates=sorted(ties), reason=reason)
    return selected


class Ctx:
    def __init__(self, cap: dict, registry: dict, cost_mode: str = "auto",
                 deployment_inventory: dict | None = None, deployment_datasource_filter: bool = False):
        self.cap = cap
        self.registry = registry
        self.locale_table = {}
        self.deployment_inventory = deployment_inventory
        self.deployment_datasource_filter = deployment_datasource_filter
        inventory_uids = _capability_datasource_uids(cap, deployment_datasource_filter)
        self.deployments = [copy.deepcopy(record) for record in
                            (deployment_inventory or {}).get("deployments", [])
                            if record["datasource_uid"] in inventory_uids]
        self.q: dict[str, Q] = {}
        self.by_datasource: dict[str, dict[str, Q]] = {}
        self.telemetry_gaps = []
        for ds_uid, sigs in cap.get("signals", {}).items():
            self.by_datasource[ds_uid] = {}
            for dialect, entry in sigs.items():
                query = Q(Signals(dialect, entry, ds_uid))
                self.telemetry_gaps.extend(query.s.gaps)
                if dialect == "otel_genai" and query.s.label_bindings is None:
                    scope = ("counter breakdowns omitted" if query.usage_counters
                             else "semantic labels are inferred")
                    self.telemetry_gaps.append(
                        f"[{ds_uid}/{dialect}] legacy capability map: {scope}; "
                        "rediscover to verify per-metric bindings.")
                if query.s.group_card > CARDINALITY_LIMIT:
                    query.s.group_label = None
                self.by_datasource[ds_uid][dialect] = query
                key = dialect
                if key not in self.q:  # première datasource porteuse du dialecte
                    self.q[key] = query
        dss = cap.get("datasources", {})
        self.loki = (dss.get("loki") or [None])[0]
        self.tempo = ((dss.get("tempo") or [{}])[0] or {}).get("uid")
        self.major = int(cap.get("instance", {}).get("major") or 12)
        self.frameworks = ["eu-ai-act", "iso-42001", "nist-rmf"]
        self.rules_interval = "1m"
        self.exemplars = any(m.get("exemplars") for m in dss.get("prometheus", []))
        raw_org = cap.get("org_id", cap.get("instance", {}).get("org_id"))
        self.org_id = int(raw_org) if raw_org is not None else None
        self.uid_scope = None
        # A gen_ai_evaluation_* series can match the OTel dialect without
        # carrying traffic. Keep pricing and operational selection independent.
        candidates = [queries[name] for queries in self.by_datasource.values()
                      for name in ("otel_genai", "litellm") if name in queries]
        usage_sources = [q for q in candidates if q.s.dialect == "otel_genai" and q.usage_counters]
        self.inference_usage = usage_sources[0] if len(usage_sources) == 1 else None
        if len(usage_sources) > 1:
            self.telemetry_gaps.append(
                "Multiple OTel inference counter sources. Select --datasource to show token throughput.")
        self.operational_source = {}
        self.operational = _operational_query(candidates, self.operational_source)
        self.ambiguous_traffic = self.operational_source["status"] == "ambiguous"
        if self.ambiguous_traffic:
            self.telemetry_gaps.append(self.operational_source["reason"])
        priced = next((q for q in candidates if q.s.dialect == "otel_genai"
                       and q.tok and q.s.model_label and q.s.token_type_label), None)
        self.primary = priced or self.operational
        if self.primary is None and not self.ambiguous_traffic:
            self.primary = self.q.get("otel_genai") or self.q.get("litellm")
        seen = self.primary.s.models_seen if self.primary else []
        self.matched, self.unmatched = match_models(seen, registry)
        self.verified = registry.get("_meta", {}).get("verified_at", "?")
        self.third_party_prices = [item for item in self.matched
                                   if item["reg"].get("pricing_source_kind")
                                   == "artificial_analysis"]
        self.cost_mode = cost_mode
        self.cost_source: FinancialSource | None = None
        self.financial_status = "unavailable"
        self.financial_error = None
        self.financial_candidates = []
        self._resolve_financial_source()
        self.recorded = bool(self.cost_source and self.cost_source.mode == "recorded")

    def deployment_model_status(self, record: dict) -> str:
        observed = any(record["model"] in entry.get("models_seen", []) for entry in
                       self.cap.get("signals", {}).get(record["datasource_uid"], {}).values())
        return "observed_in_capability_map" if observed else "not_observed_in_capability_map"

    def deployment_manifest(self) -> dict:
        total = len((self.deployment_inventory or {}).get("deployments", []))
        declared = {field: sum(field in record for record in self.deployments)
                    for field in ("processing_region", "storage_region", "evidence_ref", "evidence_date")}
        return {"schema_version": 1, "provided": self.deployment_inventory is not None,
                "scope": "selected_datasource" if self.deployment_datasource_filter else "complete_capability_map",
                "records_loaded": total, "records_in_scope": len(self.deployments),
                "records_excluded_by_scope": total - len(self.deployments),
                "declared_datasource_uids_in_scope": sorted({r["datasource_uid"] for r in self.deployments}),
                "location_status": "declarations_present" if declared["processing_region"] or declared["storage_region"] else "unknown",
                "fields": {field: {"declared": count, "unknown": len(self.deployments) - count}
                           for field, count in declared.items()},
                "records_with_observed_model": sum(self.deployment_model_status(r) == "observed_in_capability_map"
                                                   for r in self.deployments),
                "independent_checks": "not_performed"}

    def _resolve_financial_source(self):
        levels = {"recorded": [], "native": [], "inline": []}
        for ds_uid, queries in self.by_datasource.items():
            otel, lite = queries.get("otel_genai"), queries.get("litellm")
            if any(COST_RECORDED in query.s.names for query in queries.values()):
                recorded = Q(Signals("recorded", {"metric_names": [COST_RECORDED]}, ds_uid))
                operational = _operational_query([otel, lite]) or otel or lite
                levels["recorded"].append((recorded, operational))
            if lite and lite.spend:
                levels["native"].append((lite, lite))
            if otel and otel.tok and otel.s.model_label and otel.s.token_type_label:
                levels["inline"].append((otel, otel))
        modes = (["recorded"] if self.cost_mode == "recorded" else
                 ["native", "inline"] if self.cost_mode == "inline" else
                 ["recorded", "native", "inline"])
        for mode in modes:
            candidates = levels[mode]
            if not candidates:
                continue
            self.financial_candidates = sorted(q.s.ds_uid for q, _ in candidates)
            if len(candidates) > 1:
                self.financial_status = "ambiguous"
                self.financial_error = (
                    f"Ambiguous {mode} financial sources: {self.financial_candidates}. "
                    "Pass --datasource <UID|unique name> to forge or re-run discovery "
                    "with --datasource; costs from different datasources are not combined.")
                return
            q, operational = candidates[0]
            gap = (_recorded_budget_gap(self.by_datasource[q.s.ds_uid], self.registry)
                   if mode == "recorded" else None)
            self.cost_source = FinancialSource(mode, q, operational, self.registry, gap)
            self.financial_status = "selected"
            return
        if self.cost_mode == "recorded":
            self.financial_error = (
                f"--cost-mode recorded requires the exact total metric {COST_RECORDED}. "
                "Only component metrics (:input/:output) are insufficient. Re-run "
                "discovery after installing the rules, optionally with --datasource.")

    def require_financial_source(self) -> FinancialSource | None:
        if self.financial_error:
            raise ValueError(self.financial_error)
        return self.cost_source

    def financial_manifest(self) -> dict:
        source = self.cost_source
        return {"status": self.financial_status, "requested_mode": self.cost_mode,
                "mode": source.mode if source else None,
                "datasource_uid": source.ds_uid if source else None,
                "provenance": source.provenance if source else None,
                "coverage": source.coverage if source else None,
                "availability": "not_checked", "candidates": self.financial_candidates,
                "message": self.financial_error}

    def pricing_models(self) -> list:
        """Prices remain useful for OTel rules even when FinOps selects native spend."""
        models = (list(self.primary.s.models_seen)
                  if self.primary and self.primary.s.dialect == "otel_genai" and self.primary.tok else [])
        if self.cost_source and self.cost_source.mode == "inline":
            models.extend(self.cost_source.q.s.models_seen)
        return list(dict.fromkeys(models))

    def gpu(self) -> Q | None:
        return self.q.get("gpu_dcgm") or self.q.get("gpu_smi")


# --------------------------------------------------------------------------- #
#  Blueprints                                                                 #
# --------------------------------------------------------------------------- #

def bp_finops(ctx: Ctx) -> Board | None:
    source = ctx.require_financial_source()
    if not source:
        return None
    q = source.operational or source.q
    third_party_note = (" Third-party estimates: Artificial Analysis median "
                        "multi-provider pricing; attribution: Artificial Analysis."
                        if source.third_party_prices else "")
    provenance_note = {
        "inline": f"Registry estimate, prices verified {ctx.verified} (USD per 1M tokens).",
        "native": "Native gateway spend; this is not an audited invoice.",
        "recorded": ("Recorded subtotal; full cost coverage is not established." if source.is_subtotal
                     else "Recorded total; upstream pricing provenance is not verified here."),
    }[source.mode]
    b = Board(det_uid("ai-executive-finops", scope=ctx.uid_scope), "AI · Executive FinOps & Cost",
              f"Multi-provider LLM cost. Financial source selected: mode={source.mode}, "
              f"datasource UID={source.ds_uid}; live availability not checked. {provenance_note} "
              f"{source.coverage_note()} "
              f"Generated by grafana-llmops-forge.{third_party_note}", ["finops"])
    ds = source.ds_uid
    R = source.mode == "recorded"
    spend_range = source.expr(window="$__range", agg="increase", interval=ctx.rules_interval)
    spend_rate = source.expr()
    inline = source.mode == "inline"
    range_title = ("Subtotal (priced usage, selected range)" if source.is_subtotal else
                   "Estimated spend (listed models, selected range)" if inline else
                   "Spend (selected range)")
    rate_title = ("Subtotal rate per day (priced usage)" if source.is_subtotal else
                  "Estimated spend rate per day (listed models)" if inline else "Spend rate per day")
    ratio_title = ("Priced subtotal per observed request" if source.is_subtotal else
                   "Estimated cost per request (listed models)" if inline else "Average cost per request")
    money_note = ("Only usage with known input/output prices is included; missing prices "
                  "make this a subtotal, not overall spend." if source.is_subtotal else
                  "Estimate for listed models only; backend completeness is unknown.")
    if R and source.is_subtotal:
        money_note = "Recorded subtotal only. Coverage of the full workload is not established."
    caveat = money_note if inline or source.is_subtotal else ""
    recorded_amount = "subtotal" if source.is_subtotal else "total"
    b.stat(range_title, ds, spend_range, 6, 5, "currencyUSD",
            (f"Estimated {recorded_amount}: aggregate USD/s sampled on a grid of at least 1m "
            f"(configured recording cadence {ctx.rules_interval}) × range seconds. "
            "--rules-interval must match the installed rules. Changes within a grid "
            "cell and time-range boundaries are approximate. Missing aggregate "
            "cells or a range shorter than the grid return No data; coverage does "
            "not prove that every model reported."
             if R else money_note + " No calculable priced token series means unknown cost, not zero."
             if inline else "Total over the dashboard's time range."))
    b.stat(rate_title, ds,
           f"({spend_rate}) * 86400" if spend_rate else None, 6, 5, "currencyUSD",
           "Projection: instantaneous rate × 86400." + (" " + caveat if caveat else ""))
    rr = q.req_rate()
    ratio_panel = b.stat(ratio_title, ds,
                         f"({spend_rate}) / ({rr} > 0)" if spend_rate and rr else None,
                         6, 5, "currencyUSD", (caveat + " " if caveat else "") +
                         "No data when the request rate is zero or missing.")
    if ratio_panel:
        # Per-request amounts can be far below one cent.
        ratio_panel["fieldConfig"]["defaults"]["decimals"] = 6
    tok_out = q.tokens_rate("output")
    if not rr:
        b.text("Cost per request unavailable",
               f"No request rate on `{_md(ds)}`. Only requests from this datasource count.",
               6 if tok_out else 12, 5)
    b.stat("Generated tokens/s", ds, tok_out, 6, 5, "short")
    b.row_break()
    regions = [("eu", "🇪🇺 EU providers"), ("us", "🇺🇸 US providers"),
               ("asia", "🌏 Asia providers")]
    region_exprs = [(source.expr(region=r), lbl)
                    for r, lbl in regions]
    region_available = any(e for e, _ in region_exprs)
    spend_group = q.spend_group if source.mode == "native" and q.spend else None
    input_model = getattr(q, "input_model", q.s.model_label)
    output_model = getattr(q, "output_model", q.s.model_label)
    input_expr = (q.tokens_rate("input", by=input_model)
                  if not spend_group and input_model else None)
    if region_available:
        region_title = ("Priced subtotal by provider origin (USD/s)" if source.is_subtotal else
                        "Estimated spend by provider origin (USD/s)" if inline else
                        "Spend by provider origin (USD/s)")
        b.ts(region_title, ds, region_exprs, 12, 8,
             "currencyUSD", stacked=True,
             desc=PROVIDER_ORIGIN_NOTE
             + (" " + caveat if caveat else ""))
    if spend_group:
        template = "Spend by {label} (USD/s)"
        title = ("Spend by team (USD/s)" if spend_group == "team" else
                 ctx.locale_table.get(template, template).format(label=spend_group))
        b.ts(title, ds,
             [(f"sum by({qlbl(spend_group)})(rate({msel(q.spend)}[{RATE}]))",
               "{{" + spend_group + "}}")], 12, 8, "currencyUSD", stacked=True,
             topk=12)
    elif input_expr:
        title = ("Input tokens by model/s" if getattr(q, "usage_counters", None)
                 else "Input tokens by model (cost proxy)")
        b.ts(title, ds,
             [(input_expr, "{{" + input_model + "}}")], 12, 8,
             "short", stacked=True)
    b.row_break()
    if output_model:
        output_expr = q.tokens_rate("output", by=output_model)
        top = (f"topk(10, sum by({qlbl(output_model)})"
               f"(increase({msel(q.tok + chr(95) + 'sum')}[$__range])))" if q.s.dialect == "otel_genai" and q.tok
               else None)
        if output_expr:
            b.ts("Output tokens by model/s", ds,
                 [(output_expr, "{{" + output_model + "}}")], 12, 8,
                 "short", stacked=True)
        if top:
            b.table("Top models (tokens, range)", ds, top, 12, 8)
    b.row_break()
    if inline or source.is_subtotal:
        b.text("Financial coverage", source.coverage_note(), 24, 6)
    missing_prices = source.unmatched + source.partially_priced
    if missing_prices:
        b.text("Models missing from the price registry",
               "Prices are missing or incomplete for these listed models. Usage without "
               "known input/output prices is excluded from any estimate.\n\n"
               + "\n".join(f"- `{_md(m)}`" for m in missing_prices[:20])
               + f"\n\nShowing {min(20, len(missing_prices))} of {len(missing_prices)} models; "
               f"{max(0, len(missing_prices) - 20)} not displayed. "
               "Add missing prices to `model_registry.local.json` and re-run forge.",
               24, min(16, 5 + len(missing_prices)))
    if source.third_party_prices:
        b.text("Third-party pricing estimates",
               "Some cost estimates use **median multi-provider pricing** from "
               "[Artificial Analysis](https://artificialanalysis.ai/). They are "
               "marked `estimate=true`; official provider pricing remains the "
               "priority. Attribution: Artificial Analysis.", 24, 5)
    return b


def bp_gateway(ctx: Ctx) -> Board | None:
    q = ctx.operational
    if not q:
        return None
    b = Board(det_uid("ai-gateway-operations", scope=ctx.uid_scope), "AI · Gateway Operations",
              "Latency, errors and throughput of LLM traffic (SRE). Generated by grafana-llmops-forge.",
              ["gateway", "sre"])
    ds = q.s.ds_uid
    b.add_model_variable(q, ctx.locale_table)
    sel = b.model_sel(q)
    latency_sel = sel if getattr(q, "latency_model", q.s.model_label) == q.s.model_label else ""
    ratio = q.error_ratio()
    b.stat("Availability (1 − error ratio)", ds,
           f"1 - ({ratio})" if ratio else None, 6, 5, "percentunit")
    b.stat("Requests/s", ds, q.req_rate(sel=sel), 6, 5, "reqps")
    dur = getattr(q, "dur", None)
    b.stat("Latency p95", ds, q.pXX(dur, 0.95, latency_sel) if dur else None, 6, 5, "s")
    ttft = getattr(q, "ttft", None)
    b.stat("TTFT p95 (server)", ds, q.pXX(ttft, 0.95) if ttft else None, 6, 5, "s",
           "Time-to-first-token: the first sign of saturation.")
    b.row_break()
    if q.s.model_label:
        b.ts("Requests/s by model", ds,
             [(q.req_rate(by=q.s.model_label, sel=sel), "{{" + q.s.model_label + "}}")],
             12, 8, "reqps", stacked=True)
    if dur:
        b.ts("Latency p50 / p95 / p99", ds,
             [(q.pXX(dur, 0.50, latency_sel), "p50"), (q.pXX(dur, 0.95, latency_sel), "p95"),
              (q.pXX(dur, 0.99, latency_sel), "p99")], 12, 8, "s",
             exemplar=ctx.exemplars,
             trace_link=tempo_link(ctx.tempo, '{span.gen_ai.operation.name="chat"}',
                                   "Traces of slow requests", ctx.major),
             desc=("Clickable exemplars jump to the matching trace."
                   if ctx.exemplars else ""))
    b.row_break()
    if q.s.dialect == "otel_genai" and dur and q.error_label:
        b.ts("Errors/s by type", ds,
             [(q.err_rate(by=q.error_label), "{{" + q.error_label + "}}")], 12, 8, "short")
    elif q.err_rate():
        b.ts("Errors/s", ds, [(q.err_rate(), "errors")], 12, 8, "short")
    if q.s.dialect == "litellm" and q.remaining_req and q.quota_provider:
        provider = q.quota_provider
        b.ts("Remaining quota (min per provider)", ds,
             [(f"min by({qlbl(provider)})({msel(q.remaining_req)})",
               "{{" + provider + "}}")], 12, 8, "short",
             desc="Remaining provider rate limits: anticipate throttling.")
    elif q.s.provider_label:
        b.ts("Requests/s by provider", ds,
             [(q.req_rate(by=q.s.provider_label), "{{" + q.s.provider_label + "}}")],
             12, 8, "reqps", stacked=True)
    b.row_break()
    return b


def bp_agents(ctx: Ctx) -> Board | None:
    if ctx.ambiguous_traffic and ctx.operational_source["dialect"] == "otel_genai":
        return None
    usage = ctx.inference_usage
    q = usage if usage and usage.req_rate() and usage.operation_label else ctx.q.get("otel_genai")
    if not q or not q.req_rate() or not q.operation_label:
        return None
    b = Board(det_uid("ai-agents-rag", scope=ctx.uid_scope), "AI · Agents & RAG",
              "Agentic workflows: invocations, tools, tokens per agent, traces. "
              "Conventions OTel GenAI (gen_ai.operation.name). Generated by grafana-llmops-forge.",
              ["agents", "rag"])
    ds = q.s.ds_uid
    op = qlbl(q.operation_label)
    b.stat("Agent invocations/s", ds,
           f'sum(rate({msel(q.dur + "_count", "{" + op + chr(61) + chr(34) + "invoke_agent" + chr(34) + "}")}[{RATE}]))', 6, 5, "reqps")
    b.stat("Tool calls/s", ds,
           f'sum(rate({msel(q.dur + "_count", "{" + op + chr(61) + chr(34) + "execute_tool" + chr(34) + "}")}[{RATE}]))', 6, 5, "reqps")
    if q.hist_operation_label:
        b.stat("Agent duration p95", ds,
               q.pXX(q.dur, 0.95, f'{{{qlbl(q.hist_operation_label)}="invoke_agent"}}'), 6, 5, "s")
    if q.error_label:
        selector = f'{{{op}="execute_tool",{qlbl(q.error_label)}!=""}}'
        b.stat("Tool errors/s", ds,
               f'sum(rate({msel(q.dur + "_count", selector)}[{RATE}]))', 6, 5, "short")
    b.row_break()
    b.ts("GenAI operation mix", ds,
         [(f"sum by({op})(rate({msel(q.dur + '_count')}[{RATE}]))", "{{" + q.operation_label + "}}")],
         12, 8, "reqps", stacked=True,
         desc="chat / embeddings / invoke_agent / execute_tool…")
    if q.tool_label:
        b.ts("Calls per tool (execute_tool)", ds,
             [(f'sum by({qlbl(q.tool_label)})(rate({msel(q.dur + "_count", "{" + op + chr(61) + chr(34) + "execute_tool" + chr(34) + "}")}[{RATE}]))',
               "{{" + q.tool_label + "}}")], 12, 8, "reqps", stacked=True, topk=15,
             exemplar=ctx.exemplars,
             trace_link=tempo_link(ctx.tempo,
                                   '{span.gen_ai.operation.name="execute_tool"}',
                                   "Tool-call traces", ctx.major))
    b.row_break()
    if q.tok and q.agent_label:
        b.ts("Tokens per agent/s", ds,
             [(f"sum by({qlbl(q.agent_label)})(rate({msel(q.tok + '_sum')}[{RATE}]))",
               "{{" + q.agent_label + "}}")], 12, 8, "short", stacked=True, topk=12)
    if q is ctx.inference_usage:
        for direction, agent in q.usage_agents.items():
            if agent:
                title = "Input tokens per agent/s" if direction == "input" else "Output tokens per agent/s"
                b.ts(title, ds, [(q.tokens_rate(direction, by=agent), "{{" + agent + "}}")],
                     12, 8, "short", topk=12)
    if q.hist_operation_label:
        b.ts("Embeddings latency p95 (RAG pipeline)", ds,
             [(q.pXX(q.dur, 0.95, f'{{{qlbl(q.hist_operation_label)}="embeddings"}}'), "p95 embeddings")],
             12, 8, "s", exemplar=ctx.exemplars,
             trace_link=tempo_link(ctx.tempo, '{span.gen_ai.operation.name="embeddings"}',
                                   "Embedding traces", ctx.major))
    b.row_break()
    if ctx.tempo:
        b.traces("Latest agent traces (TraceQL)", ctx.tempo,
                 '{span.gen_ai.operation.name="invoke_agent"}',
                 desc="Click a trace to unfold the full workflow "
                      "(LLM → tools → responses).")
    return b


def _active_count(counter: str, label: str) -> str:
    metric = msel(counter, f'{{{qlbl(label)}!=""}}')
    return f"sum(sum by({qlbl(label)})(rate({metric}[1h])) > bool 0)"


def _new_adopters(counter: str, label: str) -> str:
    """Count entrants, including returns after inactivity, independently of churn."""
    group = qlbl(label)
    metric = msel(counter, f'{{{group}!=""}}')
    current = f"sum by({group})(increase({metric}[7d]))"
    previous = f"sum by({group})(increase({metric}[7d] offset 7d))"
    # Empty difference means zero only if both windows contain usable counters.
    return (f"(count(({current} > 0) unless ({previous} > 0)) or vector(0)) "
            f"and count({current}) and count({previous})")


def bp_adoption(ctx: Ctx) -> Board | None:
    if ctx.ambiguous_traffic:
        return None
    q = ctx.operational or ctx.q.get("otel_genai")
    if not q:
        return None
    b = Board(det_uid("ai-adoption", scope=ctx.uid_scope), "AI · Internal Adoption",
              "Who uses what: active teams and apps, model mix, new adopters. "
              "Generated by grafana-llmops-forge.", ["adoption"])
    ds, g = q.s.ds_uid, q.s.group_label
    rr_by_g = q.req_rate(by=g) if g else None
    base_cnt = None
    if q.s.dialect == "otel_genai" and q.req_rate():
        base_cnt = f"{q.dur}_count"
    elif q.s.dialect == "litellm" and getattr(q, "req", None):
        base_cnt = q.req
    if g and base_cnt:
        active = "Active entities ({label})"
        b.stat(ctx.locale_table.get(active, active).format(label=g), ds,
               _active_count(base_cnt, g), 6, 5, "short",
               "Only named entities with traffic in the last hour are counted.")
        b.stat("New adopters (7d)", ds, _new_adopters(base_cnt, g), 6, 5, "short",
               "Active now but not in the previous 7 days. Includes returning entities. "
               "Missing observations in either window yield no result.")
    if q.s.model_label and base_cnt:
        b.stat("Distinct models in use", ds, _active_count(base_cnt, q.s.model_label),
               6, 5, desc="Only models with traffic in the last hour are counted.")
    b.stat("Requests/s (total)", ds, q.req_rate(), 6, 5, "reqps")
    b.row_break()
    if q.s.model_label:
        b.ts("Request rate by model", ds,
             [(q.req_rate(by=q.s.model_label), "{{" + q.s.model_label + "}}")],
             12, 9, "reqps", stacked=True,
             desc="Compare request volume by model. Stacked values are rates, not percentages.")
    if rr_by_g:
        traffic = "Traffic by {label}"
        b.ts(ctx.locale_table.get(traffic, traffic).format(label=g), ds,
             [(rr_by_g, "{{" + g + "}}")], 12, 9,
             "reqps", stacked=True, topk=12,
             desc=(f"Top 12 of {q.s.group_card} values of {g}."
                   if q.s.group_card > 12 else ""))
    b.row_break()
    if g and q.s.dialect == "otel_genai" and q.tok:
        b.table("Top consumers (tokens, range)", ds,
                f"topk(15, sum by({qlbl(g)})(increase({msel(q.tok + chr(95) + 'sum')}[$__range])))", 24, 9)
    usage = ctx.inference_usage
    if usage:
        uid = usage.s.ds_uid
        note = ("OTel source {uid}. Verify the producer version and token units. Expected totals include input cache and output reasoning tokens. "
                "Only observed inference counters are shown. Missing values are unknown.")
        desc = ctx.locale_table.get(note, note).format(uid=html.escape(uid))
        if usage.token_format == "mixed":
            warning = "Legacy histograms are excluded. Check coverage during migration."
            desc += " " + ctx.locale_table.get(warning, warning)
        b.ts("Inference tokens/s", uid, [(usage.tokens_rate(d), d) for d in usage.usage_counters],
             24, 8, "short", desc=desc)
        label = usage.s.group_label or usage.s.model_label
        if label:
            for direction in usage.usage_counters:
                title = "Input tokens/s by {label}" if direction == "input" else "Output tokens/s by {label}"
                b.ts(ctx.locale_table.get(title, title).format(label=label), uid,
                     [(usage.tokens_rate(direction, by=label), "{{" + label + "}}")],
                     24 // len(usage.usage_counters), 8, "short", topk=12, desc=desc)
    return b


def bp_inference(ctx: Ctx) -> Board | None:
    qv = ctx.q.get("vllm") or ctx.q.get("tgi")
    gpu = ctx.gpu()
    if not qv and not gpu:
        return None
    b = Board(det_uid("ai-inference-selfhosted", scope=ctx.uid_scope), "AI · Self-hosted Inference",
              "Inference engines (vLLM/TGI) and GPUs. Monitor TTFT, TPOT, queue depth and KV cache. "
              "Generated by grafana-llmops-forge.", ["inference", "gpu"])
    if qv and qv.s.dialect == "vllm":
        ds, ml = qv.s.ds_uid, qv.s.model_label or "model_name"
        b.stat("TTFT p95", ds, qv.pXX(qv.ttft, 0.95) if qv.ttft else None, 6, 5, "s")
        b.stat("TPOT p95 (inter-token)", ds,
               qv.pXX(qv.tpot, 0.95) if qv.tpot else None, 6, 5, "s")
        b.stat("Queued requests", ds,
               f"sum({qv.waiting})" if qv.waiting else None, 6, 5)
        b.stat("KV cache (max)", ds, f"max({qv.kv})" if qv.kv else None, 6, 5,
               "percentunit", "≥ 0.90 means preemptions are imminent and latency degrades.")
        b.row_break()
        if qv.e2e:
            b.ts("End-to-end latency p50/p95/p99", ds,
                 [(qv.pXX(qv.e2e, 0.50, by=ml), "p50 {{" + ml + "}}"),
                  (qv.pXX(qv.e2e, 0.95, by=ml), "p95 {{" + ml + "}}"),
                  (qv.pXX(qv.e2e, 0.99, by=ml), "p99 {{" + ml + "}}")], 12, 8, "s")
        b.ts("Token throughput (prompt vs generation)", ds,
             [(qv.tokens_rate("input"), "prompt"),
              (qv.tokens_rate("output"), "generation")], 12, 8, "short")
        b.row_break()
        b.ts("Queue and running", ds,
             [(f"sum({qv.running})" if qv.running else None, "running"),
              (f"sum({qv.waiting})" if qv.waiting else None, "waiting")], 12, 8)
        b.ts("Preemptions/s (KV cache pressure)", ds,
             [(f"sum(rate({qv.preempt}[{RATE}]))" if qv.preempt else None,
               "preemptions")], 12, 8,
             desc="A preemption recomputes context: correct, but expensive. A "
                  "non-zero plateau under normal load means undersizing.")
    if qv and qv.s.dialect == "tgi":
        ds = qv.s.ds_uid
        b.ts("Inference latency p95 (TGI)", ds,
             [(qv.pXX(qv.dur, 0.95) if getattr(qv, "dur", None) else None, "p95")],
             12, 8, "s")
        b.ts("Queue (TGI)", ds,
             [(f"sum({qv.queue})" if getattr(qv, "queue", None) else None, "queue")],
             12, 8)
    if gpu:
        b.row_break()
        ds = gpu.s.ds_uid
        b.ts("GPU utilisation (%)", ds,
             [(f"avg by(gpu)({gpu.gpu_util})" if gpu.gpu_util else None,
               "GPU {{gpu}}")], 12, 8, "percent")
        b.ts("VRAM used", ds,
             [(f"sum by(gpu)({gpu.vram})" if gpu.vram else None, "GPU {{gpu}}")],
             12, 8, "decmbytes")
    b.row_break()
    api_refs = [m for m in ctx.registry.get("models", [])
                if m.get("input_per_mtok") is not None and m.get("output_per_mtok") is not None][:6]
    if api_refs:
        rows = "\n".join(f"| `{_md(m['id'])}` | {_md(m.get('region', '?').upper())} | "
                         f"{m['input_per_mtok']}$ | {m['output_per_mtok']}$ |"
                         for m in sorted(api_refs, key=lambda m: m['output_per_mtok']))
        b.text("Reference: API cost per 1M tokens (self-hosted benchmark)",
               "Compare your GPU cost per 1M generated tokens with the output column. "
               f"Prices in USD from the registry dated {ctx.verified}.\n\n"
               "| Model | Provider region (registry) | Input | Output |\n|---|---|---|---|\n" + rows
               + "\n\n" + PROVIDER_ORIGIN_NOTE,
               24, 5 + len(api_refs))
    return b


ISO_42001_MD = """### ISO/IEC 42001:2023: where these panels serve as evidence

Certification audits management-system clauses 4–10 plus every Annex A control
declared applicable in your Statement of Applicability (38 controls across nine
groups, A.2 to A.10). Most of those are satisfied by documents. A handful are
not: an auditor at Stage 2 wants to see the system **was actually monitored**,
and that is what this dashboard produces.

| Control | What the auditor asks for | Panel here |
|---|---|---|
| A.6.2.6: AI system operation and monitoring | Evidence that production systems are monitored continuously, not just documented | The whole board, plus the gateway and quality dashboards |
| A.6.2.8: AI system recording of event logs | Logs enabled at the declared lifecycle phases, retained, retrievable | Logging evidence panel; retention is a Loki config check |
| A.9: Use of AI systems | Responsible and intended use, human oversight | Adoption dashboard (who uses what) + override counters if instrumented |
| A.10: Third parties and suppliers | Which providers you depend on, and how that dependency is governed | Model inventory and the provider-origin split |
| Clause 9.1: Monitoring, measurement, analysis, evaluation | Defined metrics, measured, reviewed | Every panel; the review record is yours to keep |

Two cautions. Annex A numbering differs between secondary sources; confirm each
reference against your own copy of the standard before it enters a Statement of
Applicability. And a dashboard is evidence of monitoring, not of a management
system: clauses 4–10 remain organisational work no tool performs for you."""


NIST_RMF_MD = """### NIST AI RMF 1.0: which subcategories these signals feed

The framework (NIST AI 100-1) is voluntary and organises work into GOVERN, MAP,
MEASURE and MANAGE, about seventy subcategories in all. It is the de facto
reference for US programmes and crosswalks closely to ISO/IEC 42001. Runtime
telemetry speaks mostly to MEASURE and MANAGE.

| Subcategory | Outcome sought | Panel here |
|---|---|---|
| MEASURE 2.x: performance and trustworthiness evaluated | Systems evaluated on chosen metrics, regularly | Quality & Evaluations dashboard; gateway latency and error panels |
| MEASURE 3.x: mechanisms for tracking identified risks | Risks tracked over time, not assessed once | Trend panels across the whole suite |
| MEASURE 4.x: measurement efficacy reviewed | Feedback on whether the measurements still mean anything | Evaluation volume panel: flat-lined scores are stale scores |
| MANAGE 4.1: post-deployment monitoring | Monitoring, appeal and override, decommissioning, change management | This board plus the provisioned SLO alerts |
| MANAGE 2.x: maximise benefit, minimise negative impact | Documented treatment of residual risk | Cost and adoption boards inform the trade-offs |
| GOVERN 1.1: legal and regulatory requirements understood | Applicable obligations known and tracked | Regulatory timeline panel |
| GOVERN 6.1/6.2: third-party risk | Supply-chain and vendor dependency governed | Model inventory and provider-origin split |

For generative AI specifically, NIST AI 600-1 (the Generative AI Profile, July
2024) adds twelve risk categories mapped back to these four functions; the cost,
adoption and quality boards are the measurement layer several of them assume."""


# Le crosswalk est une donnée, pas un bloc de texte : n'afficher que les
# colonnes demandées, et ajouter un référentiel devient une clé de plus.
CROSSWALK_ROWS = [
    ("Logs exist continuously and are retained",
     {"eu-ai-act": "Art. 12 · Art. 26(6)", "iso-42001": "A.6.2.8",
      "nist-rmf": "MANAGE 4.1"}),
    ("Production systems are monitored",
     {"eu-ai-act": "Art. 72 post-market", "iso-42001": "A.6.2.6 · Cl. 9.1",
      "nist-rmf": "MEASURE 3.x · MANAGE 4.1"}),
    ("Inventory of models actually consumed",
     {"eu-ai-act": "Art. 26 · GPAI chain", "iso-42001": "A.10",
      "nist-rmf": "GOVERN 6.1 · MAP 4.1"}),
    ("Provider dependency and registry origin",
     {"eu-ai-act": "GPAI contractual terms", "iso-42001": "A.10",
      "nist-rmf": "GOVERN 6.2"}),
    ("Quality and drift measured",
     {"eu-ai-act": "Art. 15 accuracy/robustness", "iso-42001": "A.6.2.6",
      "nist-rmf": "MEASURE 2.x"}),
    ("Incidents detected and escalated",
     {"eu-ai-act": "Art. 73", "iso-42001": "A.8", "nist-rmf": "MANAGE 4.x"}),
    ("Who uses the systems, and how",
     {"eu-ai-act": "Art. 4 · Art. 26", "iso-42001": "A.9",
      "nist-rmf": "GOVERN 1.x"}),
]


def crosswalk_md(picked: list) -> str:
    """Table de correspondance restreinte aux référentiels demandés."""
    heads = [FRAMEWORKS[f][0] for f in picked]
    lines = [
        "### One signal, several frameworks",
        "",
        "Compliance regimes differ in vocabulary and in what they oblige. They",
        "agree almost entirely on what has to be observable. This is the same",
        "telemetry, read several ways; build the runtime layer once.",
        "",
        "| Observable signal | " + " | ".join(heads) + " |",
        "|---|" + "---|" * len(heads),
    ]
    for signal, refs in CROSSWALK_ROWS:
        lines.append(f"| {signal} | " + " | ".join(refs[f] for f in picked) + " |")
    lines += ["",
              "*Support for compliance evidence. Not a legal opinion, and not a "
              "certification.*"]
    return "\n".join(lines)




AI_ACT_TIMELINE_MD = """### AI Act milestones: checked 8 November 2026

| Date | Milestone | Scope |
|---|---|---|
| 2 February 2025 | Initial general provisions and prohibitions | Read with subsequent amendments |
| 2 August 2025 | GPAI obligations and governance | Relevant model providers |
| 2 August 2026 | Main transparency rules and enforcement for applicable provisions | Role and use-case dependent |
| 2 December 2026 | Article 50(2) transition deadline for certain existing systems; new prohibitions | Not a general postponement of all transparency obligations |
| 2 December 2027 | Annex III high-risk systems | Amended application date |
| 2 August 2028 | High-risk systems embedded in regulated products | Check sector-specific scope and exceptions |

The AI Omnibus entered into force on 27 July 2026. Sources:
[Commission timeline](https://digital-strategy.ec.europa.eu/en/policies/regulatory-framework-ai)
and [AI Act Service Desk](https://ai-act-service-desk.ec.europa.eu/en/ai-act/eu-ai-act-implementation-timeline).
Verify the applicable legal text before relying on these milestones.

These panels support review of observed telemetry. They do not establish a complete
inventory, configured log retention, effective oversight or legal compliance.
Retention requires a separate backend configuration and evidence check.
*Compliance evidence support; not legal advice or certification.*"""


FRAMEWORKS = {
    "eu-ai-act": ("EU AI Act", "Regulatory timeline", lambda: AI_ACT_TIMELINE_MD, 18),
    "iso-42001": ("ISO/IEC 42001", "ISO/IEC 42001 evidence map", lambda: ISO_42001_MD, 10),
    "nist-rmf": ("NIST AI RMF", "NIST AI RMF signal map", lambda: NIST_RMF_MD, 11),
}


def add_deployment_inventory_panel(board: Board, ctx: Ctx):
    """Render declarations as escaped HTML text; no Markdown parsing or data links."""
    translate = lambda text: ctx.locale_table.get(text, text)
    introduction = ("Processing and storage locations are unknown without deployment declarations. "
                    "Use --deployment-inventory with a local JSON file to supply declarations.")
    if ctx.deployment_inventory is not None:
        introduction = ("Deployment inventory supplied; only records in the selected scope are shown. "
                        "Missing processing or storage regions remain unknown.")
    disclaimer = ("Model presence only matches an exact model label in the capability map. "
                  "Endpoints, locations, evidence references and dates are declarations; "
                  "none are independently checked. Evidence is plain text and is never fetched.")
    content = "".join(f"<p>{_inventory_text(translate(text))}</p>"
                      for text in (introduction, PROVIDER_ORIGIN_NOTE, disclaimer))
    if ctx.deployments:
        headings = ("Deployment", "Datasource UID", "Model", "Model presence",
                    "Provider origin (registry)", "Serving provider (declared)",
                    "Endpoint host (declared)", "Processing region", "Storage region", "Evidence (declared)")
        content += "<table><thead><tr>" + "".join(
            f"<th>{_inventory_text(translate(heading))}</th>" for heading in headings) + "</tr></thead><tbody>"
        for record in ctx.deployments:
            _, model, status = pricing_sources.resolve_registry_model(record["model"], ctx.registry.get("models", []))
            origin = (str(model.get("region", "unknown")).upper() + " / " + str(model.get("vendor", "unknown"))
                      if model and status == "matched" else translate("unknown"))
            def location(field):
                return (record[field] + " (" + translate("declared") + ")"
                        if field in record else translate("unknown"))
            evidence = " / ".join(record[key] for key in ("evidence_ref", "evidence_date") if key in record)
            values = (record["deployment_id"], record["datasource_uid"], record["model"],
                      translate(ctx.deployment_model_status(record)), origin,
                      record.get("serving_provider", translate("unknown")),
                      record.get("endpoint_host", translate("unknown")),
                      location("processing_region"), location("storage_region"), evidence or translate("unknown"))
            content += "<tr>" + "".join(f"<td><code>{_inventory_text(value)}</code></td>" for value in values) + "</tr>"
        content += "</tbody></table>"
    else:
        content += "<p>" + _inventory_text(translate("No deployment declarations in this scope; locations remain unknown.")) + "</p>"
    board.panel("text", "Deployment locations (declarations)", 24, 12, None,
                description=PROVIDER_ORIGIN_NOTE, options={"mode": "html", "content": content})


def bp_governance(ctx: Ctx) -> Board:
    """Le même socle de preuves, lu selon un ou plusieurs référentiels.

    Les panneaux mesurés sont identiques quel que soit le cadre : c'est le même
    volume de logs qui atteste l'Art. 12, le contrôle A.6.2.8 et MANAGE 4.1.
    Seule la lecture change, et c'est elle qui décide si un DSI à Singapour ou
    à Chicago se reconnaît dans le tableau de bord.
    """
    picked = [f for f in ctx.frameworks if f in FRAMEWORKS] or ["eu-ai-act"]
    names = ", ".join(FRAMEWORKS[f][0] for f in picked)
    title = ("AI · Governance & EU AI Act" if picked == ["eu-ai-act"]
             else "AI · Governance & Compliance Evidence")
    b = Board(det_uid("ai-governance-eu-ai-act", scope=ctx.uid_scope), title,
              f"Observability evidence for {names}: logging, inventory, "
              "provider origin, declared deployment locations, incidents. Generated by grafana-llmops-forge, "
              "not legal advice.", ["governance"] + picked)
    if len(picked) > 1:
        b.text("One signal, several frameworks", crosswalk_md(picked),
               24, 5 + len(CROSSWALK_ROWS))
    for f in picked:
        _, panel_title, md, h = FRAMEWORKS[f]
        b.text(panel_title, md(), 24, h)
    reference_count = len(b.d["panels"])
    q = None if ctx.ambiguous_traffic else ctx.primary
    if q:
        ds = q.s.ds_uid
        regions = [("eu", "EU share"), ("us", "US share"), ("asia", "Asia share")]
        exprs = []
        for r, lbl in regions:
            ids = [_esc(it["seen"]) for it in ctx.matched if it["reg"].get("region") == r]
            if ids and q.s.model_label:
                rx = "|".join(_rx(i) for i in ids)
                exprs.append((q.req_rate(
                    sel=f'{{{qlbl(q.s.model_label)}=~"{rx}"}}'), lbl))
        if exprs:
            b.ts("Traffic by provider origin", ds, exprs, 12, 8,
                 "reqps", stacked=True,
                 desc=PROVIDER_ORIGIN_NOTE)
    if ctx.loki:
        lbl = (ctx.loki.get("labels") or ["service_name"])[0]
        lbl_q = qlbl(lbl)
        b.ts("Logging evidence (log volume)", ctx.loki["uid"],
             [(f'sum by({lbl_q})(rate({{{lbl_q}=~".+"}}[{RATE}]))',
               "{{" + lbl + "}}")],
             12, 8, "short", dstype="loki", topk=12,
             desc="Art. 12 (logging) and Art. 26(6) (deployer retention of at "
                  "least six months where applicable). Check the backend retention policy and evidence separately; queries do not verify retention.")
    b.row_break()
    if ctx.matched or ctx.unmatched:
        rows = []
        for it in ctx.matched:
            m = it["reg"]
            rows.append(f"| `{_md(it['seen'])}` | {_md(str(m.get('vendor','?')))} | "
                        f"{m.get('region','?').upper()} | "
                        f"{'open-weights' if m.get('open_weights') else 'proprietary'} | "
                        f"{'yes' if m.get('gpai_in_scope', True) else 'no'} |")
        for s in ctx.unmatched:
            rows.append(f"| `{_md(s)}` | ? | ? | ? | to qualify |")
        b.text("Observed model inventory (feeds your AI system register)",
               "Models actually in use (auto-detected):\n\n"
               "| Observed model | Vendor | Provider region (registry) | Licence | GPAI |\n"
               "|---|---|---|---|---|\n" + "\n".join(rows) +
               "\n\nReconcile observed models with your internal AI system register "
               "and provider/deployer roles.\n\n" + PROVIDER_ORIGIN_NOTE, 24, min(18, 6 + len(rows)))
    b.row_break()
    add_deployment_inventory_panel(b, ctx)
    b.alertlist("Incident watch (AI Act Art. 73 · ISO A.8 · NIST MANAGE 4.x)", 24, 10)
    b.move_intro_to_end(reference_count)
    return b


def bp_quality(ctx: Ctx) -> Board | None:
    """Signaux qualité (evals, guardrails). Généré uniquement s'ils existent."""
    qe = ctx.q.get("evals")
    if not qe:
        return None
    ds, names = qe.s.ds_uid, qe.s.names
    b = Board(det_uid("ai-quality-evals", scope=ctx.uid_scope), "AI · Quality & Evaluations",
              "Evaluation scores, guardrails and quality drift. Healthy latency "
              "does not imply correct output. Generated by grafana-llmops-forge.", ["quality", "evals"])
    sb = qe.s.find("score", "_bucket") or qe.s.find("evaluation", "_bucket")
    score = sb or qe.s.find("score") or qe.s.find("evaluation")
    guard = qe.s.find("guard") or qe.s.find("blocked")
    ml, mixed, split = qe.s.score_scope(score) if score else (None, False, None)
    if mixed:
        # Don't compare judges or rubrics on a shared scale. Grouping by model
        # alone would pool the same heterogeneous series as a global statistic.
        if split:
            label, legend = qlbl(split), "{{" + split + "}}"
            if sb:
                buckets = f"sum by(le,{label})(rate({msel(sb)}[{RATE}]))"
                b.ts("Median score by evaluator", ds,
                     [(f"histogram_quantile(0.5, {buckets})", legend)])
                b.ts("Low decile (p10) by evaluator", ds,
                     [(f"histogram_quantile(0.1, {buckets})", legend)])
            else:
                b.ts("Mean score by evaluator", ds,
                     [(f"avg by({label})({msel(score)})", legend)])
                b.ts("Minimum score by evaluator", ds,
                     [(f"min by({label})({msel(score)})", legend)])
        b.text("Evaluator scope",
               "Scores from different evaluators are not comparable. The global quality alert "
               "and pooled model scores are omitted. Use a single evaluator and verify its "
               "scale before setting a threshold.", 24, 4)
    elif score:
        base = score[:-len("_bucket")] if score.endswith("_bucket") else score
        is_hist = f"{base}_bucket" in names
        avg = (f"histogram_quantile(0.5, sum by(le)(rate({msel(base + '_bucket')}[{RATE}])))"
               if is_hist else f"avg({msel(score)})")
        b.stat("Median score" if is_hist else "Mean score", ds, avg, 6, 5, "percentunit",
               "" if is_hist else "Unweighted mean across current score series; not an "
               "observation-weighted mean or a population quantile.")
        low = (f"histogram_quantile(0.1, sum by(le)(rate({msel(base + '_bucket')}[{RATE}])))"
               if is_hist else f"min({msel(score)})")
        b.stat("Low decile (p10)" if is_hist else "Minimum score", ds, low, 6, 5, "percentunit",
               "The low tail is the real signal; the mean hides the failures." if is_hist else
               "Minimum across current score series; not a population quantile.")
    if guard:
        b.stat("Guardrail blocks/s", ds,
               f"sum(rate({msel(guard)}[{RATE}]))" if guard.endswith("_total")
               else f"sum({msel(guard)})", 6, 5, "short")
    b.row_break()
    if score and ml and not mixed:
        base = score[:-len("_bucket")] if score.endswith("_bucket") else score
        if f"{base}_bucket" in names:
            b.ts("Score by model (p50)", ds,
                 [(f"histogram_quantile(0.5, sum by(le,{qlbl(ml)})"
                   f"(rate({msel(base + '_bucket')}[{RATE}])))", "{{" + ml + "}}")],
                 12, 8, "percentunit",
                 desc="A model switch that lowers this panel is a cost/quality "
                      "trade-off worth documenting.")
    if score:
        base = score[:-len("_bucket")] if score.endswith("_bucket") else score
        cnt = f"{base}_count" if f"{base}_count" in names else None
        if cnt:
            b.ts("Evaluation volume/s", ds,
                 [(f"sum(rate({msel(cnt)}[{RATE}]))", "evaluations")], 12, 8, "short",
                 desc="If this volume falls to zero, the scores shown elsewhere are stale.")
    b.text("What this dashboard does not prove",
           "An evaluation score measures what your evaluator knows how to measure. "
           "Document the evaluator, reference set and sampling method beside these "
           "curves. These signals support post-market monitoring; "
           "they do not establish compliance on their own.", 24, 5)
    return b


BLUEPRINTS = {"finops": bp_finops, "gateway": bp_gateway, "agents": bp_agents,
              "adoption": bp_adoption, "inference": bp_inference,
              "quality": bp_quality, "governance": bp_governance}


# --------------------------------------------------------------------------- #
#  Alertes SLO (provisioning API)                                             #
# --------------------------------------------------------------------------- #

def _rule(uid_name, title, prom_uid, expr, threshold, op, folder_uid,
          summary, severity="warning", for_="10m", nodata="OK", org_id=1,
          runbook="", uid_scope=None):
    ann = {"summary": summary}
    if runbook:
        ann["__dashboardUid__"] = ""
        ann["runbook_url"] = runbook
    return {"uid": det_uid(uid_name, "alr", uid_scope), "title": title, "orgID": org_id,
            "folderUID": folder_uid, "ruleGroup": "llmops-slo",
            "condition": "C", "for": for_, "noDataState": nodata,
            "execErrState": "Error",
            "labels": {"severity": severity, "origin": "llmops-forge",
                       "llmops_rule_identity": alert_logical_identity(uid_name)},
            "annotations": ann,
            "data": [
                {"refId": "A", "relativeTimeRange": {"from": 21600, "to": 0},
                 "datasourceUid": prom_uid,
                 "model": {"refId": "A", "expr": expr, "range": True,
                           "intervalMs": 60000, "maxDataPoints": 500}},
                {"refId": "B", "datasourceUid": "__expr__",
                 "model": {"refId": "B", "type": "reduce", "expression": "A",
                           "reducer": "last"}},
                {"refId": "C", "datasourceUid": "__expr__",
                 "model": {"refId": "C", "type": "threshold", "expression": "B",
                           "conditions": [{"evaluator": {"type": op,
                                                         "params": [threshold]}}]}},
            ]}


def build_alerts(ctx: Ctx, folder_uid: str, daily_budget: float,
                 slo_target: float = 0.99) -> list:
    """Règles SLO. Fenêtres explicites (pas de $__rate_interval : l'intervalle
    d'une règle d'alerte n'est pas celui d'un panel), et burn-rate multi-fenêtres
    pour le taux d'erreur ; un seuil unique sur la dernière valeur alerte trop
    tard sur les pannes lentes et trop souvent sur les pics inoffensifs."""
    alert_rules, org = [], ctx.org_id
    source = ctx.require_financial_source()
    q = ctx.operational
    if not 0 < slo_target < 1:
        raise ValueError("--slo-target must be strictly between 0 and 1")
    # Keep the requested precision even for targets above 99.99%.
    target = Decimal(str(slo_target))
    budget = 1 - target
    percent = f"{target:.1%}" if target == target.quantize(Decimal("0.001")) else (
        format((target * 100).normalize(), "f") + "%")
    if q:
        # --- burn-rate 2 fenêtres (Google SRE) : page rapide + ticket lent
        for name, fast, slow, factor, sev, dur in (
                ("llm-burn-fast", "5m", "1h", 14.4, "critical", "2m"),
                ("llm-burn-slow", "30m", "6h", 6.0, "warning", "15m")):
            r_fast, r_slow = q.error_ratio(w=fast), q.error_ratio(w=slow)
            if not (r_fast and r_slow):
                continue
            thr = format((Decimal(str(factor)) * budget).normalize(), "f")
            burn_rule = _rule(
                name, f"LLM · {'Fast' if factor > 10 else 'Slow'} error-budget burn "
                      f"({fast}/{slow}), SLO {percent}",
                q.s.ds_uid,
                f"min(({r_fast}) > {thr}) and min(({r_slow}) > {thr})",
                0, "gt", folder_uid,
                f"The {percent} SLO error budget is burning {factor}x too "
                f"fast over both {fast} and {slow}.",
                sev, dur, "OK", org, uid_scope=ctx.uid_scope)
            # The expression already contains both lookback windows. An instant
            # query lets recovery return no data instead of an old firing point.
            burn_rule["data"][0]["model"].update({"instant": True, "range": False})
            alert_rules.append(burn_rule)
        # --- signal perdu : NoData DOIT alerter, c'est le cas qu'on veut attraper
        rr = q.req_rate(w="10m")
        if rr:
            alert_rules.append(_rule(
                "llm-signal-lost", "LLM · Telemetry signal lost",
                q.s.ds_uid, f"({rr}) or vector(0)", 1e-9, "lt", folder_uid,
                "No LLM traffic measured at all, or the datasource is unreachable: "
                "instrumentation or collector is most likely down.",
                "warning", "15m", "Alerting", org, uid_scope=ctx.uid_scope))
        ttft = getattr(q, "ttft", None)
        if ttft:
            alert_rules.append(_rule(
                "llm-ttft-p95", "LLM · TTFT p95 > 3 s", q.s.ds_uid,
                q.pXX(ttft, 0.95, w="10m"), 3, "gt", folder_uid,
                "First token takes over 3s at p95: saturation is likely.",
                "warning", "10m", "OK", org, uid_scope=ctx.uid_scope))
    spend = source.expr(window="10m") if source and source.coverage["budget_eligible"] else None
    if spend:
        financial_rule = _rule(
            "llm-daily-budget", ("LLM · Budget exceeded for returned models" if source.mode == "inline"
                                 else "LLM · Daily budget exceeded"), source.ds_uid,
            f"({spend}) * 86400", daily_budget, "gt", folder_uid,
            f"Spend rate above {daily_budget} USD per day. "
            + ("This estimate covers models returned by the backend only; backend completeness "
               "and signal freshness are unverified. No calculable priced token series "
               "means unknown cost, not zero."
               if source.mode == "inline" else
               "Missing financial data means cost is unknown, not zero."),
            "warning", "30m", "NoData", org, uid_scope=ctx.uid_scope)
        # A range query reduced with last() could keep a cost point from hours
        # ago after the source disappears. Evaluate the current cost expression.
        financial_rule["data"][0]["model"].update({"instant": True, "range": False})
        alert_rules.append(financial_rule)
    qv = ctx.q.get("vllm")
    if qv and qv.kv:
        alert_rules.append(_rule(
            "vllm-kv-cache", "vLLM · KV cache > 92 %", qv.s.ds_uid,
            f"max({qv.kv})", 0.92, "gt", folder_uid,
            "KV cache saturated: preemptions and latency degradation ahead.",
            "critical", "5m", "OK", org, uid_scope=ctx.uid_scope))
    qe = ctx.q.get("evals")
    if qe:
        sc = (qe.s.find("score", "_bucket") or qe.s.find("evaluation", "_bucket"))
        if sc and qe.s.score_scope(sc)[0]:
            base = sc[:-len("_bucket")]
            alert_rules.append(_rule(
                "llm-quality-drop", "LLM · Evaluation score p50 below 0.7",
                qe.s.ds_uid,
                f"histogram_quantile(0.5, sum by(le)(rate({msel(base + '_bucket')}[30m])))",
                0.7, "lt", folder_uid,
                "Median quality of evaluated responses has dropped below threshold.",
                "warning", "30m", "OK", org, uid_scope=ctx.uid_scope))
    return alert_rules


# --------------------------------------------------------------------------- #
#  Validation, self-test, CLI                                                 #
# --------------------------------------------------------------------------- #

def localize(obj, table: dict):
    """Traduit récursivement les libellés utilisateur d'un dashboard.

    L'anglais est la source : c'est ce que lit une DSI à Chicago comme à
    Singapour. Le français reste disponible pour les organisations qui
    l'exigent, sans dupliquer le code des blueprints.
    """
    if isinstance(obj, dict):
        return {k: (table.get(v, v) if k in ("title", "description", "legendFormat",
                                             "content", "summary") and isinstance(v, str)
                    else localize(v, table))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [localize(v, table) for v in obj]
    return obj


def load_locale(code: str) -> dict:
    if code == "en":
        return {}
    p = os.path.join(HERE, "..", "references", f"locale.{code}.json")
    if not os.path.exists(p):
        print(f"[warn] locale « {code} » introuvable, sortie en anglais", file=sys.stderr)
        return {}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def to_portable(dash: dict) -> dict:
    """Rend le dashboard importable par n'importe qui : UID de datasource
    remplacés par des ${DS_*} déclarés en __inputs. Prérequis de publication
    sur grafana.com/dashboards, le premier canal de découverte des admins."""
    d = json.loads(json.dumps(dash))
    found, inputs = {}, []
    TYPES = {"prometheus": "DS_PROMETHEUS", "loki": "DS_LOKI", "tempo": "DS_TEMPO"}
    def walk(node):
        if isinstance(node, dict):
            ds = node.get("datasource")
            if isinstance(ds, dict) and ds.get("uid") and ds.get("type") in TYPES:
                name = TYPES[ds["type"]]
                found[name] = ds["type"]
                node["datasource"] = {"type": ds["type"], "uid": "${%s}" % name}
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(d)
    for name, typ in sorted(found.items()):
        inputs.append({"name": name, "label": typ.capitalize(), "type": "datasource",
                       "pluginId": typ, "pluginName": typ.capitalize(),
                       "description": f"Datasource {typ} portant vos signaux LLM"})
    d["__inputs"] = inputs
    d["__requires"] = [{"type": "grafana", "id": "grafana", "name": "Grafana",
                        "version": "9.0.0"}]
    d["uid"] = ""      # laisser Grafana attribuer à l'import
    d["id"] = None
    return d


def validate(board: Board) -> list:
    errs, ids = [], set()
    for p in board.d["panels"]:
        if p["id"] in ids:
            errs.append(f"{board.d['title']}: id panel dupliqué {p['id']}")
        ids.add(p["id"])
        gp = p["gridPos"]
        if gp["x"] + gp["w"] > 24 or gp["w"] <= 0 or gp["h"] <= 0:
            errs.append(f"{board.d['title']}: gridPos invalide panel {p['id']}")
        if p["type"] in ("timeseries", "stat", "table") and not p["targets"]:
            errs.append(f"{board.d['title']}: panel sans target '{p['title']}'")
        for t in p.get("targets", []):
            if "expr" in t and not t["expr"]:
                errs.append(f"{board.d['title']}: expr vide '{p['title']}'")
    return errs


def selftest_capability() -> dict:
    prom = "prom-selftest"
    return {"org_id": 1,
            "instance": {"url": "http://selftest", "version": "13.0.0",
                         "major": 13, "edition": "oss", "namespace": "default",
                         "apis": {"legacy": True, "resource": True}},
            "datasources": {"prometheus": [{"uid": prom, "name": "Prom",
                                            "exemplars": True}],
                            "loki": [{"uid": "loki-1", "name": "Loki",
                                      "labels": ["service_name"]}],
                            "tempo": [{"uid": "tempo-1", "name": "Tempo"}],
                            "other": []},
            "signals": {prom: {
                "otel_genai": {
                    "metric_names": [
                        "gen_ai_client_operation_duration_seconds_bucket",
                        "gen_ai_client_operation_duration_seconds_sum",
                        "gen_ai_client_operation_duration_seconds_count",
                        "gen_ai_client_token_usage_token_bucket",
                        "gen_ai_client_token_usage_token_sum",
                        "gen_ai_client_token_usage_token_count",
                        "gen_ai_server_time_to_first_token_seconds_bucket"],
                    "model_label": "gen_ai_request_model",
                    "models_seen": ["gpt-5.4", "claude-sonnet-4.6", "mistral-small-3.2",
                                    "deepseek-v4-flash", "qwen3.7-max", "modele-maison-x"],
                    "provider_label": "gen_ai_provider_name",
                    "providers_seen": ["openai", "anthropic", "mistral_ai", "deepseek"],
                    "token_type_label": "gen_ai_token_type",
                    "group_labels": [{"label": "service_name", "cardinality": 9}]},
                "litellm": {
                    "metric_names": ["litellm_spend_metric_total",
                                     "litellm_proxy_total_requests_metric_total",
                                     "litellm_proxy_failed_requests_metric_total",
                                     "litellm_request_total_latency_metric_bucket",
                                     "litellm_input_tokens_metric_total",
                                     "litellm_output_tokens_metric_total",
                                     "litellm_remaining_requests_metric"],
                    "model_label": "model",
                    "models_seen": ["gpt-5.4", "claude-haiku-4.5"],
                    "provider_label": "api_provider",
                    "group_labels": [{"label": "team", "cardinality": 6}]},
                "vllm": {
                    "metric_names": ["vllm:time_to_first_token_seconds_bucket",
                                     "vllm:time_per_output_token_seconds_bucket",
                                     "vllm:e2e_request_latency_seconds_bucket",
                                     "vllm:e2e_request_latency_seconds_count",
                                     "vllm:num_requests_running",
                                     "vllm:num_requests_waiting",
                                     "vllm:num_preemptions_total",
                                     "vllm:gpu_cache_usage_perc",
                                     "vllm:prompt_tokens_total",
                                     "vllm:generation_tokens_total"],
                    "model_label": "model_name",
                    "models_seen": ["meta-llama/Llama-4-Maverick"]},
                "evals": {
                    "metric_names": ["gen_ai_evaluation_score_bucket",
                                     "gen_ai_evaluation_score_sum",
                                     "gen_ai_evaluation_score_count",
                                     "guardrail_blocked_total"],
                    "model_label": "gen_ai_request_model",
                    "models_seen": ["gpt-5.4"]},
                "gpu_dcgm": {"metric_names": ["DCGM_FI_DEV_GPU_UTIL",
                                              "DCGM_FI_DEV_FB_USED",
                                              "DCGM_FI_DEV_POWER_USAGE"]}}},
            "gaps": []}


def _write_text_atomic(path: str, content: str) -> None:
    """Keep the previous output intact until its replacement is complete."""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(path) or ".",
                                         delete=False) as handle:
            tmp = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            os.unlink(tmp)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--capability", default="capability_map.json")
    ap.add_argument("--datasource", help="Restreindre les signaux Prometheus à un UID "
                    "ou nom unique, avant sélection financière et tarification")
    ap.add_argument("--deployment-inventory", metavar="FILE",
                    help="Inventaire JSON local version 1 : lieux déclarés, jamais déduits "
                         "du fournisseur. Maximum 1 Mio / 500 déploiements.")
    ap.add_argument("--blueprints", default="auto",
                    help="auto | liste: finops,gateway,agents,adoption,inference,quality,governance")
    ap.add_argument("--deploy", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--review", action="store_true",
                    help="Écrit review.html pour inspecter les panneaux et requêtes "
                         "hors ligne avant déploiement")
    ap.add_argument("--with-alerts", action="store_true")
    ap.add_argument("--daily-budget", type=float, default=100.0,
                    help="Seuil d'alerte budget USD/jour (défaut 100)")
    ap.add_argument("--slo-target", type=float, default=0.99,
                    help="Cible SLO pour le burn-rate (défaut 0.99)")
    ap.add_argument("--cost-mode", choices=["auto", "recorded", "inline"],
                    default="auto",
                    help="auto: total recorded exact, sinon spend natif LiteLLM, sinon OTel; "
                         "inline ignore recorded; recorded exige le total découvert")
    ap.add_argument("--framework", default="eu-ai-act,iso-42001,nist-rmf",
                    help="Référentiels de gouvernance à cartographier : "
                         "eu-ai-act, iso-42001, nist-rmf (liste séparée par des "
                         "virgules). Les panneaux mesurés sont les mêmes ; seule "
                         "la lecture change.")
    ap.add_argument("--rules-window", default="5m",
                    help="Fenêtre rate() des recording rules. Au moins 4x "
                         "l'intervalle de scrape (défaut 5m).")
    ap.add_argument("--rules-interval", default="1m",
                    help="Intervalle d'évaluation du groupe de règles (défaut 1m). "
                         "Doit correspondre aux règles installées : le total de coût "
                         "enregistré utilise cette cadence, avec une grille d'au moins 1m. "
                         "Les backends managés refusent souvent le sous-minute.")
    ap.add_argument("--locale", default="en",
                    help="Langue des libellés générés : en (défaut) ou fr. "
                         "Les tables vivent dans references/locale.<code>.json")
    ap.add_argument("--export-portable", action="store_true",
                    help="Écrit aussi des JSON portables (${DS_*}) publiables")
    ap.add_argument("--folder", default=FOLDER_TITLE_DEFAULT)
    ap.add_argument("--uid-scope", default=None,
                    help="Scope explicite pour des UIDs distincts par dossier/tenant; "
                         "sans cette option les UIDs historiques sont inchangés")
    ap.add_argument("--org-id", type=int, default=None,
                    help="Override explicite de l'organisation Grafana (sinon /api/org "
                         "en déploiement, ou la capability map hors ligne)")
    ap.add_argument("--best-effort", action="store_true",
                    help="Retourner 0 malgré un déploiement partiel; le manifeste reste "
                         "partial/failed")
    ap.add_argument("--out-dir", default="generated_dashboards")
    ap.add_argument("--registry", default=None)
    ap.add_argument("--pricing-fallback", choices=["artificial-analysis"],
                    default=None,
                    help="Fallback tiers opt-in pour les modeles detectes sans prix")
    ap.add_argument("--pricing-cache-max-age-hours", type=float, default=24.0,
                    help="Fraicheur maximale du cache de prix tiers (defaut 24h)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--insecure", action="store_true")
    args = ap.parse_args()

    if args.org_id is not None and args.org_id <= 0:
        ap.error("--org-id must be a positive integer")
    if args.review and args.deploy and not (args.dry_run or args.selftest):
        ap.error("--review is for local generation. Use --dry-run or omit --deploy.")
    if not 0 < args.slo_target < 1:
        ap.error("--slo-target must be strictly between 0 and 1")
    if not math.isfinite(args.daily_budget) or args.daily_budget < 0:
        ap.error("--daily-budget must be finite and non-negative")
    for option, value in (("--rules-interval", args.rules_interval),
                          ("--rules-window", args.rules_window)):
        try:
            _duration_milliseconds(value)
        except ValueError as e:
            ap.error(f"{option}: {e}")
    if (not 0 <= args.pricing_cache_max_age_hours <= 720):
        ap.error("--pricing-cache-max-age-hours must be between 0 and 720")

    if args.selftest:
        cap = selftest_capability()
        args.out_dir = "selftest_output"
        args.deploy = False
    else:
        with open(args.capability, encoding="utf-8") as f:
            cap = json.load(f)
    try:
        inventory = load_deployment_inventory(args.deployment_inventory, cap)
        cap = filter_capability_datasource(cap, args.datasource)
    except ValueError as e:
        print(f"[fail] inventory/datasource validation: {e}", file=sys.stderr)
        return 2
    wanted = (list(BLUEPRINTS) if args.blueprints == "auto"
              else list(dict.fromkeys(b.strip() for b in args.blueprints.split(","))))
    if not all(name in BLUEPRINTS for name in wanted):
        print("[fail] Unknown blueprint. Choose auto or " + ", ".join(BLUEPRINTS), file=sys.stderr)
        return 2
    financial_requested = "finops" in wanted or args.with_alerts

    capability_dir = (os.path.dirname(os.path.abspath(args.capability))
                      if not args.selftest else os.getcwd())
    local_registry = os.path.join(capability_dir, "model_registry.local.json")
    pricing_cache = os.path.join(capability_dir, pricing_sources.CACHE_FILENAME)
    try:
        registry = pricing_sources.official_registry_base(
            load_registry(args.registry, local_registry))
    except (OSError, ValueError) as e:
        print(f"[fail] price registry: {e}", file=sys.stderr)
        return 2
    freshness = pricing_sources.registry_freshness(registry, datetime.now(timezone.utc).date())
    try:
        initial_ctx = Ctx(cap, registry, args.cost_mode, inventory, args.datasource is not None)
    except ValueError as e:
        print(f"[fail] {e}", file=sys.stderr)
        return 2
    if financial_requested:
        try:
            initial_ctx.require_financial_source()
        except ValueError as e:
            print(f"[fail] {e}", file=sys.stderr)
            return 2
    pricing_result = None
    if args.pricing_fallback == "artificial-analysis":
        models_seen = initial_ctx.pricing_models()
        pricing_result = pricing_sources.apply_artificial_analysis_fallback(
            registry, models_seen, pricing_cache,
            os.environ.get(pricing_sources.AA_KEY_ENV),
            max_age_hours=args.pricing_cache_max_age_hours)
        registry = pricing_result["registry"]
        for warning in pricing_result["warnings"]:
            print(f"[warn] Artificial Analysis pricing fallback: {warning}",
                  file=sys.stderr)
        if pricing_result["priced"]:
            via = "local cache" if pricing_result["cache_used"] and not pricing_result["fetched"] else "API"
            print(f"[pricing] {len(pricing_result['priced'])} model(s) use "
                  f"Artificial Analysis median multi-provider estimates via {via}. "
                  "For OTel recording rules and inline estimates only; native/recorded "
                  "financial sources retain their own provenance. Attribution: Artificial Analysis.")
    ctx = (Ctx(cap, registry, args.cost_mode, inventory, args.datasource is not None)
           if pricing_result is not None else initial_ctx)
    if freshness["status"] != "current" and ctx.pricing_models():
        print(f"[warn] Price registry {freshness['status']} (verified {ctx.verified}). "
              "Check provider prices before using inline estimates or installing recording rules.",
              file=sys.stderr)
    ctx.rules_interval = args.rules_interval
    for gap in ctx.telemetry_gaps:
        print(f"[gap] {gap}")
    if financial_requested and ctx.cost_source:
        print(f"[coverage] datasource={ctx.cost_source.ds_uid}: "
              + ctx.cost_source.coverage_note())
    client = None
    try:
        if args.deploy and not args.dry_run:
            client = GrafanaClient(insecure=args.insecure)
            ctx.org_id = client.resolve_org(args.org_id)
        elif args.org_id is not None:
            ctx.org_id = args.org_id
    except (GrafanaError, SystemExit) as e:
        print(f"[fail] unable to resolve Grafana organization: {e}", file=sys.stderr)
        return 2
    if ctx.org_id is None or ctx.org_id <= 0:
        print("[fail] organization is unknown; re-run discovery or pass --org-id.",
              file=sys.stderr)
        return 2
    ctx.uid_scope = args.uid_scope
    ctx.frameworks = [f.strip() for f in args.framework.split(",") if f.strip()]
    _unknown = [f for f in ctx.frameworks if f not in FRAMEWORKS]
    if _unknown:
        print(f"[warn] unknown framework(s): {_unknown}; known: "
              f"{sorted(FRAMEWORKS)}", file=sys.stderr)
    ctx.locale_table = load_locale(args.locale)
    boards, skipped, errors = [], [], []
    for name in wanted:
        fn = BLUEPRINTS[name]
        try:
            board = fn(ctx)
        except ValueError as e:
            print(f"[fail] {e}", file=sys.stderr)
            return 2
        if board is None or not board.d["panels"]:
            ambiguous = ctx.ambiguous_traffic and (name in ("gateway", "adoption")
                        or (name == "agents" and ctx.operational_source["dialect"] == "otel_genai"))
            reason = ctx.operational_source["reason"] if ambiguous else "required signals absent from the capability map"
            skipped.append((name, reason))
            continue
        errors.extend(validate(board))
        boards.append((name, board))

    if errors:
        print("VALIDATION FAILED:", file=sys.stderr)
        for e in errors:
            print("  -", e, file=sys.stderr)
        return 2

    _loc = ctx.locale_table
    if _loc:
        for _, board in boards:
            board.d = localize(board.d, _loc)

    try:
        os.makedirs(args.out_dir, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=args.out_dir, prefix=".forge-") as stage:
            return _export(args, ctx, client, boards, skipped, freshness, stage)
    except (OSError, ValueError) as exc:
        print(f"[fail] could not finish export: {exc}", file=sys.stderr)
        return 2


def _export(args, ctx, client, boards, skipped, freshness, stage):
    operation = "deploy" if args.deploy and not args.dry_run else "generate"
    required_missing = bool(skipped and args.blueprints != "auto")
    folder_uid = det_uid(args.folder, "fold", args.uid_scope)
    alert_rules = (build_alerts(ctx, folder_uid, args.daily_budget, args.slo_target)
                   if args.with_alerts else [])
    targets = {name + ".json" for name, _ in boards}
    if args.export_portable:
        targets.update(name + ".portable.json" for name, _ in boards)
    if args.review:
        targets.add("review.html")
    targets.update(f"alert_{rule['uid']}.json" for rule in alert_rules)
    export_state.preflight(args.out_dir, targets, [args.capability, args.registry,
                                                  args.deployment_inventory])
    budget_uid = det_uid("llm-daily-budget", "alr", args.uid_scope)
    budget_generated = any(rule["uid"] == budget_uid for rule in alert_rules)
    budget_reason = (None if budget_generated else
                     (ctx.cost_source.coverage["budget_omission_reason"] if ctx.cost_source else None)
                     or "No usable financial source or budget cost expression.")
    pause_budget = operation == "deploy" and args.with_alerts and not budget_generated
    budget_action = ("upsert" if budget_generated else "pause") if args.with_alerts else "not_requested"
    manifest = {
        "schema": "grafana-llmops-forge/deployment-manifest",
        "version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "operation": operation,
        "deployment_status": "failed" if required_missing else "success",
        "skipped_blueprints": [{"blueprint": name, "reason": why} for name, why in skipped],
        "telemetry_gaps": list(ctx.telemetry_gaps),
        "best_effort": args.best_effort,
        "deployed": False,
        "org_id": ctx.org_id,
        "folder_uid": folder_uid,
        "folder_title": args.folder,
        "uid_scope": args.uid_scope,
        "financial_source": ctx.financial_manifest(),
        "operational_source": ctx.operational_source,
        "registry": freshness,
        "configuration_review": "review.html" if args.review else None,
        "deployment_inventory": ctx.deployment_manifest(),
        "budget_alert": {
            "daily_budget_usd": args.daily_budget if args.with_alerts else None,
            "uid": budget_uid, "org_id": ctx.org_id, "folder_uid": folder_uid,
            "action": budget_action,
            "result": ("pending" if operation == "deploy" else "not_executed")
                      if args.with_alerts else "not_requested",
            "reason": budget_reason if args.with_alerts else None,
            "is_paused": None, "pause_policy": "preserve_existing_pause",
        },
        "resources": {
            "folder": {"requested": 1 if operation == "deploy" else 0,
                       "succeeded": 0, "failed": 0, "skipped": 0},
            "dashboards": {"requested": len(boards) + len(skipped), "succeeded": 0,
                           "failed": 0, "skipped": len(skipped)},
            "alerts": {"requested": len(alert_rules) + int(pause_budget), "succeeded": 0,
                       "failed": 0, "skipped": 0},
        },
        "errors": [],
        "dashboards": [],
        "alerts": [],
    }
    for name, board in boards:
        path = os.path.join(stage, f"{name}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(board.d, f, indent=2, ensure_ascii=False)
        if args.export_portable:
            pp = os.path.join(stage, f"{name}.portable.json")
            with open(pp, "w", encoding="utf-8") as f:
                json.dump(to_portable(board.d), f, indent=2, ensure_ascii=False)
        manifest["dashboards"].append(
            {"blueprint": name, "uid": board.d["uid"], "title": board.d["title"],
             "url": None, "status": "pending" if operation == "deploy" else "succeeded",
             "panels": [{"id": p["id"], "title": p.get("title", ""),
                         "type": p["type"]} for p in board.d["panels"]]})
        print(f"[ok] {board.d['title']}  ({len(board.d['panels'])} panels) -> "
              f"{os.path.join(args.out_dir, name + '.json')}")
    manifest["alerts"] = [
        {"uid": rule["uid"], "title": rule["title"],
         "status": "pending" if operation == "deploy" else "succeeded"}
        for rule in alert_rules]
    if pause_budget:
        # This is a scoped maintenance operation, not a generated replacement rule.
        manifest["alerts"].append(
            {"uid": budget_uid, "title": "LLM financial budget", "action": "pause",
             "status": "pending", "reason": budget_reason})
    if operation == "generate":
        manifest["resources"]["dashboards"]["succeeded"] = len(boards)
        manifest["resources"]["alerts"]["succeeded"] = len(alert_rules)
    for name, why in skipped:
        print(f"[skip] {name}: {why}")
        if required_missing:
            manifest["errors"].append({"resource_type": "dashboard", "identifier": name,
                                       "operation": "generate", "message": why})

    def _perm_hint(op, err):
        """Un 403 en production est une question de rôle, pas un bug : le dire."""
        if getattr(err, "status", None) == 403:
            need = {"folder": "Editor (or a role allowed to create folders)",
                    "dashboard": "Editor on the target folder",
                    "alert": "alert.provisioning:write (Admin on OSS)"}[op]
            return (f"HTTP 403 while {op == 'folder' and 'creating the folder' or op}"
                    f"; the service account needs: {need}.")
        return f"{err}"

    deploy_exit = 0
    if operation == "deploy" and required_missing:
        for stats in manifest["resources"].values():
            stats["skipped"] = stats["requested"]
        for entry in manifest["dashboards"] + manifest["alerts"]:
            entry["status"] = "skipped"
        if args.with_alerts:
            manifest["budget_alert"]["result"] = "not_executed"
    elif operation == "deploy":
        assert client is not None
        try:
            folder = client.ensure_folder(args.folder, folder_uid)
        except (GrafanaError, SystemExit) as e:
            manifest["resources"]["folder"]["failed"] = 1
            manifest["resources"]["dashboards"]["skipped"] += len(boards)
            manifest["resources"]["alerts"]["skipped"] = len(manifest["alerts"])
            if args.with_alerts:
                manifest["budget_alert"]["result"] = "not_executed"
            for entry in manifest["dashboards"] + manifest["alerts"]:
                entry["status"] = "skipped"
            manifest["errors"].append(
                {"resource_type": "folder", "identifier": folder_uid,
                 "operation": "ensure", "status": getattr(e, "status", 0),
                 "message": _perm_hint("folder", e)})
            manifest["deployment_status"] = "failed"
            print(f"\n[fail] {_perm_hint('folder', e)}\n"
                  f"       Nothing was written. The dashboards are on disk in "
                  f"{args.out_dir} and can be imported by hand.", file=sys.stderr)
            deploy_exit = 3
        else:
            actual_folder_uid = folder.get("uid") or folder_uid
            manifest["folder_uid"] = actual_folder_uid
            manifest["budget_alert"]["folder_uid"] = actual_folder_uid
            manifest["resources"]["folder"]["succeeded"] = 1
            manifest["deployed"] = True
            print(f"\nFolder '{folder.get('title')}' (uid {actual_folder_uid})")
            # Un échec sur un dashboard n'annule pas les autres : le manifeste
            # décrit précisément l'état partiel, et le code retour le signale.
            for i, (name, board) in enumerate(boards):
                try:
                    res = client.upsert_dashboard(
                        board.d, actual_folder_uid,
                        f"llmops-forge {datetime.now(timezone.utc):%Y-%m-%d}")
                except (GrafanaError, SystemExit) as e:
                    hint = _perm_hint("dashboard", e)
                    manifest["resources"]["dashboards"]["failed"] += 1
                    manifest["dashboards"][i]["status"] = "failed"
                    manifest["dashboards"][i]["error"] = str(e)
                    manifest["errors"].append(
                        {"resource_type": "dashboard", "identifier": name,
                         "uid": board.d["uid"], "operation": "upsert",
                         "status": getattr(e, "status", 0), "message": hint})
                    print(f"  [fail] {name}: {hint}", file=sys.stderr)
                    continue
                manifest["resources"]["dashboards"]["succeeded"] += 1
                manifest["dashboards"][i]["status"] = "succeeded"
                manifest["dashboards"][i]["url"] = client.dashboard_url(res, board.d)
                print(f"  [ok] {manifest['dashboards'][i]['url']}")
            if manifest["resources"]["dashboards"]["failed"]:
                ds_stats = manifest["resources"]["dashboards"]
                print(f"\n[partial] {ds_stats['succeeded']}/{ds_stats['requested']} "
                      "dashboards deployed. Re-running after fixing the role is safe: "
                      "deterministic UIDs make it an update.", file=sys.stderr)
            if pause_budget:
                expected_budget = {
                    "uid": budget_uid, "orgID": ctx.org_id, "folderUID": actual_folder_uid,
                    "ruleGroup": "llmops-slo",
                    "labels": {"origin": "llmops-forge",
                               "llmops_rule_identity": alert_logical_identity("llm-daily-budget")},
                }
                entry = manifest["alerts"][-1]
                try:
                    result = client.pause_budget_alert_rule(expected_budget)
                except (Exception, SystemExit) as e:
                    manifest["budget_alert"]["result"] = "failed"
                    entry.update(status="failed", result="failed", error=str(e))
                    manifest["resources"]["alerts"]["failed"] += 1
                    manifest["errors"].append(
                        {"resource_type": "alert", "identifier": "LLM financial budget",
                         "uid": budget_uid, "operation": "pause",
                         "status": getattr(e, "status", 0), "message": _perm_hint("alert", e)})
                    print(f"  [fail] budget pause was not confirmed: {_perm_hint('alert', e)}",
                          file=sys.stderr)
                else:
                    manifest["budget_alert"].update(
                        result=result, is_paused=True if result != "absent" else None)
                    entry.update(status="succeeded", result=result)
                    manifest["resources"]["alerts"]["succeeded"] += 1
                    print(f"  [ok] budget: {result}; {budget_reason}")
            if alert_rules:
                try:
                    contacts = client.contact_points()
                except (GrafanaError, SystemExit) as e:
                    # This informational lookup must not discard a deployment failure manifest.
                    print(f"  [warn] contact point availability could not be checked: {e}",
                          file=sys.stderr)
                else:
                    if not contacts:
                        print("  [warn] no contact point configured: alerts will fire with no "
                              "recipient (Alerting -> Contact points).")
            for i, rule in enumerate(alert_rules):
                # Folder UID is part of the alert body and must match the resolved folder.
                rule["folderUID"] = actual_folder_uid
                try:
                    result = client.upsert_alert_rule(rule)
                    if rule["uid"] == budget_uid:
                        paused = result.get("isPaused") if isinstance(result, dict) else None
                        manifest["budget_alert"].update(
                            result="upserted_paused" if paused is True else "upserted",
                            is_paused=paused)
                        if paused is True:
                            print("  [info] budget remains paused; review coverage and resume "
                                  "it explicitly in Grafana when appropriate.")
                    manifest["resources"]["alerts"]["succeeded"] += 1
                    manifest["alerts"][i]["status"] = "succeeded"
                    print(f"  [ok] alert: {rule['title']}")
                except (Exception, SystemExit) as e:  # droits alerting et transports hétérogènes
                    if rule["uid"] == budget_uid:
                        manifest["budget_alert"]["result"] = "failed"
                    manifest["resources"]["alerts"]["failed"] += 1
                    manifest["alerts"][i]["status"] = "failed"
                    manifest["alerts"][i]["error"] = str(e)
                    manifest["errors"].append(
                        {"resource_type": "alert", "identifier": rule["title"],
                         "uid": rule["uid"], "operation": "upsert",
                         "status": getattr(e, "status", 0),
                         "message": _perm_hint("alert", e)})
                    fb = os.path.join(stage, f"alert_{rule['uid']}.json")
                    with open(fb, "w", encoding="utf-8") as f:
                        json.dump(rule, f, indent=2, ensure_ascii=False)
                    print(f"  [warn] alert '{rule['title']}' not provisioned ({e}); "
                          f"export: {os.path.join(args.out_dir, os.path.basename(fb))} (manual import possible)")
    elif args.with_alerts:
        for rule in alert_rules:
            fb = os.path.join(stage, f"alert_{rule['uid']}.json")
            with open(fb, "w", encoding="utf-8") as f:
                json.dump(rule, f, indent=2, ensure_ascii=False)
            print(f"[ok] alert (not deployed) -> {os.path.join(args.out_dir, os.path.basename(fb))}")

    rules_path = os.path.join(stage, "prometheus_rules_llmops.yml")
    _, nprices = emit_recording_rules(ctx, rules_path, args.rules_window,
                                      args.rules_interval)
    manifest["recording_rules"] = {
        "generated": bool(nprices),
        "datasource_uid": ctx.primary.s.ds_uid if nprices else None,
        "dialect": ctx.primary.s.dialect if nprices else None,
    }
    if nprices:
        print(f"[ok] recording rules ({nprices} prices) -> {os.path.join(args.out_dir, os.path.basename(rules_path))}"
              f"\n     + PrometheusRule CRD -> "
              f"{os.path.join(args.out_dir, 'prometheusrule_llmops.yaml')}"
              + ("" if ctx.recorded else
                 "\n     copy into Prometheus (rule_files), then rerun "
                 "discover+forge for shorter cost queries; execution still depends "
                 "on series count and the queried window."))

    if operation == "deploy" and deploy_exit == 0:
        failed = sum(v["failed"] for v in manifest["resources"].values())
        succeeded = sum(v["succeeded"] for v in manifest["resources"].values())
        if failed:
            manifest["deployment_status"] = "partial" if succeeded else "failed"
            deploy_exit = 4
    if args.review:
        from review import render_review
        review_path = os.path.join(stage, "review.html")
        _write_text_atomic(review_path, render_review(boards, manifest, skipped, args.locale))
        print(f"[ok] Offline configuration review -> {os.path.join(args.out_dir, 'review.html')}")
    export_state.publish(args.out_dir, stage, manifest, BLUEPRINTS, retire=not required_missing)
    if manifest["preserved_local_edits"]:
        print("[warn] Excluded locally edited files from this export: "
              + ", ".join(manifest["preserved_local_edits"]), file=sys.stderr)
    if required_missing:
        print("[fail] A required blueprint is unavailable. No deployment was attempted.", file=sys.stderr)
        return 2

    if deploy_exit and not args.best_effort:
        return deploy_exit
    print(f"\n{len(boards)} dashboard(s) generated, {len(skipped)} skipped, "
          f"registry verified {ctx.verified}.")
    if ctx.unmatched:
        print(f"Models without a price ({len(ctx.unmatched)}): "
              + ", ".join(ctx.unmatched[:8])
              + (f" ({len(ctx.unmatched) - 8} not displayed)" if len(ctx.unmatched) > 8 else ""))
    if manifest["deployed"]:
        print("VISUAL CHECK (recommended): "
              f"python3 scripts/visual_audit.py --dashboards {args.out_dir} "
              f"--org-id {ctx.org_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
