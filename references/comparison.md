# Compare paired runs offline

Use this experimental check after running the **same frozen tasks** through two
configurations. It consumes outcomes and native API usage costs collected by
your own evaluation system. It makes no model calls and requires no Grafana
credentials. Dashboard averages cannot reconstruct individual outcomes.

## Replay the example

```bash
python3 scripts/compare_runs.py references/comparison.example.json --out-dir comparison
```

Open `comparison/comparison.html` or read `comparison/comparison.json`. Add
`--locale fr` to translate the page. Both outputs describe the same decision.

The [synthetic example](comparison.example.json) shows why the denominator matters.

| Measure | Baseline | Candidate |
| --- | ---: | ---: |
| Total usage cost | $0.38 | $0.37 |
| Passed quality | 38 of 40 | 38 of 40 |
| Finished within 2 seconds | 40 of 40 | 38 of 40 |
| Satisfied both | 38 of 40 | 36 of 40 |
| Cost per success | $0.010000 | ≈ $0.010278 |

Inspect the three regressions. One misses quality and two miss the deadline.
One previously failed task recovers. At **36 successes** the candidate has to
spend **less than $0.36** to win on unit cost. At **$0.37** it needs **38 successes**.
The second calculation holds spend fixed. Repairing failures can itself cost money.

## Prepare a comparison

Start with the example structure. The input is one UTF-8 JSON object up to
32 MiB with exactly four keys, `schema` (integer `1`), `policy`, `baseline` and
`candidate`. Duplicate keys, extra fields, decimals and non-finite numbers are
invalid. Use opaque IDs containing 1 to 96 ASCII letters, digits, dots, underscores
or hyphens. Keep the input and both reports private. Task IDs and run metadata
can appear in them. Exclude names, trace payloads, prompts, outputs and credentials.

Choose the policy **before** collecting results.

| Policy integer | Meaning |
| --- | --- |
| `min_tasks` | Minimum paired sample size, 1 to 100,000. |
| `min_success_bps` | Candidate success floor, 1 to 10,000 basis points. 7,500 means 75%. |
| `deadline_ms` | Inclusive end-to-end deadline in milliseconds, at least 1. Also the candidate p95 limit. |
| `max_regressions` | Number of previously successful tasks allowed to fail, 0 to 100,000. Recoveries never offset this count. |

Each run has these required fields.

| Run field | What to provide |
| --- | --- |
| `variant` | Distinct ID resolving to an immutable model, prompt and retrieval configuration in your records. |
| `workload`, `cohort` | Shared workload and frozen dataset version IDs. |
| `window_start`, `window_end` | Same UTC evaluation window on both sides, in `YYYY-MM-DDTHH:MM:SSZ` form, start before end. |
| `evaluator`, `definition` | Shared version IDs for the evaluator and binary quality rubric. |
| `stable` | Boolean. Use true only if repeat checks support the stability of this evaluation. |
| `cost_basis` | Only `native_api_usd` is comparable. Label other bases accurately to record an evidence gap. |
| `all_attempts` | Boolean. Confirm all attempts are included, even retries and failures. |
| `tasks` | Up to 100,000 unique tasks per run. Both sets of IDs must match exactly. |

One record aggregates every attempt at the same task.

```json
{"id":"case-14","quality":false,"latency_ms":1412,"cost_microusd":11250}
```

Use a boolean for `quality`. Include all elapsed time through the final result or
timeout in `latency_ms`. Sum the usage cost of **all attempts** in integer millionths
of a US dollar. The example task cost $0.01125 even though it failed. Use nonnegative
integers up to 2^53 − 1 for costs and milliseconds. Use `null` for any missing
measurement. A reported zero is valid. Do not mix provider usage with catalogue
estimates, infrastructure allocations or invoices.

## Interpret the decision

1. A task succeeds only if quality passes **and** latency meets the deadline.
   The p95 is the nearest-rank observation across all tasks, failures included.
2. Missing measurements, mismatched scopes, incomplete costs, unstable evaluation,
   too few tasks or zero successes on either side give `indeterminate`. The report
   lists the gaps and a next check. The JSON `missing` object groups affected IDs by run
   and missing field or absent task. No parity projection is made.
3. The candidate must clear the success floor with the lower bound of a two-sided
   95% Wilson score interval (z = 1.96). An upper bound below the floor fails.
   An overlap without a pass gives `indeterminate`. Display bounds round outward
   to basis points. Decisions use the unrounded score test. A 100% floor can
   never pass with finite data, even if every observed task succeeds.
4. With sufficient evidence, the verdict is `favorable` only if the success floor,
   p95 and regression limit all pass and cost per success strictly falls.
   Otherwise it is `unfavorable`. Exact integer products decide unit cost ties.
   The task lists in JSON retain all regressions and recoveries in ID order.
   HTML shows up to twelve per list.

`parity_microusd` is baseline spend times candidate successes divided by baseline
successes. `headroom_microusd` subtracts candidate spend from parity. Negative means
overspend. `min_successes_to_beat` gives the smallest count that would beat the
baseline at current spend, or `null` if impossible within this cohort. Relative
change in basis points (`delta_bps`) is undefined for a free baseline. Derived
ratios are approximate. Retain the integer totals and counts for reconciliation.

## Use in CI

Add `--gate` to return 1 for either unfavorable or indeterminate evidence.
Otherwise a valid comparison returns 0. Bad inputs or file errors return 2.
Use a fresh output directory per job and check the exit code before reading results.
An existing report can survive a failed invocation. Successful runs replace both
output files.

Retain the original input, the Forge revision, `rule_version` and `input_sha256`.
To reproduce the digest, sort each task array by ID and serialize the input with
Python `json.dumps(data, sort_keys=True, separators=(",", ":"))`, encoded as UTF-8.
The digest identifies the inputs. It cannot verify their provenance or completeness.

The interval assumes independent binary outcomes across tasks. Repeated copies
of a task can inflate apparent precision. It describes the candidate success rate
only. No confidence interval is inferred for costs, p95, or paired differences.
Treat the result as an observation on this cohort. Confirm on a fresh cohort before
making rollout decisions. Forge makes no deployment changes.
