# Reliability and incident review

## Proposed SLI and SLO

For this private replay/demo service, start by reviewing a proposed 99.5% successful private synthetic probe objective over a 30-day rolling window. This is an engineering proposal, not a contractual SLO. At one probe every 30 seconds, a full 30-day window has 86,400 expected observations and a nominal budget of 432 failed or missing samples (216 minutes at regular cadence). Track API and UI independently. Measure successful HTTP checks, count observed failures, record missing samples, and preserve separate latency and database-read evidence. A process-health check cannot establish database, business-workflow or model availability.

Use Prometheus sum_over_time and count_over_time on the reviewed probe_success series. Never average across services to hide a failing service. The local SLO calculator reports observed and conservative availability and treats missing samples as consuming budget. It reports insufficient-coverage when samples are missing, unless the confirmed failures alone have already exhausted the budget. Local monitoring retains 48 hours, so a 30-day SLO cannot yet be measured from this lab.

```powershell
uv run --no-project --python 3.14 python -B deploy/reliability/slo.py --good 86100 --bad 300 --expected 86400 --objective 99.5
```

During investigation, compare short and long window rates, confirmed sampling coverage, actual customer impact, DB readiness, image digest and recent release. Escalate a sustained private health failure immediately during an approved deployment. If the agreed error budget is exhausted, pause discretionary release work, prioritize restoration and document the incident.

## Incident response and disaster recovery

1. Record incident UTC time, affected environment, current revision/digest, latest successful receipt and last configuration/database migration. Avoid logs containing private inputs or credentials.
2. Determine scope using the local/authorized private health probe, synthetic account read, Azure native revision status, restart metrics, available DB metadata and dependency status. An idle app at zero replicas alone is not an outage.
3. If a new revision fails, keep UAT/QA blocked. Use the reviewed recovery plan from Phase 6 and recheck current app identity. Roll back only to an exact retained CI digest with a compatible approved database schema. Do not route to a placeholder or an image tag.
4. For database loss, use an independently approved encrypted backup and restore to an isolated database first. Verify migration head, vector extension, selected row counts/checksums, access and private application smoke before cutover. Preserve the original database and secure backups until the owner approves recovery.
5. Write an incident timeline, symptoms, root cause, customer impact, recovery evidence, corrective owners and follow-up checks.

Propose recovery-point and recovery-time targets to the database and product owners. The synthetic drill exercises logical backup, corruption rejection and restoration of two pgvector rows. It cannot establish the RPO/RTO of a production database or the completeness of its storage. Postgres data, uploaded files, model/cache data and any future object storage need approved retention, encryption, independent restore testing and distinct environment credentials.

```powershell
uv run --no-project --python 3.14 python -B deploy/reliability/backup_drill.py
```

This command creates two unique, network-disabled disposable pgvector containers with test-only passwords and tmpfs data. It keeps the synthetic backup in memory, verifies its format, rejects a truncated copy and restores into the new database. The generated containers are stopped and removed in cleanup. The real application's database is never accessed.

## Bounded local load test

Start a temporary copy of the app from a release image that you have already built. Then run the pinned local k6 image against its private network. The fixed target is the private Compose API, two virtual users for 20 seconds, at most one request per second per user, with four-second request timeouts. No model, account, production or external endpoint is used.

```powershell
$root = (Get-Location).Path
$env:COMPOSE_DISABLE_ENV_FILE = '1'
$env:VERIKYB_SMOKE_IMAGE = '<local image tag>'
$project = 'verikyb-load-review'
$network = "${project}_app"
docker-compose -p $project -f deploy/local/compose.yaml -f deploy/local/compose.smoke.yaml up --no-build --pull never --wait --wait-timeout 240
docker run --rm --network $network --pull never --cap-drop ALL --security-opt no-new-privileges --read-only -e K6_NO_USAGE_REPORT=true --mount "type=bind,src=$root/deploy/reliability/health-load.js,dst=/scripts/health-load.js,readonly" grafana/k6:2.4.0@sha256:d41bb79cd8de5a7ad619b53570e3712633e8bff0937010a5c6c57a4747e7a276 run /scripts/health-load.js
docker-compose -p $project -f deploy/local/compose.yaml -f deploy/local/compose.smoke.yaml down --volumes
```

Expected thresholds: request failure rate below 1%, p95 private health response below two seconds, and every health check correct. Review the result with measured host capacity. This lightweight lab is not evidence of production capacity.

## Blue-green and canary design

The existing Azure apps use Single revision mode, internal ingress and 0–1 replicas. Keep that policy for the current budget. A future multiple-revision release incurs the cost and complexity of concurrent replicas. Only after approval, use the protected CD path to deploy the exact tested digest with traffic held on the previous verified revision, exercise the new revision-specific private HTTP and database probe, and review error/latency signals. The operator can authorize staged traffic shifts such as 5%, 25%, then 100% after each observation window. Reject the change or return traffic to the previously verified healthy compatible revision when thresholds fail. Schema evolution must be backward-compatible across both images. Never use a percentage rollout to bypass provenance or QA approval. Concurrent revision activation, label/traffic updates, probes and rollback require separately reviewed ARM request semantics and actual cost approval.

Reference: [Container Apps revisions and traffic management](https://learn.microsoft.com/en-us/azure/container-apps/traffic-splitting).
