"""Auto-découverte d'une instance Grafana pour l'observabilité IA/LLM.

Produit une capability map JSON : identité de l'instance, datasources classées,
dialectes de télémétrie LLM détectés AVEC les noms réels des métriques présentes,
labels Loki, présence de Tempo, et liste des écarts d'instrumentation.

Usage :
    python3 discover.py --out capability_map.json [--insecure]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone

from grafana_client import GrafanaClient, GrafanaError, prometheus_uid_matches, promql_matcher

# Signatures des dialectes de télémétrie IA. Regex volontairement larges :
# la capability map capture ensuite les noms exacts, base du résolveur de la forge.
# Les regex Prometheus sont ANCRÉES : "gen_ai_.*" ne matche pas
# "myapp_gen_ai_..." (option `namespace` des exporters OTel Collector, ou
# préfixe ajouté par metric_relabel_configs). D'où le `.*` de tête.
# Et `[._]` couvre translation_strategy: NoTranslation, qui conserve les points
# du nom OTel (`gen_ai.client.token.usage`), légal depuis Prometheus 3.x.
# Les deux cas ont été reproduits sur une instance réelle avant correction.
_P = r".*"          # tolérance préfixe / namespace
_S = r"[._]"        # séparateur : underscore classique ou point UTF-8

DIALECT_SIGNATURES = {
    "otel_genai": _P + r"gen_ai" + _S + r".*",     # conventions OTel GenAI (+ OpenLIT)
    "litellm":    _P + r"litellm" + _S + r".*",    # passerelle LiteLLM (spend USD natif)
    "vllm":       _P + r"vllm:.*",                 # moteur vLLM
    "tgi":        _P + r"tgi" + _S + r".*",        # HuggingFace TGI
    "ollama":     _P + r"ollama" + _S + r".*",     # Ollama
    "gpu_dcgm":   _P + r"DCGM_FI_DEV_.*",          # NVIDIA DCGM exporter
    "gpu_smi":    _P + r"nvidia_smi_.*|" + _P + r"nvidia_gpu_.*",
    "langfuse":   _P + r"langfuse" + _S + r".*",   # Langfuse self-hosted
    "recorded":   r"llm:.*",                       # recording rules émises par la forge
    "evals":      _P + r"gen_ai" + _S + r"evaluation" + _S + r".*|" + _P + r"ragas" + _S + r".*|"
                  + _P + r"langfuse" + _S + r"score.*|" + _P + r"deepeval" + _S + r".*|"
                  + _P + r"trulens" + _S + r".*|" + _P + r"openlit" + _S + r".*guard.*|"
                  + _P + r"guardrail" + _S + r".*",
}

# Labels de modèle candidats, par dialecte (le premier trouvé gagne).
OTEL_MODEL_LABELS = ["gen_ai_request_model", "gen_ai.request.model",
                     "gen_ai_response_model", "gen_ai.response.model", "gen_ai_model"]
MODEL_LABEL_CANDIDATES = {
    "otel_genai": OTEL_MODEL_LABELS,
    "litellm":    ["model", "model_group", "litellm_model_name"],
    "vllm":       ["model_name", "model"],
    "tgi":        ["model_id", "model"],
    "ollama":     ["model"],
    "recorded":   [*OTEL_MODEL_LABELS, "model"],
    "evals":      ["gen_ai_request_model", "gen_ai.request.model",
                   "gen_ai_response_model", "gen_ai.response.model", "model"],
}
PROVIDER_LABEL_CANDIDATES = {
    "otel_genai": ["gen_ai_provider_name", "gen_ai.provider.name",
                   "gen_ai_system", "gen_ai.system"],
    "litellm":    ["api_provider", "custom_llm_provider", "llm_provider"],
}
TEAM_LABEL_CANDIDATES = ["team", "team_alias", "service_name", "service.name",
                         "service", "app", "namespace", "job", "hashed_api_key",
                         "end_user"]
EVALUATOR_LABELS = ("evaluator", "evaluator_name", "gen_ai_evaluation_name",
                    "gen_ai.evaluation.name")
RUBRIC_LABELS = ("rubric_version", "rubric.version", "evaluation_version", "evaluator_version",
                 "gen_ai_evaluation_version", "gen_ai.evaluation.version",
                 "gen_ai_evaluation_rubric_version", "gen_ai.evaluation.rubric.version")

LOKI_AI_HINT_LABELS = ["service_name", "gen_ai_system", "ai_system", "app", "job"]

OTEL_LABEL_CANDIDATES = {
    "model": MODEL_LABEL_CANDIDATES["otel_genai"],
    "provider": PROVIDER_LABEL_CANDIDATES["otel_genai"],
    "operation": ["gen_ai_operation_name", "gen_ai.operation.name"],
    "error": ["error_type", "error.type"],
    "tool": ["gen_ai_tool_name", "gen_ai.tool.name"],
    "agent": ["gen_ai_agent_name", "gen_ai.agent.name"],
    "token_type": ["gen_ai_token_type", "gen_ai.token.type", "token_type",
                   "gen_ai_usage_type"],
}


_INFERENCE_COUNTER = re.compile(
    r"(?:.*_)?gen_ai_client_inference_usage_"
    r"(input_tokens|output_tokens|cache_read_input_tokens|cache_write_input_tokens|reasoning_output_tokens)"
    r"(?:_token)?(?:_total)?"
)


def otel_usage_role(metric: str) -> str | None:
    """Recognize the experimental inference counters, including exporter suffixes."""
    match = _INFERENCE_COUNTER.fullmatch(metric.replace(".", "_"))
    if not match:
        return None
    return match[1].removesuffix("_tokens").removesuffix("_input").removesuffix("_output")


def otel_usage_profile(names) -> tuple[str, dict, list]:
    """Resolve the same counter inventory in discovery and in saved maps."""
    counters = {}
    legacy = False
    for metric in sorted(set(names)):
        role = otel_usage_role(metric)
        if role:
            counters.setdefault(role, []).append(metric)
        elif "token_usage" in metric.replace(".", "_") and metric.endswith(("_bucket", "_sum")):
            legacy = True
    gaps = []
    if counters:
        if legacy:
            gaps.append("Mixed OTel token formats. Only inference counters are used. "
                        "Legacy histograms are ignored even for missing directions. Check producer coverage.")
        gaps.append("OTel inference counters are for throughput only. Verify the producer, version and units. "
                    "The experimental contract includes cache and reasoning tokens in totals. Inline pricing and cost rules are disabled for this source.")
        for direction in ("input", "output"):
            matches = counters.get(direction, [])
            if not matches:
                gaps.append(f"No {direction} inference total. This direction remains unknown.")
            elif len(matches) > 1:
                gaps.append(f"Ambiguous {direction} inference counters: {matches}. Isolate one producer.")
    token_format = ("mixed" if legacy else "counters") if counters else ("legacy" if legacy else "none")
    return token_format, counters, gaps


def returned_values_coverage(entry: dict) -> dict:
    """Describe local preservation, not backend exhaustiveness or a time window."""
    return {"scope": "backend_returned_values", "local_truncation": False,
            "backend_completeness": "unknown",
            "counts": {key: len(entry.get(key, [])) for key in
                       ("metric_names", "models_seen", "providers_seen")}}


def _groups(label_values, selector):
    groups = []
    for label in TEAM_LABEL_CANDIDATES:
        values = label_values(label, selector)
        if values and len(values) <= 500:
            groups.append({"label": label, "cardinality": len(values)})
    return groups


def _litellm_bindings(entry, label_values):
    """A label on spend may be absent from requests, latency or token counts."""
    bindings = {}
    for metric in entry["metric_names"]:
        if metric.endswith(("_created", "_sum", "_count")):
            continue
        name = metric.replace(".", "_")
        requests = "proxy_total_requests" in name or "litellm_requests_metric" in name
        latency = metric.endswith("_bucket") and (
            "request_total_latency" in name or "llm_api_latency" in name)
        selector = promql_matcher("__name__", "=", metric)
        observed = {}
        if requests or "spend" in name:
            observed["group_labels"] = _groups(label_values, selector)
        if requests or latency or "input_tokens" in name or "output_tokens" in name:
            observed["model"] = _first_label(label_values, selector, MODEL_LABEL_CANDIDATES["litellm"])
        if requests or "remaining_requests" in name:
            observed["provider"] = _first_label(label_values, selector, PROVIDER_LABEL_CANDIDATES["litellm"])
        if observed:
            bindings[metric] = observed
    return bindings


def _first_label(label_values, selector, candidates):
    for candidate in candidates:
        if label_values(candidate, selector):
            return [candidate]
    return []


def _score_bindings(entry, label_values):
    """Keep evaluator dimensions separate from models. Never store evaluator values."""
    bindings = {}
    for metric in entry["metric_names"]:
        if not ("score" in metric or "evaluation" in metric):
            continue
        if metric.endswith(("_sum", "_count", "_created")):
            continue
        selector = promql_matcher("__name__", "=", metric)
        model = next((name for name in MODEL_LABEL_CANDIDATES["evals"]
                      if label_values(name, selector)), None)
        # Retain high counts so a large evaluator population cannot be mistaken
        # for a single scale. The generator limits chart cardinality separately.
        evaluators = []
        for label in EVALUATOR_LABELS:
            values = label_values(label, selector)
            if values:
                evaluators.append({"label": label, "cardinality": len(values)})
        versions = []
        for label in RUBRIC_LABELS:
            values = label_values(label, selector)
            if values:
                versions.append({"label": label, "cardinality": len(values)})
        bindings[metric] = {"model": model, "evaluators": evaluators,
                            "rubric_versions": versions}
    return bindings


def enrich_signal_entry(entry: dict, dialect: str, label_values, sample: str) -> dict:
    """Shared discovery for Grafana and direct-Prometheus checks.

    ``label_values(label, selector)`` must raise on a failed request. Per-metric
    bindings preserve unknown ([]) and ambiguous (>1 candidate) observations.
    """
    observed = {}
    if dialect == "litellm":
        entry["label_bindings"] = _litellm_bindings(entry, label_values)
    elif dialect == "evals":
        entry["score_bindings"] = _score_bindings(entry, label_values)
    if dialect == "otel_genai":
        entry["label_bindings"] = {}
        names = set(entry.get("metric_names", []))
        _, counters, entry["binding_gaps"] = otel_usage_profile(names)
        totals = {m for d in ("input", "output") for m in counters.get(d, [])}
        for metric in entry.get("metric_names", []):
            normalized = metric.replace(".", "_")
            duration = "operation_duration" in normalized and metric.endswith(("_count", "_bucket"))
            tokens = "token_usage" in normalized and metric.endswith("_sum")
            counter = metric in totals
            if not (duration or tokens or counter):
                continue
            selector = promql_matcher("__name__", "=", metric)
            roles = (("model", "provider", "operation", "error", "tool") if duration else
                     ("model", "provider", "agent") if counter else
                     ("model", "provider", "agent", "token_type"))
            # Forge resolves histogram families from their bucket member. A
            # standalone summary must not select the dimension used for prices.
            histogram = metric.rsplit("_", 1)[0] + "_bucket" in names
            bindings, directions = {}, set()
            for role in roles:
                bindings[role] = []
                for cand in OTEL_LABEL_CANDIDATES[role]:
                    vals = label_values(cand, selector)
                    if not vals:
                        continue
                    if (counter or histogram) and role in ("model", "provider"):
                        observed.setdefault(cand, set()).update(vals)
                    if role == "token_type":
                        directions.update(vals)
                    bindings[role].append(cand)
            bindings["group_labels"] = _groups(label_values, selector)
            entry["label_bindings"][metric] = bindings
            required = ("operation", "error") if metric.endswith("_count") else (
                ("token_type", "agent") if tokens else ())
            for role in required:
                if not bindings.get(role):
                    entry["binding_gaps"].append(
                        f"{metric}: no observed {role} label; dependent panels/alerts are omitted.")
            # Keep conflicting labels visible for Forge's ambiguity check.
            if tokens and len(bindings["token_type"]) == 1:
                token_label = bindings["token_type"][0]
                if directions <= {"input", "output"}:
                    entry["token_type_label"] = token_label
                else:
                    bindings["token_type"] = []
                    entry["binding_gaps"].append(
                        f"{metric}: {token_label} has values outside input/output; "
                        "dependent panels/alerts are omitted.")
    # An unrelated evaluation may expose a request model while the usage
    # histogram only exposes response models. Keep the same label as Forge,
    # merging both probes to avoid dropping values between requests.
    for key, candidates in (("model", MODEL_LABEL_CANDIDATES.get(dialect, [])),
                            ("provider", PROVIDER_LABEL_CANDIDATES.get(dialect, []))):
        bound = [cand for cand in candidates if cand in observed]
        for cand in bound or candidates:
            vals = set(label_values(cand, sample))
            vals.update(observed.get(cand, ()))
            if vals:
                entry[key + "_label"] = cand
                entry[{"model": "models_seen", "provider": "providers_seen"}[key]] = sorted(vals)
                break
    groups = _groups(label_values, sample)
    if groups:
        entry["group_labels"] = groups
    entry["discovery_coverage"] = returned_values_coverage(entry)
    return entry


def probe_prometheus(client: GrafanaClient, ds: dict) -> dict:
    """Sonde une datasource prometheus-like : dialectes + noms réels + labels utiles."""
    found = {}
    for dialect, pattern in DIALECT_SIGNATURES.items():
        names = client.prom_metric_names(ds, pattern)
        if names:
            entry = {"metric_names": sorted(names)}
            sample = promql_matcher("__name__", "=~", pattern)
            found[dialect] = enrich_signal_entry(
                entry, dialect, lambda label, match: client.prom_label_values(ds, label, match=match), sample)
    return found


def build_capability_map(client: GrafanaClient, ds_filter: str | None = None,
                         tolerate_datasource_errors: bool = False,
                         org_id: int | None = None) -> dict:
    resolved_org = client.resolve_org(org_id)
    cap = {
        "schema": "grafana-llmops-forge/capability-map",
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "org_id": resolved_org,
        "instance": {
            "url": client.base,
            "version": client.version(),
            "major": client.major_version(),
            "edition": client.edition(),
            "namespace": client.namespace(),
            "apis": {"legacy": True, "resource": client.has_resource_api()},
        },
        "datasources": {"prometheus": [], "loki": [], "tempo": [], "other": []},
        "signals": {},
        "gaps": [],
        "datasource_errors": [],
        "tolerate_datasource_errors": tolerate_datasource_errors,
    }
    all_ds = client.datasources()
    proms = [d for d in all_ds
             if d.get("type") in ("prometheus", "grafana-amazonprometheus-datasource",
                                  "grafana-azureprometheus-datasource")
             or "mimir" in (d.get("type") or "")]
    if ds_filter is not None:
        matches = prometheus_uid_matches(proms, ds_filter)
        proms = [d for d in proms if d.get("uid") in matches]
        if not proms:
            raise GrafanaError(
                404, f"--datasource {ds_filter!r} does not match a Prometheus datasource")
        if len(proms) != 1:
            raise GrafanaError(
                409, f"--datasource {ds_filter!r} is ambiguous; select a UID from {sorted(matches)}")
    for ds in all_ds:
        meta = {"uid": ds.get("uid"), "name": ds.get("name"), "type": ds.get("type"),
                "default": ds.get("isDefault", False)}
        if ds in proms:
            cap["datasources"]["prometheus"].append(meta)
        elif ds.get("type") == "loki":
            cap["datasources"]["loki"].append(meta)
        elif ds.get("type") == "tempo":
            cap["datasources"]["tempo"].append(meta)
        else:
            cap["datasources"]["other"].append(meta)

    healthy_proms = 0
    for ds in proms:
        try:
            signals = probe_prometheus(client, ds)
        except (GrafanaError, SystemExit) as e:
            cap["datasource_errors"].append(
                {"uid": ds.get("uid"), "name": ds.get("name"), "type": ds.get("type"),
                 "status": getattr(e, "status", 0), "message": str(e)})
            if ds_filter or not tolerate_datasource_errors:
                raise
            continue
        healthy_proms += 1
        if signals:
            cap["signals"][ds["uid"]] = signals
            for dialect, entry in signals.items():
                cap["gaps"].extend(f"[{ds['uid']}/{dialect}] {gap}"
                                   for gap in entry.get("binding_gaps", []))
    if proms and not healthy_proms:
        raise GrafanaError(502, "no healthy Prometheus datasource could be probed",
                           repr(cap["datasource_errors"])[:2000])

    for meta in cap["datasources"]["loki"]:
        ds = next(d for d in all_ds if d.get("uid") == meta["uid"])
        try:
            labels = client.loki_labels(ds)
        except (GrafanaError, SystemExit) as e:
            cap["datasource_errors"].append(
                {"uid": ds.get("uid"), "name": ds.get("name"), "type": ds.get("type"),
                 "status": getattr(e, "status", 0), "message": str(e)})
            if not tolerate_datasource_errors:
                raise
            continue
        meta["labels"] = [l for l in labels if l in LOKI_AI_HINT_LABELS] or labels[:20]

    # exemplars : routage métrique → trace configuré côté datasource ?
    for meta in cap["datasources"]["prometheus"]:
        ds = next((d for d in all_ds if d.get("uid") == meta["uid"]), {})
        meta["exemplars"] = client.has_exemplar_link(ds)

    # ------------------------------------------------------------------ Gaps
    dialects = {d for s in cap["signals"].values() for d in s}
    llm_ds = [uid for uid, sig in cap["signals"].items()
              if set(sig) & {"otel_genai", "litellm", "vllm", "tgi", "ollama"}]
    if len(llm_ds) > 1:
        cap["gaps"].append(
            f"{len(llm_ds)} datasources portent des signaux LLM ({', '.join(llm_ds)}) : "
            "la forge n'en utilise qu'une par dialecte. Cibler explicitement avec "
            "--datasource <uid|nom> (ex. prod vs staging).")
    if "recorded" not in dialects and any(
        "otel_genai" in sig and otel_usage_profile(sig["otel_genai"]["metric_names"])[0] == "legacy"
        for sig in cap["signals"].values()
    ):
        cap["gaps"].append(
            "Recording rules de coût absentes : les panels FinOps composent le coût "
            "à la volée (lent au-delà de ~15 modèles). Installer le fichier "
            "prometheus_rules_llmops.yml généré par la forge.")
    if cap["datasources"]["tempo"] and not any(
            m.get("exemplars") for m in cap["datasources"]["prometheus"]):
        cap["gaps"].append(
            "Tempo présent mais aucune datasource Prometheus ne route les exemplars : "
            "configurer exemplarTraceIdDestinations pour cliquer d'un pic de latence "
            "vers la trace correspondante.")
    if not cap["datasources"]["prometheus"]:
        cap["gaps"].append("Aucune datasource Prometheus/Mimir : brancher un backend "
                           "métriques est le prérequis n°1 (voir instrumentation_guide.md).")
    elif not dialects & {"otel_genai", "litellm", "vllm", "tgi", "ollama"}:
        cap["gaps"].append("Prometheus présent mais aucun signal LLM détecté "
                           "(gen_ai_*, litellm_*, vllm:*…) : instrumenter les apps ou "
                           "déployer LiteLLM en passerelle (instrumentation_guide.md).")
    if "otel_genai" in dialects and not cap["datasources"]["tempo"]:
        cap["gaps"].append("Signaux OTel GenAI présents mais pas de Tempo : le tracing "
                           "agents/RAG sera limité aux métriques (pas de vue trace).")
    if not cap["datasources"]["loki"]:
        cap["gaps"].append("Pas de Loki : preuves de journalisation AI Act (Art. 12/26) "
                           "non visualisables dans Grafana.")
    if dialects & {"vllm", "tgi", "ollama"} and not dialects & {"gpu_dcgm", "gpu_smi"}:
        cap["gaps"].append("Inference self-hosted détectée sans métriques GPU : "
                           "déployer dcgm-exporter pour corréler saturation/latence.")
    return cap


def summarize(cap: dict) -> str:
    inst = cap["instance"]
    lines = [f"Grafana {inst['version']} ({inst['edition']}), org {cap['org_id']}, "
             f"API resource: {'oui' if inst['apis']['resource'] else 'non'}"]
    for kind in ("prometheus", "loki", "tempo"):
        n = len(cap["datasources"][kind])
        if n:
            lines.append(f"  {kind}: {n} datasource(s)")
    for uid, sigs in cap["signals"].items():
        for dial, info in sigs.items():
            extra = ""
            if info.get("models_seen"):
                extra = f" : {len(info['models_seen'])} modèle(s) vus"
            lines.append(f"  [{uid}] dialecte {dial}: "
                         f"{len(info['metric_names'])} métriques{extra}")
            coverage = info.get("discovery_coverage")
            if coverage:
                counts = coverage["counts"]
                lines.append("    Valeurs retournées par le backend, sans troncature locale : "
                             f"{counts['metric_names']} métriques, {counts['models_seen']} modèles, "
                             f"{counts['providers_seen']} fournisseurs; exhaustivité backend inconnue.")
            else:
                lines.append("    Couverture de découverte inconnue (ancienne carte); relancer discover.")
    for g in cap["gaps"]:
        lines.append(f"  GAP: {g}")
    for e in cap.get("datasource_errors", []):
        lines.append(f"  DATASOURCE ERROR [{e.get('uid')}]: {e.get('message')}")
    return "\n".join(lines)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="capability_map.json")
    ap.add_argument("--datasource", default=None,
                    help="Restreindre la découverte à une datasource (uid ou nom)")
    ap.add_argument("--org-id", type=int, default=None,
                    help="Override explicite de l'organisation Grafana (sinon /api/org)")
    ap.add_argument("--tolerate-datasource-errors", action="store_true",
                    help="Continuer si une datasource parmi plusieurs échoue; les erreurs "
                         "restent consignées dans la capability map")
    ap.add_argument("--insecure", action="store_true",
                    help="Ignorer la vérification TLS (labs uniquement)")
    args = ap.parse_args()

    if args.org_id is not None and args.org_id <= 0:
        ap.error("--org-id must be a positive integer")
    try:
        client = GrafanaClient(insecure=args.insecure)
        cap = build_capability_map(client, args.datasource,
                                   args.tolerate_datasource_errors, args.org_id)
    except (GrafanaError, SystemExit) as e:
        print(f"[fail] discovery aborted: {e}", file=sys.stderr)
        return 2
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(cap, f, indent=2, ensure_ascii=False)
    print(summarize(cap))
    print(f"\nCapability map -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
