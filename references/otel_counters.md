# Check token throughput during an OpenTelemetry migration

The experimental GenAI inference conventions separate cumulative usage from
per-operation distributions. A producer upgrade can therefore leave a legacy
token chart empty while inference traffic continues. Rediscover the datasource
after an upgrade. Inspect **Inference tokens/s** in the Adoption dashboard and
the `telemetry_gaps` array in `deploy_manifest.json` before updating Grafana.

```bash
python3 scripts/discover.py --datasource my-prometheus-uid --out capability_map.json
python3 scripts/forge_dashboards.py --capability capability_map.json --blueprints adoption --dry-run --review
```

The first command reads Grafana using your configured credentials. The second
builds the review locally. If more than one datasource exposes inference
counters, select one explicitly. Forge omits the combined view.

## Verify the producer before interpreting the chart

The chart describes the [experimental GenAI token metric contract](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-token-metrics.md).
Discovery sees metric names and labels. It cannot certify the producing library,
its version, the instrument type, the unit, or whether cached usage is included.
Record these facts alongside each capture before relying on the chart.

| Evidence to retain | Example or check |
| --- | --- |
| Producer, exact release and mode | [GitHub Agentic Workflows v1.4.15 prerelease](https://github.github.com/gh-aw/blog/2026-12-18-opentelemetry-genai-semantic-conventions/), JavaScript agent runtime, default mode. Record your own SDK, exporter, translation settings and any compatibility switch. |
| Instrument and unit | Check the producer and exported metadata for a monotonic counter measured in `{token}`, cumulative as exposed to Prometheus. The chart applies `rate` and displays tokens per second. A gauge, delta sample or dollar amount requires a different query. |
| Cache and reasoning | Verify a known request with cache usage against its provider counts. Confirm whether the input total already includes cache reads and writes and whether the output total includes reasoning. |
| Ownership and period | Record the single counting layer, workload, datasource UID, UTC bounds and cutover time. Check scrape coverage and resets. |

The example runtime reports only known positive input increments and includes
cache reads and writes once. Verify other producers separately. If a producer
uses exclusive totals or its semantics are unknown, treat the chart as
unverified. Do not compare totals or compensate by adding the subset series.

## What contributes to the chart under that contract

| Metric under `gen_ai.client.inference.usage.` | Use |
| --- | --- |
| `input_tokens` | Input rate, including prompt cache reads and writes. |
| `output_tokens` | Output rate, including reasoning tokens. |
| `cache_read.input_tokens` and `cache_write.input_tokens` | Input subsets. Never added to the total. |
| `reasoning.output_tokens` | Output subset. Never added to the total. |

For example, 23 input tokens including 8 cached, and 6 output tokens including
2 reasoning tokens, represent 29 tokens. The two chart lines remain separate.
Each query takes a rate per series before aggregation to handle counter resets.
Rates require enough samples in the selected window. An absent series cannot
establish zero use.

Forge preserves the metric names returned by Prometheus. It recognizes dotted
and underscore-separated names, exporter namespaces, and optional `_token`
and `_total` suffixes. The resolver rejects duplicate names for a direction and
incompatible client namespaces. A single metric can still contain overlapping
SDK and gateway series. Choose one instrumentation layer before aggregation.
Discovery cannot detect this overlap from names alone.

## What happens when both formats exist

| Observed signals | Result |
| --- | --- |
| Only the legacy `gen_ai.client.token.usage` histogram | Existing direction-label queries and pricing eligibility checks apply. |
| Inference counters with one or both totals | Show the observed directions. An absent direction remains unknown. |
| Both formats, including a partial migration | Use only inference counters. Warn about the ignored legacy histogram. Never fill a gap with older samples. |
| Only cache or reasoning subsets alongside the legacy histogram | Omit throughput and inline costs. Identify the missing totals in the gaps. |

During a rolling migration, the counter chart can exclude producers still on
the old format. Confirm the transition window and coverage independently.
Older capability maps lacking per-metric bindings can show counter totals
without a model, team or agent breakdown.

For **disjoint periods**, retain separate v2 maps, for example `before.json`
for 09:00 to 10:00 UTC and `after.json` for 11:00 to 12:00 UTC on the same day.
Use the same Grafana instance, namespace, organization and datasource selection.
Keep the transition outside both windows. Run the [offline diff](telemetry_diff.md).

```bash
python3 scripts/telemetry_diff.py before.json after.json --out-dir migration-review
```

Inspect the old and new queries separately in their respective Grafana windows,
keeping each rate lookback inside its window. The diff compares generated
configurations. It neither filters historical samples nor verifies that periods
are disjoint. A discovery timestamp alone cannot establish measurement bounds.
Prometheus can retain old metric names after a cutover. If either map is mixed,
isolate the producers at the source and recapture before comparing. Keep the
original maps intact.

These counters cannot establish the billable price of each token class. Forge
does not generate inline prices, price recording rules or a budget from them.
Separately reported gateway spend or an eligible recorded cost may still supply
FinOps. Review existing recording rules and the proposed budget alert action
before deployment. The local review makes no remote changes.

## Reproduce the checks

```bash
python3 tests/otel_counters_invariants.py
python3 tests/otel_counters_invariants.py --promtool /path/to/promtool
```

The optional second command tests dual emission in Prometheus using synthetic
rates of 23 input and 6 output tokens per second. It adds cache, reasoning and
legacy samples to check that the generated queries avoid double counting.

This implementation follows the experimental counter names in the
[GitHub Agentic Workflows migration guide](https://github.github.com/gh-aw/guides/opentelemetry-genai-migration/)
and the [OpenTelemetry token metric design](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/non-normative/token-metrics-design.md).
Check your producer version and the meaning of its counters before deployment.
