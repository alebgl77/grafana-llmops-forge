<img src="docs/identity/cover.jpg" width="100%" alt="Grafana LLMOps Forge. Explore LLM spend by team, cost per request and model mix."/>

# Grafana LLMOps Forge

**What breaks if you change your LLM telemetry?** Compare two discovery maps
to see which Grafana panels, alerts and cost estimates would change. Forge
also builds dashboards and alerts from the metrics your datasources expose.

In the [paired example](#compare-two-runs), spend drops from **$0.38 to $0.37**.
Only 36 of 40 tasks still meet quality and latency requirements, down from 38.
Each successful task now costs **2.78% more**. [Reproduce the decision](#review-a-change-before-deployment).

[Local Grafana demo](#local-grafana-demo) · [Use your own Grafana](#use-your-own-grafana) · [Compare two runs](#compare-two-runs) · [Seven dashboards](#the-seven-blueprints) · [Download the skill](../../releases) · [Français](docs/README.fr.md)

**Try the FinOps dashboard offline.** From the repository root, run this with
Python 3.9 or later. No Grafana instance, token or package install is needed.

```bash
python3 scripts/forge_dashboards.py --selftest --blueprints finops
```

This works on [v2.0.5](../../releases/tag/v2.0.5) and `main`. Inspect
`selftest_output/finops.json`. On **`main`**, append `--review` to open
the six panels' queries and units in `selftest_output/review.html`.
The HTML review, comparison and commands in the next section require
a checkout of `main`. They are absent from v2.0.5.

The example uses synthetic native spend. Its coverage is `native_upstream_unverified`
because Forge cannot tell whether the feed includes every charge. The offline review
shows configuration. The screenshot below comes from Grafana running the demo.

<div align="center"><img src="docs/assets/dashboard-finops.png" alt="Executive FinOps dashboard rendered in Grafana 12.4.9 with synthetic LLM telemetry" width="100%"/>
<sub><i><b>Live Grafana 12.4.9 capture</b> rendered from the repository demo stack with synthetic LLM telemetry. The Executive FinOps view shows spend, daily run rate, cost per request, token throughput, team spend and model mix.</i></sub></div>

On a live datasource, the team breakdown needs native spend with a group label.
The cost per request panel needs a request count from that same datasource.
[See how Forge chooses a cost source](#cost-that-scales).

## Review a change before deployment

Run the following command on `main` with Python 3.9 or later.

```bash
python3 scripts/pr_report.py --demo
```

The example shows **BLOCK** and exits successfully. It contains four independent
synthetic inputs. One migration loses a dashboard, 11 panels and the budget
alert. Its old usage histogram has been replaced by counters that cannot
establish billable cost. None of these examples queries Grafana.

| Question | How to investigate |
| --- | --- |
| Which measurements will disappear? | [Diff two discoveries](references/telemetry_diff.md) and review the changed queries. |
| Did the collector change token accounting? | [Inspect GenAI inference counters](references/otel_counters.md). Cache and reasoning are subsets. |
| Do attempts agree across systems? | [Reconcile provider, gateway and telemetry amounts](references/reconciliation.md), including retries and failures. |
| At what volume could GPUs cost less? | [Test hosting assumptions](references/hosting.md) against capacity and success rates. |
| Can the change pass CI? | [Run the GitHub Action or CLI](references/pr_report.md) with your own inputs. The gate rejects regressions and insufficient evidence. Hosting remains informational. |

![Independent inputs to the PR checks, GPU scenario and local dashboard generation](docs/assets/decision-workflow.svg)

## Use your own Grafana

Set `GRAFANA_URL` and `GRAFANA_TOKEN` in your environment. Start with discovery
and a local preview. Review the generated queries and any instrumentation gaps
before [writing to Grafana](#what-it-touches-and-how-to-back-it-out).

```bash
python3 scripts/discover.py --out capability_map.json
python3 scripts/forge_dashboards.py --capability capability_map.json --dry-run --with-alerts --review
```

Open `generated_dashboards/review.html` and check the proposed budget action.
The file is self-contained and includes query text and any declared inventory shown
on the dashboards. Keep it with your private exports. Use a dedicated output
directory. Each successful generation lists its files in `export_sha256`.
Previously tracked, unmodified files that have become obsolete are retired.
Review `preserved_local_edits` and `skipped_blueprints`. Explicitly requested
but unavailable dashboards fail before deployment. An unsuccessful invocation
can leave a prior export in place. Check the exit status before publishing.

[Capture the prior state](docs/snapshot.md) in a new private directory and
review the proposed changes before deploying. For multiple organizations,
use the same explicit `--org-id` for generation and deployment.

```bash
python3 scripts/grafana_client.py --snapshot generated_dashboards/deploy_manifest.json --out-dir ../forge-snapshot-001
```

To deploy the selected dashboards and alerts, then capture their rendering, run

```bash
python3 scripts/forge_dashboards.py --capability capability_map.json --blueprints auto --deploy --with-alerts
python3 scripts/visual_audit.py --dashboards generated_dashboards
```

`visual_audit.py` captures PNGs and, with Playwright, pre-scans the DOM. It does
not call a vision model or judge the dashboard's meaning. A human or vision-capable
agent must inspect the captures before calling the result visually verified.

Multi-org deployments can pin `--org-id <id>` on discovery, forge and visual
audit. Use `--uid-scope <tenant-or-folder>` when deploying the same blueprints
to multiple folders; omitting it preserves all historical UIDs. Discovery is
fail-closed on datasource errors; `--tolerate-datasource-errors` only tolerates
an unhealthy datasource when another one is healthy and records the error.
Deployment writes a v2 manifest with `success|partial|failed`; `--best-effort`
changes only the exit code. Visual audit likewise remains `failed` when an
expected capture is absent, even when `--allow-empty` explicitly permits exit 0.

<details>
<summary><b>Compatibility, installation formats and visual guides</b></summary>

[![CI](https://img.shields.io/github/actions/workflow/status/alebgl77/grafana-llmops-forge/ci.yml?branch=main&label=CI&logo=githubactions&logoColor=white)](../../actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.9%2B%20·%20stdlib%20only-3776AB?logo=python&logoColor=white)](#-security-model)
[![Zero deps](https://img.shields.io/badge/dependencies-0-3fb950)](#-security-model)
[![Grafana](https://img.shields.io/badge/Grafana-9%20→%2013%2B%20·%20OSS%20·%20Cloud%20·%20Enterprise-F46800?logo=grafana&logoColor=white)](references/grafana_api_compat.md)
[![Agent Skill](https://img.shields.io/badge/format-Agent%20Skill%20(open%20standard)-d2a8ff)](https://agentskills.io)
[![EU AI Act](https://img.shields.io/badge/EU%20AI%20Act-observability%20mapped-2ea043)](references/eu_ai_act_observability.md)
[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Forge works with Prometheus-compatible sources including Thanos, Mimir,
VictoriaMetrics and AWS AMP. It exports portable rules and a `PrometheusRule`
manifest for Kubernetes. Dashboards default to English. Use `--locale fr` for
French and `--framework` to choose EU AI Act, ISO/IEC 42001 or NIST AI RMF
evidence. Provider origin alone cannot establish processing or storage location.

[Animated workflow](docs/assets/banner.gif) · [Static banner](docs/assets/banner.svg) · [Six animated visual guides](docs/ANIMATED_VISUALS.md) · [FAQ](#faq)

</details>

## Why this is different

Most "LLM dashboards" are static JSON that assume your metric names. This is a **forge**:

1. **Discovery-first, never assume.** `discover.py` probes your datasources and captures the *actual* metric names present (OTel exporters disagree on suffixes: `_seconds`, `_token`, `_total`). Panels are generated from discovered signals. Discovery alone does not guarantee data for every time range; live query and rendering checks remain necessary. Missing signals become an **instrumentation gap report** with exact configs, not empty panels.
2. **Four telemetry dialects, one mental model.** OpenTelemetry GenAI (`gen_ai_*`), LiteLLM gateway (`litellm_*`, native USD spend), inference engines (`vllm:*`, `tgi_*`), GPU (`DCGM_*`). Each blueprint is translated into whatever you actually emit.
3. **Where cost comes from.** Forge prefers recorded totals, then native spend, then standard input and output prices from the **33-model registry**. The estimates exclude cache discounts and long-context tiers. Check registry age and coverage before using them for a budget.
4. **Governance is observable.** The EU AI Act dashboard maps articles (12, 26§6, 50, 73) to live signals: logging evidence, retention posture, incident watch, an auto-built model inventory with provider-origin and GPAI flags, and the post-Digital-Omnibus timeline. A separate optional deployment inventory shows declared processing/storage locations; absent declarations remain unknown.
5. **Capture first, review explicitly.** After deployment, `visual_audit.py` captures dashboards and panels with the native Grafana renderer or Playwright fallback; Playwright also pre-scans DOM error markers. An optional, separate human or vision-capable agent review uses the checklist to assess scale plausibility, empty panels and cross-panel coherence. That reviewer can guide up to two remediation rounds. Captures and a successful API response alone do not establish semantic correctness.

<div align="center"><picture><source media="(prefers-reduced-motion: reduce)" srcset="docs/assets/architecture.svg"><img src="docs/assets/architecture.gif" alt="Observed signals and pricing feed seven blueprints, deployment and exports, then capture and separate review" width="100%"/></picture>
<sub><i>Animated diagram of inputs, scripts and generated artifacts. Capture and review are distinct steps. <a href="docs/assets/architecture.svg">Static version</a>.</i></sub></div>

## The seven blueprints

| Dashboard | Answers | Key panels |
|---|---|---|
| 💰 **Executive FinOps** | *What does AI cost, where, is it drifting?* | spend/day, cost/request, **provider-origin split 🇪🇺🇺🇸🌏**, per-team spend, top models, unpriced-models watchlist |
| 🛡 **Gateway Operations** | *Are we meeting SLOs right now?* | availability, p50/p95/p99, **TTFT**, errors by type, provider rate-limit headroom, `$model` variable |
| 🤖 **Agents & RAG** | *What do our agents do, where do they fail?* | invoke/tool rates, per-tool errors, tokens per agent, embeddings latency, **TraceQL panel** (Tempo) |
| 📈 **Adoption** | *Who actually adopted what?* | active teams, **new adopters (7d)**, model mix over time, top token consumers (shadow AI shows up here) |
| ⚡ **Inference (self-hosted)** | *Do our GPUs hold, at what cost vs API?* | vLLM TTFT/TPOT, queue, **KV-cache saturation**, preemptions, GPU util/VRAM, API-price benchmark table |
| ✅ **Quality & Evals** | *Is the output any good, and is it drifting?* | eval score p50/p10, score per model, guardrail blocks, eval volume (a system can be green on latency and wrong on content) |
| ⚖ **Governance Evidence** | *What do we show an auditor?* | the same telemetry read against **EU AI Act, ISO/IEC 42001 and NIST AI RMF** (`--framework`): regulatory timeline, logging evidence, **auto model inventory**, provider-origin split, declared deployment locations, incident watch |

Signal-dependent blueprints materialize only when their inputs are detected; governance also reports gaps. Empty results remain possible after discovery and must be checked on the target instance.

*New adopters (7d)* counts named entities active in the last seven days that were
inactive or unobserved in the preceding seven. Returns count, departures do not
cancel arrivals. If either window has no usable counters, the panel returns no data.
Partial history can still overstate arrivals. The model chart shows requests per second.

<div align="center"><picture><source media="(prefers-reduced-motion: reduce)" srcset="docs/assets/governance-crosswalk.svg"><img src="docs/assets/governance-crosswalk.gif" alt="Each observed signal is highlighted alongside its indicative references in three governance frameworks" width="100%"/></picture>
<sub><i>Row-by-row reading of the same signals across three frameworks, not a transfer or certification. <a href="docs/assets/governance-crosswalk.svg">Static version</a>.</i></sub></div>

Plus **provisioned SLO alerts** built the way SREs expect them: **multi-window burn-rate** on the error budget (5m/1h page, 30m/6h ticket, `--slo-target`), telemetry-signal-lost (with `noDataState: Alerting`, because the alert that catches a dead pipeline must not go quiet when the pipeline dies), daily budget breach, TTFT p95, vLLM KV-cache saturation, and eval-score drop.

Burn alerts evaluate the current instant result of both lookback windows. Recovery removes the firing result and follows `noDataState: OK`; historical firing samples do not keep the rule active. No traffic or absent burn inputs also follow that policy; the separate telemetry-signal-lost rule detects missing traffic.

### Cost that scales

After upgrading, **run discovery again** to bind model and provider labels to
the relevant OTel histograms. Token sums with directions outside `input` and
`output` are excluded from inline pricing and recording rules. The same
`--datasource` selector works in discovery and generation, with exact UID
precedence over a unique name.

An explicit `--registry` must be readable and valid. Otherwise Forge stops before
deployment. Without it, Forge looks beside the capability map, then uses the
bundled registry. Declared units must be USD per million tokens. The manifest's
`registry` field reports the review date and age independently of coverage.
Over 30 days triggers a warning. A price for just one token direction contributes
to a subtotal and cannot enable the budget alert. Cost per request is undefined
when the request rate is zero or missing.

Financial selection is independent of the operational dashboards: `--cost-mode auto` prefers the exact total metric `llm:cost_usd_per_second`, then native LiteLLM spend, then OTel tokens × registry prices. Candidates are resolved across all Prometheus datasources. If several sources have the same priority, financial generation/deployment stops before remote writes; pass `--datasource <UID|unique name>` to forge or repeat discovery with that selector. `--cost-mode inline` ignores recorded totals but retains native-spend priority. `--cost-mode recorded` requires the discovered total; `:input`/`:output` components alone are insufficient.

FinOps and its budget alert use the selected datasource. A cost/request ratio is omitted when that datasource lacks a request signal. Native spend is not an audited invoice, and recorded costs retain their upstream provenance; neither is attributed to the local price registry or Artificial Analysis. Missing native/recorded monetary series stay absent, and the budget alert uses Grafana's `NoData` state to report unknown cost. The dashboard description and deployment manifest expose the selected UID, mode and status; discovery does not establish current data availability.

Discovery preserves every metric name, model and provider value returned by the backend, with deterministic ordering and counts in `discovery_coverage`. This establishes **no local truncation**, not backend exhaustiveness: backend warnings, time scope and pagination are not certified. Inline estimates expose fully priced, partially priced and unpriced model counts in FinOps, CLI diagnostics and `financial_source.coverage`. Missing prices make the amount an explicit **subtotal** and omit the budget alert. Older maps without consistent coverage metadata still produce estimates limited to listed models; re-run `discover.py` before enabling their budget. Even an eligible inline budget only covers returned models. A valid zero price counts as priced.

Inline composition is capped at **40 models with usable prices**. Above that limit, no monetary subtotal or budget is generated: select the financial datasource with `--datasource`, generate and load its recording rules, then repeat discovery and forge. All priced models supplied to the rule generator are retained, including beyond 60 models. Recorded queries are shorter, but execution cost still depends on series count and time window. A native or external recorded amount has unverified upstream coverage. Forge marks incomplete recording rules with `llm:forge_cost:incomplete`. On rediscovery a known subtotal cannot enable a global budget. Review the coverage again when models change.

Registry pricing requires an exact normalized ID or declared alias, with a validated date suffix accepted only against an exact base identity. Substring lookalikes remain unpriced. Inline monetary totals require at least one priced counter component to be calculable: complete telemetry absence stays unknown, while observed zero usage remains zero. If only one direction is available, the existing zero-fill policy for missing directions remains; this does not establish complete spend. Recorded cost joins remove source `region`/`vendor` dimensions before attaching registry provider-origin labels, avoiding duplicate output series when deployments span regions.

With `--deploy --with-alerts`, an ineligible budget also pauses an existing Forge budget in the resolved organization and folder. Forge checks its deterministic UID, rule group and ownership labels before updating only `isPaused`; an absent budget is not created. The manifest records `budget_alert.action`, `result` (`paused`, `already_paused`, `absent` or `failed`) and the coverage reason. Alert resource counts include this maintenance operation, including confirmed absence or an already paused rule. A collision or unconfirmed HTTP response makes the deployment partial/failed. Generation, dry-run and deployments without `--with-alerts` do not perform this check. When coverage becomes eligible again, Forge updates the budget while preserving its existing pause (`upserted_paused`): review the coverage and resume it explicitly in Grafana. Other SLO pause behavior is unchanged.

### Provider origin and declared deployment locations

The registry field and Prometheus label `region` remain compatible and describe **provider origin**. They establish neither processing nor storage location. Governance always includes a separate deployment panel: locations default to **unknown**. Optionally pass `--deployment-inventory ../instance/deployment_inventory.json`, keeping real inventory outside the packaged skill. A US-origin model can have declared processing in France; both facts are shown separately.

The local JSON format is strict version 1, limited to **1 MiB / 500 records**. Each deployment has its own unique ID; several deployments may use the same model. Exact model matches only mean `observed_in_capability_map`. Locations, endpoints, evidence references and dates remain declarations without independent checks. References are plain text, never links or fetched documents. Validation occurs before price fallback, cache writes or Grafana access, including dry runs. An inventory can cover several datasources: validate against the full capability map, then render only the `--datasource` selection.

See the [field contract and local-path restrictions](docs/deployment_inventory.md) and [synthetic example](docs/deployment_inventory.example.json). The deployment manifest records scope and bounded declaration counts, including `records_with_observed_model`; it does not copy endpoint hosts or evidence references.

OTel pricing and generated rules remain independent of that financial choice. When discovery finds OTel GenAI signals, token counters, a model label, and usable prices, the forge writes `prometheus_rules_llmops.yml`: prices become series (`llm:price_input_usd_per_token{model=...}`) and cost becomes one recorded metric joined by vector matching. An explicitly requested Artificial Analysis fallback can still price those OTel artifacts while FinOps displays native spend. The manifest's `recording_rules.datasource_uid` identifies their target separately from `financial_source.datasource_uid`. Load the rules into that Prometheus and repeat discovery to make the recorded total a candidate. Without rules or native spend, on-the-fly composition is useful to bootstrap and becomes expensive past ~15 models.

<div align="center"><picture><source media="(prefers-reduced-motion: reduce)" srcset="docs/assets/pricing-flow.svg"><img src="docs/assets/pricing-flow.gif" alt="Alternative financial sources: recorded cost, native spend or inline estimate; only one source is selected" width="100%"/></picture>
<sub><i>Three alternative paths shown in priority order. Costs from separate datasources are never combined. <a href="docs/assets/pricing-flow.svg">Static version</a>.</i></sub></div>

## Compare two runs

**Does spending less mean paying less per successful task?** Try the experimental
offline comparison on `main` with [40 synthetic tasks](references/comparison.example.json).
A task counts as successful if it passes an external quality check and meets the deadline.

```bash
python3 scripts/compare_runs.py references/comparison.example.json --out-dir comparison
```

Open `comparison/comparison.html`. The baseline spends **$0.38 for 38 successes**.
The candidate spends **$0.37 for 36**. Three tasks regress and one recovers.
The candidate costs **2.78% more per success**. At 36 successes it breaks even
at $0.36 and must spend less to beat the baseline. At $0.37 it needs 38 successes.

Follow the [input guide](references/comparison.md) to supply reported API costs
for every attempt, including failures and retries. Missing measurements or
mismatched tasks yield an indeterminate verdict. The CLI also writes
`comparison/comparison.json`. Add `--gate` to exit with code 1 on unfavorable
or indeterminate results. The example exits 0 by default and 1 with `--gate`.

<a id="try-it-in-60-seconds-no-grafana-needed"></a>

## Local Grafana demo

**Why can 29 tokens look like 87?** [Replay a generation and two reads](docs/token-accounting.md)
with `python demo/token_accounting.py`. This offline example needs only Python.

With Docker Compose, Make, Bash, curl and Python 3 installed, run the demo
from a clean checkout in a shell without Grafana or Prometheus overrides.

```bash
make demo
```

Open [Grafana on localhost](http://localhost:3000) with the demo credentials
`admin` / `admin` and look in **AI Observability**. The stack includes
Prometheus and a synthetic LLM metrics emitter. Forge discovers these signals,
deploys the applicable dashboards and alerts, and loads the cost recording rules.

Use `make shots` to capture panels if a renderer or Playwright is available.
When finished, `make demo-down` removes the demo containers, volumes and
generated demo files.

## Quick start

<details>
<summary><b>As an Agent Skill (Claude, or any agentskills.io-compatible agent)</b></summary>

Drop the folder into your skills directory, or download the packaged `.skill` from [Releases](../../releases); it is built by CI from these sources and published with its checksum, never committed as a binary. Then just talk:

> *"Audit my Grafana at https://grafana.internal and deploy whatever makes sense, then prove it visually."*

The skill guides discovery → registry refresh → blueprint selection → deploy → capture.
If a human or vision-capable agent performs the separate review, it records a
visual verdict and can guide remediation. Otherwise, visual review remains
**not performed**. Instrumentation gaps are reported with exact configs.
</details>

<details>
<summary><b>As a standalone CLI (no AI required)</b></summary>

Pure Python 3.9+ stdlib. No pip install. [Use your own Grafana](#use-your-own-grafana) covers discovery, local preview, deployment and capture. Visual review is a separate step. `--dry-run` writes JSON without touching your instance; `--selftest` renders all seven blueprints offline from a simulated capability map.

Unknown or officially unpriced detected models can use an explicit third-party
fallback:

```bash
export ARTIFICIAL_ANALYSIS_API_KEY="..."
python3 scripts/forge_dashboards.py --capability capability_map.json \
  --pricing-fallback artificial-analysis --dry-run
```

It is off by default. Only the fixed Artificial Analysis Free endpoint is
called, only for detected models that need a price, and only the
`ARTIFICIAL_ANALYSIS_API_KEY` environment variable is accepted. The key is not
logged or written. Results are median multi-provider estimates, marked and
attributed in dashboards and recording-rule labels, with a 24-hour atomic
overlay in `model_registry.artificial-analysis.cache.json` next to the
capability map. It never contains the merged registry. Official pricing always
wins. See [pricing provenance](references/pricing_provenance.md).
</details>

<details>
<summary><b>No LLM telemetry yet?</b></summary>

Run discovery anyway. You'll get a prioritized gap report, and [`references/instrumentation_guide.md`](references/instrumentation_guide.md) contains copy-paste configs ordered by value/effort: **LiteLLM gateway (~30 min → native USD spend)** → OTel GenAI SDK setup → vLLM/TGI scrape → dcgm-exporter → Loki retention for AI-Act evidence.
</details>

## How this is verified

Every defect found in this project so far has been **silent**: a model billed at
another model's price, a regex that parsed everywhere except against the real
engine, an `or` that dropped half the cost, an alert that stayed quiet exactly
when its subject failed, a datasource setting that skewed every `rate()`. None
crashed anything. All produced a plausible, wrong dashboard. That is the
failure mode that matters in observability, and the reason for these test
layers:

| Layer | What it checks | Execution |
|---|---|---|
| Offline harness, four simulated instance topologies | structure, regressions, escaping, cardinality, packaging, supply chain | CI: `tests/audit_harness.py` |
| Live query check against a real Prometheus | queries that error or unexpectedly return no data | CI: `tests/live_query_check.py` |
| Value invariants | ordered quantiles, bounded ratios, converging cost paths | CI: `tests/value_invariants.py` |
| End-to-end deploy on the demo stack | deployment APIs, dashboard retrieval and alert lifecycle on real Grafana | CI `e2e` job; no renderer or vision review |
| Rendering capture and DOM precheck | expected PNGs, HTTP failures and browser error markers | Operator-run `scripts/visual_audit.py`; capture failure paths are tested offline in CI |
| Semantic visual review | readability, scale plausibility and cross-panel interpretation | Separate human or vision-capable agent using `references/visual_verification.md`; not run in CI |

CI runs the automated query, invariant, deployment and offline capture-contract
checks on pushes to `main` and on pull requests. It does not capture every live
dashboard or run a vision model. In the capture manifest, `audit_status: success`
means the capture/precheck completed; it is not a semantic review verdict.
Report deployment, capture and visual-review status separately. The forge
runtime makes no third-party calls by default; CI downloads test tools and
pinned container images.

## What it touches, and how to back it out

Forge can create or reuse the **AI Observability** folder, overwrite dashboards
by UID, and create, update or pause alert rules. A deterministic UID does not
protect manual changes. Forge has no remote delete command.

1. Generate a dry run with the intended organization, folder and UID scope.
   [Take a read-only snapshot](docs/snapshot.md) of the affected resources.
   Resolve any apparent ownership conflict or unexpected absence before writing.
2. Keep the snapshot private. After deployment reconcile the actual manifest and
   live UIDs with the plan. Grafana can change between the reads and writes.
3. To undo an update, restore the previous dashboard version or saved rule
   through your organization's provisioning process. Check pause state and queries.
   Review newly created UIDs separately with their owners. Deleting a folder
   by title can destroy unrelated resources and cannot restore prior versions.
4. Prometheus rules have their own lifecycle. Restore the previous file and
   reload it through your normal configuration process.

**What leaves your network: nothing by default.** The scripts talk only to your
Grafana, which talks to your own Prometheus, Loki and Tempo. The explicit
`--pricing-fallback artificial-analysis` exception sends authenticated GET
requests to `https://artificialanalysis.ai/api/v2/language/models/free`; it can
be skipped entirely. No Grafana data, including detected model names, is sent
in the request: model matching happens locally against the unfiltered paginated
catalog. The bundled registry works offline.

**What an agent sees.** Used as a skill, Claude reads the capability map, which
contains metric names, model names, and team or service label values from your
instance. That is organisational metadata entering an LLM context; if your policy
forbids it, run the scripts as a plain CLI; they are self-contained and need no
model at all.

## 🔒 Security model

Skills execute code, and [a 2026 Snyk audit found 36% of published skills had at least one flaw](https://github.com/obviousworks/Claude-AI-skills-collection-2026#security). This repo is designed to be auditable in one sitting:

- **Zero dependencies.** Python 3.9+ stdlib only (`urllib`, `json`, `hashlib`). Playwright is *optional*, only for the visual-audit fallback.
- **Least privilege.** Works with an Editor service-account token. Alert provisioning degrades gracefully on 403 (exports JSON for manual import).
- **No secret leakage.** Grafana credentials and the optional Artificial Analysis key are never logged, embedded in dashboards, persisted, or placed in URLs.
- **No prompt-content capture.** `gen_ai.input/output.messages` stay off by default; the docs treat enabling them as a GDPR decision, not a flag.
- **Scoped updates.** Deterministic UIDs and [read-only snapshots](docs/snapshot.md) support review and manual recovery.
- **Offline-testable.** `--selftest` + `tests/audit_harness.py` (4 simulated instance topologies plus regression tests) runs with zero network, `tests/live_query_check.py` executes every generated query against a real Prometheus, and the demo stack gives a full end-to-end deploy. That's the CI; the badge above is the live workflow status.
- **Live checks fail closed.** HTTP/transport errors, malformed responses, non-finite samples after the bounded startup wait, and zero checked expressions fail the query gate. Only specific conditional burn alerts, the 7-day adopter comparison, and the tool-error panel before any failed tool call may legitimately return no series. Supported Grafana CI jobs also exercise burn recovery with a controlled datasource; promtool tests independently validate the PromQL arithmetic.

## Language

Dashboards, alert rules and recording rules are generated in **English**.
`--locale fr` renders them in French; other languages are a JSON file in
`references/locale.<code>.json` away, with no change to the blueprint code.

## Repo layout

```
SKILL.md                      # agent playbook (7-phase pipeline, doctrine, pitfalls)
scripts/
  grafana_client.py           # universal client: OSS/Cloud/Enterprise, legacy + K8s-style APIs
  discover.py                 # capability map: real metric names, dialects, gaps
  forge_dashboards.py         # 7 blueprints × detected dialect, cost engine, alerts
  compare_runs.py             # offline comparison of cost per successful task
  comparison_report.py        # standalone HTML comparison report in English or French
  visual_audit.py             # render/Playwright capture + DOM pre-scan for vision review
references/
  model_registry.json         # 30+ models: $/1M in·out·cached, context, provider origin, GPAI
  locale.fr.json              # label translations (--locale fr)
  ai_governance_frameworks.md # crosswalk: EU AI Act × ISO/IEC 42001 × NIST AI RMF
  query_library.md            # PromQL/LogQL/TraceQL per dialect, anti-patterns
  dashboard_blueprints.md     # panel-by-panel specs + optional extensions
  instrumentation_guide.md    # exact configs to close each gap
  eu_ai_act_observability.md  # article → signal → panel mapping, deployer checklist
  visual_verification.md      # vision checklist, failure signatures → fixes
  grafana_api_compat.md       # 3 API generations, editions matrix, schema v2 notes
demo/                         # docker-compose stack: Grafana + Prometheus + synthetic LLM emitter
tools/package.py              # builds the .skill reproducibly and verifies it matches sources
tests/live_query_check.py     # runs every generated query against a real Prometheus
tests/value_invariants.py     # checks the numbers agree with each other, not just exist
tests/audit_harness.py        # offline checks across 4 instance topologies + regressions
```

## FAQ

**Can I use Forge with an existing Grafana setup?** Forge works with self-hosted Grafana OSS, Enterprise and Grafana Cloud. It can reuse supported OpenTelemetry, LiteLLM and vLLM metrics. If you already use Grafana Cloud AI Observability, inspect the discovered signals and compare the generated panels with your existing dashboards before deployment.

**Does it overwrite my existing dashboards?** A matching UID in the target folder can be overwritten, including local customizations. Review the [snapshot](docs/snapshot.md) before deploying.

**Grafana Cloud?** Yes. Cloud is auto-detected; the image renderer is built in, so rendering capture is available without a local renderer. Semantic review remains separate.

**My models aren't in the registry.** They appear in an "unpriced models" panel instead of being billed wrong. Add a price or alias to `model_registry.json`, or explicitly opt in to `--pricing-fallback artificial-analysis`. The fallback accepts only a unique exact normalized ID, slug, name, or alias match. Ambiguous, absent, null, or failed responses stay unpriced.

**Can I publish the generated dashboards?** Yes: `--export-portable` emits JSON with `__inputs`/`${DS_PROMETHEUS}` placeholders, the format grafana.com/dashboards requires.

**Multiple Prometheus (prod + staging)?** Financial sources at the same priority are ambiguous: the forge refuses a silent choice. Pin discovery or forge with `--datasource <UID|unique name>`; costs from separate datasources are never added together.

**Multiple orgs or folders?** Pin the Grafana organization with `--org-id` and
give each independently managed folder a stable `--uid-scope`. The forge
refuses to overwrite an existing dashboard UID found in another folder.

**Is the governance dashboard legal advice?** No, and it says so on the dashboard. It is the *evidence layer* your counsel or auditor will ask for: the logging continuity, model inventory and incident trail that ISO 42001 Stage 2, NIST MANAGE 4.1 and AI Act Art. 12 all want to see. It proves monitoring happened; it does not prove a management system exists, and `references/ai_governance_frameworks.md` is explicit about both halves.

## Roadmap

**Make every AI change a decision you can defend.** The proposed direction is reproducible operational decisions for European enterprises on self-hosted Grafana, using their existing telemetry and evaluation tools.

These are planned horizons, with evidence gates rather than release dates:

- **H0 · Trusted foundations:** interpretable measurements, explicit gaps and read-only configuration diffs.
- **H1 · Compare a change:** cost per successful task at explicit quality and latency criteria, including a reasoned refusal when evidence is insufficient.
- **H2 · Ship with evidence:** portable promotion dossiers and checks consumed by the customer's existing CI and provisioning tools.
- **H3 · Rehearse the next migration:** executed migration tests or clearly labeled sensitivity scenarios, after the earlier workflow proves useful.

**v2.0.5** is the released baseline and predates the [experimental comparison](#compare-two-runs)
on `main`. H0 and H1 still need validation on a real workload. The promotion
dossier and migration rehearsal remain proposals.

Read the [canonical roadmap](ROADMAP.md) or its [French translation](docs/ROADMAP.fr.md) for the future demonstration, scope and pass/fail criteria.

## Support

Issues and discussions are the place for bugs and questions; I read everything. If your organisation needs this wired into a real platform (multi-tenant Grafana, AI Act evidence pack for an audit, FinOps governance across business units), I do that professionally: [ia-b2b.fr](https://ia-b2b.fr).

## Contributing

Model prices drift quarterly, so **registry PRs are the most valuable contribution** and take 2 minutes ([guide](CONTRIBUTING.md)). Dialect additions (new gateway/engine signatures) are second. `python3 tests/audit_harness.py` must stay green.

## Author

Built and maintained by **[Alexandre Beguel](https://github.com/alebgl77)**, Agentic AI Architect and external CAIO based in Paris. He works on production GenAI, LLMOps, LLM FinOps and evidence-first AI governance. [beguel.com](https://beguel.com/) · [LinkedIn](https://www.linkedin.com/in/beguel/) · [Profile in English, French and Spanish](https://alebgl77.github.io/)

<div align="center">
<sub>Built with the <a href="https://agentskills.io">Agent Skills</a> open standard · works in Claude Code, Claude.ai, Cowork, and as a plain CLI.<br/>
If this saved your platform team some time, a ⭐ helps others find it.</sub>
</div>
