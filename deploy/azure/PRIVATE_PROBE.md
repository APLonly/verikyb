# Private runtime health verification

These files prepare a manual Container Apps probe Job inside the existing
`verikyb-env` Consumption environment. Local validation does not provision the
Job, assign permissions, start an execution or verify Azure connectivity.
Cloud preparation and the first manual CD run each require separate approval.

## Verification contract

The backend CD helper first verifies the deployed immutable application image,
expected active revision, provisioning and Azure health, app identity, registry
binding, internal ingress, target port 8000 and replica limits 0–1. A healthy,
provisioned revision with `runningState=ScaledToZero` and zero replicas satisfies
deployment verification. It does not prove that application HTTP works.

The helper then starts one execution of the dedicated `verikyb-health-probe`
Job. Its reviewed Python program sends an HTTPS request to the exact revision
FQDN at `/health`, through ingress on port 443. For example:

```text
https://verikyb-dev--r87-a1.internal.greenglacier-4091708d.centralindia.azurecontainerapps.io/health
```

The `.internal.` label is supported. When Dev is open to approved addresses, the
revision's name has no such label and the IP rules may apply to the Job as well.
This has not been tested in Azure. A refusal fails the release. The hostname must identify the expected
revision and belong to the existing environment's Azure-reported default domain.
No public hostname fallback, public ingress, permanent scale change or localhost
substitute is used. TLS verification remains enabled; redirects and proxy
environment variables are not used. Only HTTP 200 with a bounded JSON body
containing `"status": "ok"` passes. Response bodies are not logged.

The pipeline accepts success only from its uniquely correlated execution with
the exact image, command, target, nonce and resource settings. It rechecks the
app and revision afterwards. Only then can it write the successful Dev runtime
receipt. UAT/QA remain disabled by default; promotion requires that receipt,
existing CI/provenance gates and protected environment checks. `/health` proves
this endpoint responds, not that every business workflow or external service is
available.

## Job definition and image

`private-probe-job.json` targets the existing RG and environment. It defines only
one manual Job using API `2025-01-01`, 0.25 vCPU, 0.5 GiB, one replica per
execution, no retries and a 240-second server-side replica timeout. There are no
scheduled/event triggers, identities, secrets, registry credentials, storage
volumes or monitoring resources. The default command intentionally fails unless
the reviewed execution override is supplied.

Supply the exact `privateProbeImage` reference from `azure-pipelines.backend.yml`
as the required `probeImage` ARM parameter. The distroless non-root image is
digest-pinned. It uses `/usr/bin/python3.13`; this utility interpreter does not alter
the backend's Python 3.14 or dependencies. The probe verifies it is not root and
installs no packages at runtime. Public-registry reachability and image platform
availability must pass the first approved Azure execution.

Resolved from the public registry on 2026-11-28 (no image execution):

```text
gcr.io/distroless/python3-debian13:nonroot@sha256:72de1dda9d4c52c370e2ef2d93c28e3e1a8193c92058b7dfa42bace38a83d114
```

The downloaded OCI index bytes hash to the same digest returned in the registry's
`Docker-Content-Digest` header. Its Linux amd64 manifest is
`sha256:1929816372bb66828cc6f57c9bb2458d6fb07b5ec0dd50de33429a999cbb007d`.
The verified config digest is
`sha256:1d92138d932c3298e71075b5289b1d50c9e919b1aafba5b63aae34b9226f2273`;
it specifies user `65532` and entrypoint `/usr/bin/python3.13`. This metadata check
does not substitute for vulnerability scanning or a successful Azure image pull.
The template accepts only this reviewed index digest; digest updates require
review of both the template and pipeline setting.

Before any approved provisioning, inspect a same-name existing Job. Stop if its
configuration differs; do not apply the template blindly over another resource.
Use incremental deployment only after reviewing the exact resource diff. The
template has no role assignments and no resource deletion. The pipeline itself
does not create or update the Job.

## Narrow RBAC preparation

`private-probe-role.json` is a reviewable custom role definition. Replace
`<SUBSCRIPTION_ID>` with the intended subscription GUID in an administrative
copy before separately approved use. The placeholder deliberately prevents
accidental direct use. `AssignableScopes` allows role assignment within the RG;
it does not grant access by itself. Assign this role to the principal behind
`verikyb-azure-wif` only at:

```text
/subscriptions/<SUBSCRIPTION_ID>/resourceGroups/verikyb-rg/providers/Microsoft.App/jobs/verikyb-health-probe
```

| Action | Purpose |
| --- | --- |
| `Microsoft.App/jobs/read` | Verify the dedicated Job configuration |
| `Microsoft.App/jobs/start/action` | Start the reviewed execution override |
| `Microsoft.App/jobs/executions/read` | Locate and verify this run's execution |
| `Microsoft.App/jobs/stop/execution/action` | Stop only the correlated execution |

Existing RG Reader access supplies environment reads. Keep AcrPush scoped to the
ACR and app deployment permissions scoped to the existing Dev/QA apps. No RG or
subscription Contributor, Job write/delete, role-assignment permissions,
`listSecrets`, wildcard actions or stop-all permission is needed by CD. Creating
the custom role and assignment requires a separately authorized administrative
operator; do not give those administrative permissions to the pipeline.

Start permission can run arbitrary execution overrides. Azure RBAC cannot limit
this permission to this particular Python command or target. Therefore this Job
must remain dedicated, secretless and identityless, and only the reviewed CD
pipeline may use the WIF connection. Protect its source branches and service
connection authorization. Avoid built-in Jobs Operator/Contributor roles here:
their action wildcards can include reading secret values.

## API and failure handling

The controller pins all calls to public Azure ARM API `2025-01-01`:

| Operation | Request and expected response |
| --- | --- |
| Job read | `GET /jobs/{job}`; structured Job metadata |
| Environment read | `GET /managedEnvironments/verikyb-env`; default domain |
| Start | `POST /jobs/{job}/start`; full execution template in the body; an execution identity or an accepted empty response |
| Execution discovery | `GET /jobs/{job}/executions`; `value` array and optional continuation |
| Stop | `POST /jobs/{job}/executions/{execution}/stop`; completion or accepted response |

The override includes the complete reviewed container template and empty init
containers. It affects that execution, not the persistent Job definition. The
controller uses `az rest` under the existing AzureCLI@2 WIF login; it never passes
WIF, Azure DevOps, GitHub or application credentials into the Job. Errors are
reported without printing raw ARM responses or CLI stderr.

Start is attempted once. An ambiguous timeout is not retried because the server
may already have accepted it. Ownership is persisted in the agent temporary
directory before Start. Empty accepted responses are resolved through execution
listing using the per-attempt nonce and exact template; mismatches, duplicate
matches, malformed responses, unknown statuses, authorization failures and
timeouts block runtime verification. Nothing treats an empty response as a
successful HTTP result.

## Cleanup and costs

The helper and an `always()` cleanup step attempt to stop only the execution
owned by the current run/attempt. They never stop all executions, delete the Job,
delete app revisions or change scaling. A successful execution is already
terminal. Cleanup failure blocks a successful release. If the agent is lost or
Azure cannot be reached, cleanup cannot be guaranteed; the server-side replica
timeout and retry limit bound running work after startup. Inspect any ambiguous
execution before retrying. The dormant Job remains until separately approved
manual cleanup; no automatic Azure resource deletion is added.

Dev and QA can share this secretless Job. Their distinct per-attempt nonces
prevent one execution being mistaken for another; they do not impose a global
Job concurrency cap. Retain protected deployment environment exclusive locks,
restrict concurrent manual CD runs and review unexpected executions.

Consumption Job executions incur active compute charges, and waking the target
app can incur startup, active-compute, request and networking charges until it
scales back to zero. The manual Job has no scheduled idle workload; this does
not make executions free. ACR Basic continues billing independently. Review the
all-in remaining budget and any shared free grant before execution. INR
500/month remains a target, not a spending cap; no new estimate is invented.
No Log Analytics, VNet, private endpoint, NAT Gateway, Firewall, AKS or paid
monitoring service is introduced.

## Before the first approved Azure test

1. Review the local diff and mocked tests, then merge through the normal PR/CI
   process. Do not deploy an unvalidated source commit.
2. Separately approve the Job definition, exact image digest, cost impact and
   scoped role assignment. Confirm the existing environment has Consumption
   capacity and no policy blocks public image pulls or Job execution overrides.
3. Confirm WIF access only to this pipeline, protected Dev/QA environments,
   approvals with self-approval disabled where required, and exclusive locks.
   Keep UAT synchronization and QA promotion false.
4. Run successful branch CI for the exact CD source commit. Queue one separately
   approved manual CD run with that CI run ID.
5. Verify internal DNS, TLS, revision-specific routing and cold-start behavior;
   require actual HTTP evidence and a matching receipt. Confirm min/max remain
   0–1, ingress remains private, and the execution is terminal afterwards.

Local mocks and syntax checks cannot prove Azure service behavior, RBAC
propagation, regional capacity, a particular registry image pull, or private
routing. Those remain first-run acceptance checks, with failure blocking release.

## Local validation

Use the existing development tools without running the provisioning script:

```bash
uv run --no-sync ruff check deploy/azure/private_probe.py deploy/azure/test_private_probe.py
uv run --no-sync ruff format --check deploy/azure/private_probe.py deploy/azure/test_private_probe.py
uv run --no-sync python -B -m pytest -o addopts= -p no:cacheprovider deploy/azure/test_private_probe.py
bash -n deploy/uat/sync.sh
```

The retained tests mock ARM, Azure CLI and HTTP; their output never establishes
an Azure deployment or runtime result. Full YAML parsing and API query evaluation
also need PyYAML and JMESPath (already supplied with Azure CLI). Azure DevOps
server-side compilation and ARM deployment validation remain separate checks
requiring approval; no such cloud operation is part of local validation.

References: [Jobs and execution overrides](https://learn.microsoft.com/en-us/azure/container-apps/jobs),
[Job ARM schema](https://learn.microsoft.com/en-us/azure/templates/microsoft.app/2025-01-01/jobs),
[Start API](https://learn.microsoft.com/en-us/rest/api/resource-manager/containerapps/jobs/start?view=rest-resource-manager-containerapps-2025-01-01),
[Execution list API](https://learn.microsoft.com/en-us/rest/api/resource-manager/containerapps/jobs-executions/list?view=rest-resource-manager-containerapps-2025-01-01),
[Stop execution API](https://learn.microsoft.com/en-us/rest/api/resource-manager/containerapps/jobs/stop-execution?view=rest-resource-manager-containerapps-2025-01-01),
[Internal app communication](https://learn.microsoft.com/en-us/azure/container-apps/connect-apps),
[Consumption billing](https://learn.microsoft.com/en-us/azure/container-apps/billing),
[Distroless image information](https://github.com/GoogleContainerTools/distroless).
