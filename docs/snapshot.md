# Capture Grafana state before deployment

Run this optional check immediately before a change. It uses only GET requests.
It reads the target folder, each dashboard and each requested alert by UID.
When the plan would pause the budget, the check also reads that rule even
though there is no replacement alert file.

## Prepare a private backup

Generate a plan from the intended capability map. Use the same organization,
folder, UID scope, pricing inputs and flags you will deploy. Omit
`--uid-scope` for installations originally created without a scope.

```sh
python scripts/forge_dashboards.py --capability capability.json --dry-run \
  --org-id 1 --uid-scope pilot --with-alerts --out-dir generated_dashboards
python scripts/grafana_client.py --snapshot generated_dashboards/deploy_manifest.json \
  --out-dir ../forge-snapshot-001
```

Set `GRAFANA_URL` to the intended instance and supply `GRAFANA_TOKEN` through
your secret manager. Use an account with permission to read the organization,
folder, dashboards and requested alert rules. The client confirms the effective
organization with Grafana. URLs in the plan are ignored. Use a trusted, successful
local generation with a v2 manifest and its original files. The SHA-256 checks
detect mismatched exports. Anyone able to change both files and manifest can
replace those checksums.

Choose a **new directory outside the project and the export**, under an existing
private parent. On POSIX the directory and file are created with at most
`0700` and `0600` permissions. On Windows check the parent ACL first.
The client rejects its credentials and several common secret patterns in
returned content. Treat `snapshot.json` as sensitive. Queries, links, labels
and free text may contain private data or other credentials. Keep it out of
version control, shared logs and release archives.

## Read the plan

The console shows the predicted action, resource kind and UID. The JSON file
records the capture time, manifest checksum, instance fingerprint, organization,
folder and a `before` value for each resource. This is the dashboard body, provisioning
rule or folder identity. A missing resource has `before: null`.

The `instance_sha256` fingerprint uses the UTF-8 bytes of the base URL with a
lowercase scheme and host, an explicit port and no trailing slash. For example,
`https://GRAFANA.example/metrics/` becomes `https://grafana.example:443/metrics`.
The base URL must omit credentials, query strings and fragments.

| Action | Meaning |
| --- | --- |
| `create` | Grafana returned HTTP 404 for this planned resource. |
| `update` | The generated body differs from the saved one. |
| `unchanged` | No difference detected, or a pause target is already paused. |
| `pause` | Deployment would pause an existing budget rule. |
| `absent` | The budget rule to pause returned HTTP 404. |

Verify unexpected 404s with the instance owner. Access restrictions or an
unsupported endpoint can hide a resource. The comparison ignores server IDs,
dashboard versions and alert update timestamps and provenance. Grafana defaults
can still cause differences. Deployment can rewrite an unchanged resource.
The snapshot takes sequential reads and holds no lock. Repeat it if the
deployment inputs or instance change.

The check stops on inconsistent UIDs, duplicate targets, mismatched folder
identity, missing Forge dashboard tags, conflicting alert ownership, incomplete
responses or other HTTP failures. Investigate these failures before deploying.
It does not inventory unrelated resources, permissions, notification policies,
data sources or Prometheus rules.

## Recover after a failed deployment

1. Stop further deployments. Match the instance, organization, folder and UIDs
   against the saved plan and the actual deployment results. Read live state
   again and resolve intervening edits with the owners.
2. For an overwritten dashboard, restore the previous Grafana version or use
   the saved dashboard body with the original UID and folder. Check its panel
   queries and data source bindings.
3. For an overwritten rule, restore the saved rule through the provisioning
   process used by your team. Verify its group, labels, condition and evaluation
   state. Keep a budget paused until cost coverage has been checked.
4. Review newly created resources separately with their owners. A missing
   `before` value alone gives no authority to remove a dashboard, rule or folder.
   The command neither restores nor deletes remote resources.
