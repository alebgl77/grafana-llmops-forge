# Reconcile inference charges

The gateway and the provider both show $0.008 in attempt charges. Did they
agree on every call? Replay the [synthetic example](reconciliation.example.json)
with Python 3.9 or later from the repository root.

```bash
python scripts/reconcile_costs.py references/reconciliation.example.json --out-dir reconciliation --gate
```

Open `reconciliation/reconciliation.html` for the decision or read
`reconciliation/reconciliation.json` for the numbers. No service credentials or
network requests are required. The script compares local exports you prepare.

| Attempt | Provider | Gateway | Telemetry |
|---|---:|---:|---:|
| a1, successful | 3,200 | 3,220 | 3,200 |
| b1, failed | 600 | 600 | 600 |
| b2, retry | 4,200 | 4,180 | 4,170 |
| Sum in millionths of a US dollar | 8,000 | 8,000 | 7,970 |

Two gateway discrepancies of +20 and −20 cancel in the total. Their **absolute
gap is 40**. Telemetry is short by 30. The provider separately reports 8,005
for this window, leaving 5 unallocated. The example allows up to 50 per
source and 10 unallocated, so the verdict is `favorable`. Set
`max_absolute_microusd` to 39 to reproduce an `unfavorable` verdict. Replacing
one charge with `null` makes the result `indeterminate`.

## Prepare one private input

Export one row per inference attempt from each system at the same billing
boundary. Keep failed attempts and retries, even when free. Aggregate charge
components for an attempt before export. A repeated read of a response is not a
new inference. Use opaque, stable attempt IDs shared across the three sources.
Keep the mapping private and out of metric labels. Aggregate Prometheus
counters alone cannot provide this attribution.

Use the UTF-8 JSON structure in the example, with `schema` equal to 1. Each
field is required. Extra fields, duplicate object keys, duplicate attempt IDs
within a source, decimals and non-finite numbers are rejected. The input limit
is 32 MiB and each source can contain up to 100,000 attempts. Use whole
millionths of a US dollar from 0 to 2^53 − 1 for costs, source sums, absolute
gaps and tolerances. Declare the policy before collecting the data.

| Field | Contract |
|---|---|
| `scope` | Same opaque versioned ID for account, workload, billable categories and allocation policy. IDs use 1 to 96 ASCII letters, digits, dots, underscores or hyphens. |
| `currency` | Only `USD` is comparable. No currency conversions. |
| `window_start`, `window_end` | Identical UTC interval, start included and end excluded. Use `YYYY-MM-DDTHH:MM:SSZ`. |
| `settled_through` | Exclusive UTC watermark through which charges are final, or `null` if unknown. Each must reach at least the window end. |
| `basis` | `reported` for a monetary amount supplied by the source or `estimated` for inferred amounts, including token counts multiplied by a price list. If any row is estimated, mark the whole source estimated. |
| `all_attempts` | Boolean assertion that every attempt in scope is included. |
| `attempts` | Array of rows with `id` and `cost_microusd`. Use `null` for unknown and 0 only for known zero. Provider rows also require boolean `failed` and `retry` flags. A failed retry contributes to both counts but incurs one charge. |
| `provider.total_microusd` | Independent provider usage control total for the same scope, or `null` when unavailable. Computing this from the same rows defeats the balance check. |

Use a scope that excludes unrelated taxes, monthly subscriptions, credits
and other non-attempt charges. This version cannot represent negative charges.
Never add the three exports together. They describe the same activity.

## Read the decision

- For each of gateway and telemetry, subtract the provider amount on the
  same attempt. The **signed gap** sums these differences. The **absolute
  gap** sums their absolute values. Each source passes when its absolute gap
  is at most `policy.max_absolute_microusd` over the entire window.
- The **unallocated amount** is the provider control total minus the provider
  row sum. It must fall between zero and `policy.max_unallocated_microusd`,
  inclusive. A negative balance always fails. The balance is checked separately
  from the two absolute gaps.
- Incomplete or unsettled data, incompatible scopes, unsupported currencies,
  empty inputs, mismatched IDs and unknown costs or totals suppress monetary
  calculations. Estimates always yield `indeterminate`. A reported provider
  anchor still allows diagnostic differences against estimated exports when
  the rest of the evidence is complete. These cannot approve a gate.
- Complete reported inputs outside policy yield `unfavorable`. All checks
  passing yields `favorable`. The inputs declare provenance and completeness.
  Forge cannot verify a provider invoice, detect omissions shared by every
  source or prove independent metering.

The JSON `summary` gives counts, totals, tolerances and gaps without identifiers.
`attempt_count` covers the union of IDs. `matched_count` counts those with a
known amount in every source. `differences` lists only attempts with a nonzero
gap. Rank 1 means the first ID in ascending case-sensitive ASCII order across
all attempts. Resolve ranks locally against the retained input. The digest
uses the original object with each attempt list sorted by ID, serialized with
Python `json.dumps(data, sort_keys=True, separators=(",", ":"))` in UTF-8.
Keep reports private because even aggregate amounts may be sensitive.

Without `--gate`, a valid report exits 0. With `--gate`, only `favorable`
exits 0. Both other verdicts exit 1. Invalid inputs and file errors exit 2.
Use a fresh output directory for each CI job and verify the exit code before
reading reports. Earlier reports may survive a failed invocation.
