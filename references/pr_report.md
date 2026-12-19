# Review a change in a pull request

Use the composite action from a trusted revision of Forge, or run the
standard-library Python CLI in the same CI job as your evaluation.
It recalculates the selected checks from local inputs, writes a Markdown
summary to the GitHub Actions run and emits a notice. No PR comment,
write token, external API or deployment is needed.

## Rehearse locally

```bash
python3 scripts/pr_report.py --demo
```

This runs four **independent synthetic examples**. The first deliberately
loses monitoring coverage. The second cuts spend while increasing cost per
success. The third reconciles three attempts within tolerance. The fourth
compares API and GPU assumptions. A demonstration never gates a PR.
Forge's own pull request workflow shows this illustration in the audit job.

## Use private evidence

```bash
python3 scripts/pr_report.py --before /private/before.json --after /private/after.json \
  --comparison /private/paired.json --reconciliation /private/ledgers.json \
  --hosting /private/assumptions.json --gate
```

Select at least one check. The two telemetry files must be supplied together.
Only supply a hosting file if you want an informational scenario. Standard
output is Markdown. Add `--github-summary` only from a GitHub Actions step.
It appends to the runner-provided summary file. Numeric aggregates, including
cost differences, are visible to readers of the run. Keep sensitive numbers
in private jobs. The summary excludes task IDs, model names, queries and URLs.

| Input | Check |
| --- | --- |
| [Telemetry maps](telemetry_diff.md) | Compare monitoring coverage with the same Forge code and bundled registry |
| [Paired tasks](comparison.md) | Measure cost per successful task at the agreed quality and deadline |
| [Cost ledgers](reconciliation.md) | Match provider, gateway and telemetry amounts for each attempt |
| [Hosting assumptions](hosting.md) | Inspect capacity and cost sensitivity separately from observed results |

A known unfavorable operational result gives **BLOCK**. If none fail but
any selected operational result is indeterminate, the outcome is **REVIEW**.
A hosting-only run also requires review. **PASS** requires at least one
selected operational check and all such checks favorable. A pass cannot
establish that separate files describe the same workload or that the
declared measurements are genuine. Pin policy and evidence provenance in
your trusted pipeline. Missing unselected checks are not evaluated.

With `--gate`, BLOCK and REVIEW exit 1. Invalid inputs or an unavailable
summary file exit 2. Without `--gate`, valid reports exit 0.
The action defaults to gating. It requires Bash and Python 3.9 or newer.

## Add a step to an existing evaluation job

Use a read-only `pull_request` workflow. Run after the trusted capture and
evaluation steps have produced the files. Replace `FULL_REVIEWED_COMMIT_SHA`
with the 40-character SHA of the reviewed Forge version. The local action
path `./` also works from a trusted checkout of this repository.

```yaml
permissions:
  contents: read

# In the evaluation job's steps, after preparing the input files
steps:
  - name: Review LLMOps evidence
    uses: alebgl77/grafana-llmops-forge@FULL_REVIEWED_COMMIT_SHA
    with:
      before: evidence/before.json
      after: evidence/after.json
      comparison: evidence/paired.json
      reconciliation: evidence/costs.json
      hosting: evidence/hosting.json
      gate: 'true'
```

Keep sensitive inputs outside version control. Review the input file
permissions and don't expose private artifacts to code from untrusted forks.
Only run the checks relevant to the change. Remove unused keys.
The action reads the files generated for the current job. Prior verdicts are
never imported. A blocking outcome does not roll back a running service.
