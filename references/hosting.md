# When would a GPU fleet cost less per successful task?

Try the [synthetic scenario](hosting.example.json) from the repository root.
Python 3.9+ runs this offline. No Grafana credentials or inference calls are needed.

```bash
python3 scripts/hosting_scenario.py references/hosting.example.json --out-dir hosting
```

Open `hosting/hosting.html`. This is a planning estimate. It measures no workload,
executes no migration and grants no deployment approval.

| 200,000 tasks over 720 hours | API | Two GPUs |
|---|---:|---:|
| Attempts, including retries | 210,000 | 220,000 |
| Expected successes within two seconds | 190,000 | 180,000 |
| Estimated spend | $2,100 | $2,090 |
| USD per success | 0.011053 | 0.011611 |

The fleet spends $10 less. Each success costs **5.05% more**. The first volume
where the fleet wins is **210,698 tasks**. The fleet can process at most
**273,600 tasks** under the assumed load limit. At 250,000 tasks it saves
14.85% per success. At 300,000 tasks it cannot serve the demand.

## Set the assumptions before comparing

Use one UTF-8 JSON object up to 64 KiB with exactly the keys in the example.
The schema is integer `1`. All numbers are integers. Rates use basis points
(10,000 = 100%). Costs use millionths of a US dollar (10,000 = $0.01).
Use `null` for unknown numeric assumptions. Use zero only for an actual zero.
Missing keys, duplicate keys, extra fields and non-finite numbers are errors.

| Field | Meaning and accepted range |
|---|---|
| `hours`, `tasks` | Billed hours (1 to 8,784) and original tasks during that period (1 to 1 billion). |
| `deadline_ms` | Inclusive end-to-end deadline, 1 to 86,400,000 ms. Count queueing, retries and timeouts. |
| `min_success_bps` | Required GPU success rate, 1 to 10,000. |
| `same_workload` | Boolean. Confirm a common task mix, quality rubric and deadline. |
| `costs_complete` | Boolean. Confirm a comparable allocation of all relevant costs on both sides. |
| Both `cost_per_attempt_microusd` | Incremental cost per attempt including failures, 0 to 1 billion. Use the actual token and cache mix for API costs. |
| Both `retry_bps` | Extra attempts per original task, 0 to 90,000. A value of 1,000 means ten extra attempts per hundred tasks. |
| Both `success_bps` | Share of original tasks passing quality **and** meeting the deadline, 0 to 10,000. Count one final outcome per task after all attempts. |
| `api.fixed_microusd` | API fixed costs over the period, 0 to 10^15. Exclude amounts already in the per-attempt price. |
| `gpu.count`, `gpu.per_gpu_hour_microusd` | Fleet size (1 to 10,000) and billed rate per GPU-hour (0 to 1 billion), including idle hours. |
| `gpu.infrastructure_microusd`, `gpu.operations_microusd` | Fixed costs for the whole period, each 0 to 10^15. Allocate supporting hosts, networking, licenses, labor and amortized setup once. |
| `gpu.fleet_attempts_per_hour` | Full fleet processing rate at full utilization when available, 0 to 1 billion. Benchmark the entire fleet with the intended request mix. |
| `gpu.available_bps` | Share of hours available for inference, 0 to 10,000. Downtime still incurs fixed costs. |
| `gpu.max_utilization_bps` | Planned ceiling on available throughput, 1 to 10,000. Reserve headroom for bursts. |

## Read the estimate

For each option, multiply original tasks by one plus the retry rate. Multiply
the resulting attempts by the variable price, then add fixed costs. GPU fixed
costs include GPU count times hours times the hourly price. Divide each total
by expected successful tasks. Each success rate is an assumption about joint
quality and deadline outcomes after retries. Changing the deadline requires
new rate estimates. Multiplying separate rates would assume independence.

GPU capacity is the floor of available attempts times the utilization ceiling
divided by attempts per task. Availability reduces throughput once. The hourly
throughput already covers all GPUs. Adding hardware requires a new throughput
estimate. API capacity is assumed sufficient. The calculation does not model
queues, burst distributions, volume discounts, auto-scaling or causal effects.

The cost crossing uses exact fractions. Divide each option's fixed and variable
cost per original task by its success rate separately. Let F be adjusted GPU
fixed cost minus adjusted API fixed cost and S be adjusted API variable cost
per task minus adjusted GPU variable cost. The fleet is cheaper when
`tasks * S > F`. Equality never wins. The positive theoretical crossing
`parity_tasks` can exceed capacity. The inclusive `first_cheaper_tasks` and
`last_cheaper_tasks` span only feasible integer volumes and ignore the success
floor. They are null when no feasible volume wins. A fixed API commitment can
make GPUs cheaper only at *low* volume. `equal_at_all_volumes` flags coincident
cost curves. Treat displayed decimals as approximations.

The report varies demand to 50%, 75%, 125% and 150% of the base case, rounded
to whole tasks. It also tries ten extra GPU retries per hundred tasks and a
five percentage point drop in GPU success, one change at a time. Cases outside
input bounds, unchanged volumes and zero-success projections are skipped.
Validate any promising range against representative load tests, measured joint
outcomes and actual billing. The input flags are declarations.

## Use in CI

`hosting/hosting.json` includes `scenario_only: true`, `verdict`, `reasons`,
`summary`, `assumptions`, `missing`, `sensitivity`, `rule_version` and
`input_sha256`. The digest covers sorted, compact JSON. It identifies inputs
without checking their truth. Keep the report private if prices are sensitive.

- `favorable` requires sufficient capacity, the specified GPU success floor
  and strictly lower cost per success.
- `unfavorable` covers ties, higher cost, a failed floor or exceeded capacity.
  Over capacity, GPU totals, successes and unit costs are withheld. A zero API
  cost also leaves relative change `delta_bps` undefined.
- `indeterminate` covers unknown assumptions, unconfirmed scope or a zero
  success rate on either side. The report suppresses projections.

A valid report exits 0 by default. With `--gate`, only a favorable **scenario**
returns 0. Other valid outcomes return 1. Input or file errors return 2.
Use a fresh directory per job and check the exit code before reading any output.
An earlier report may survive a failed run. Keep these estimates separate from
[paired API evaluations](comparison.md).
