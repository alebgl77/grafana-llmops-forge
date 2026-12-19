# Review a telemetry migration offline

Before upgrading an exporter, save two v2 capability maps with the same
Grafana URL, namespace and organization. Capture a comparable workload in each
window. Use the same datasource filter both times. Keep the files private.

## Run the synthetic migration

```sh
python scripts/telemetry_diff.py references/telemetry.before.example.json references/telemetry.after.example.json --out-dir review
```

Open `review/telemetry_diff.html` and inspect the removed daily budget alert.
The [before map](telemetry.before.example.json) has a directional token usage
histogram with a priced model. The [after map](telemetry.after.example.json)
keeps the duration histogram and exposes separate inference input, output and
cache-read counters. Forge can still show throughput. The new totals alone do
not establish comparable costs, so the estimate and its budget alert disappear
from the proposed configuration. The result is `unfavorable`.

Do not add a cache-read or cache-write counter to an inclusive input total.
The [GitHub Agentic Workflows migration guide](https://github.github.com/gh-aw/guides/opentelemetry-genai-migration/)
describes that behavior for its producer. Verify the instrument type, units,
reset handling and cache semantics for yours. Separate old and new producers
or windows when both formats are present. Check the actual queries in
Prometheus and test alert recovery before considering a rollout.

## Review a real change

1. Save a discovery export with `python scripts/discover.py --out before.json`.
2. Capture `after.json` under the new instrumentation on an isolated environment
   with the same logical scope. Keep discovery metadata consistent. Do not edit
   instance identities to force a comparison.
3. Run `python scripts/telemetry_diff.py before.json after.json --out-dir review --gate`.
4. Resolve missing resources and inspect changed queries in the local report.
   Confirm that the same workloads, cutover periods and cost sources are covered.
   Re-run discovery before deployment.

The offline command calls the normal dashboard and alert builders with the same
bundled registry, auto cost selection, English titles, all blueprints, a 99% SLO,
a 100 USD daily threshold, a five-minute rule window and one-minute cadence.
It ignores local price overrides. It makes no Grafana or model calls and never
edits the supplied maps. It compares two proposed configurations at one code
revision, without reading deployed dashboards or answering whether a query
returns data. Dashboard identity uses the UID. Panels use dashboard UID and
title, so a renamed panel appears as a removal and an addition. Alerts use UIDs.
The comparison covers query targets, units, datasource bindings, links,
variables, alert conditions and the recording rule group digest. It ignores
position, generated panel numbers, static explanatory text and capture times.

## Use the result in CI

| Verdict | Meaning |
| --- | --- |
| `favorable` | Comparable maps preserve the observed monitoring configuration. Additions are allowed. |
| `unfavorable` | A generated resource or budget alert disappears while both maps contain measurable signals. Review intentional replacements too. |
| `indeterminate` | Changed queries or costs, an unresolved migration, no usable queries, or evidence that cannot be compared. |

When datasource errors, a scope mismatch or ambiguous sources prevent replay,
`compared` is false. Zero counts then mean unavailable, not proof of no change.
Repeated dialects across Prometheus sources or multiple Loki or Tempo sources
require an isolated capture. A missing direction or unbound token instrument
also prevents a favorable verdict. The verdict never authorizes a deployment.

A valid report normally exits 0. With `--gate`, only a favorable result exits 0.
Other verdicts return 1. Input and output errors return 2. Use a fresh directory
per run and inspect the exit code before reading results. The command replaces
its two report files on success. A prior report can survive a failed invocation.

`telemetry_diff.json` contains schema 1, verdict, reason codes, actions, a
numeric `summary`, `registry_sha256`, source-level metric changes, OTel migration
details, financial coverage and the resource inventory. Share only aggregate
counts and known reason codes in public reviews. Queries, labels and datasource
identifiers in both report files can expose internal details.
