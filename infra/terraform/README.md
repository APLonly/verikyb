# VeriKYB Terraform adoption

Phase 3 starts with the existing Central India installation. Run local checks first. Prakhar owns authentication, remote state configuration, any live plan and the decision to import.

| Root | State key | Scope |
| --- | --- | --- |
| `infra/terraform` with `environments/dev.tfvars` | `verikyb/inventory/dev.tfstate` | Shared resources and Dev metadata |
| `infra/terraform` with `environments/qa.tfvars` | `verikyb/inventory/qa.tfstate` | Shared resources and QA metadata |
| `infra/terraform/adopt-group` | `verikyb/shared/group.tfstate` | Independently reviewed import of the existing group after both inventories agree |

## Local checks

Install Terraform 1.14.5 and Python 3.14. Run in `infra/terraform`. Initialization downloads the signed AzureRM 4.62.0 provider if needed. Both lock files contain checksums for Windows and Linux amd64. Keep them in Git. The test runs use a mocked provider, synthetic subscription and plan mode. Run them before configuring a real backend.

```powershell
terraform fmt -check -recursive -diff
terraform init -input=false -backend=false -lockfile=readonly
terraform validate
terraform test
terraform -chdir=adopt-group init -input=false -backend=false -lockfile=readonly
terraform -chdir=adopt-group validate
uvx --from pytest==9.2.0 pytest -q adopt-group/test_verify_import.py
```

Stop at a nonzero exit. Run the project's infrastructure scanner on the whole `infra/terraform` tree. Validate both roots explicitly because Terraform loads only the selected root and its referenced modules.

## What inventory verifies

The reusable module checks the group ID, bootstrap ownership, Central India location, resource types and exact names. It requires the Basic registry's expected name `verikybacrps2026`, environment `verikyb-env`, job `verikyb-health-probe` and selected apps `verikyb-dev` or `verikyb-qa`. The job uses the project and purpose tags from `deploy/azure/private-probe-job.json`. The other resources use the tags from `deploy/azure/setup.sh`. A missing resource or an ownership mismatch stops the plan. Investigate differences before changing tags.

The module queries generic resource metadata. Keep credentials and business data out of tags. Inventory confirms IDs and ownership only. Before adoption, separately review these live settings using the existing administrative process.

| Boundary | Required evidence and owner |
| --- | --- |
| Registry | Confirm Basic SKU, admin disabled, registry RBAC mode, ARM audience enabled and scoped AcrPull / AcrPush assignments. Keep registry credentials outside state. |
| Container Apps environment | Confirm Consumption only and disabled log forwarding. Check the actual billing view. |
| Dev and QA | Confirm existing environment ID, system identity, registry binding, internal ingress, replica limits 0–1 and current deployed digest. CD owns revisions, probes, secrets and port 8000 after release. |
| Private probe | Confirm the reviewed image, manual trigger, network boundary and custom job role. Follow `deploy/azure/PRIVATE_PROBE.md`. |
| Resource group | Exactly `verikyb-rg`, location Central India and the two bootstrap tags. A different tag set needs review to preserve every existing tag. |

## State and access prerequisites

1. In the Azure portal inspect **Storage accounts → Data storage → Containers**. Prefer an existing approved general-purpose v2 account outside `verikyb-rg`. Use a dedicated private container with anonymous blob access disabled, HTTPS only, minimum TLS 1.2 and reviewed network access. Confirm the operator or approved agent can reach it. Review blob versioning, soft delete and retention costs. Stop if an approved backend is unavailable.
2. A separate operator or Terraform WIF identity needs Reader on `verikyb-rg` and Storage Blob Data Contributor scoped to the state container. Use an independent container per trust boundary if different operators must have isolated access. Keys separate state objects but grant no access control. Keep the CI ACR publisher and CD identities outside state permissions. AzureRM provider auto-registration is disabled.
3. Copy `backend.hcl.example` to a private location outside Git. Replace the two names. The backend uses Microsoft Entra ID. An approved operator can use an existing authenticated Azure CLI session. A future Azure DevOps integration should configure WIF for both provider and backend with `ARM_USE_OIDC=true`, the approved tenant, client and subscription IDs, and the Azure DevOps service connection GUID. Bind the connection only to the reviewed pipeline. Avoid storage keys, SAS URLs, client secrets and tokens in backend settings, plans or logs.
4. Each key uses Azure Blob leases for locking. Keep the default workspace and one writer per key. Serialize adoption and pause concurrent bootstrap or resource-group edits. Wait for the existing holder on contention. If interrupted, identify the owner and confirm the process has stopped before requesting an administrator's lock recovery. Keep locking enabled.
5. Review the ₹500 monthly target and ₹100 reserve with actual spending. The earlier ₹475.95 ACR estimate alone exceeds the ₹400 planned allowance. Blob capacity, versions and requests can incur charges. Obtain a separate cost decision before configuring a new backend or storage features.

## Prakhar only, after backend and live-read approval

Azure resource discovery uses reads. Remote state initialization and locking can write Blob metadata and incur storage transactions. The following examples use PowerShell from `infra/terraform`. Set `$backend` to the absolute path of the reviewed backend file. Check the subscription against `expectedSubscriptionId` in the backend pipeline and confirm the correct tenant. Use a clean directory for each inventory session. Run each step separately and stop on any error.

```powershell
$backend = (Resolve-Path -LiteralPath (Read-Host 'Private backend configuration path')).Path
$env:TF_VAR_subscription_id = (Read-Host 'Verified subscription GUID').Trim()
$stage = 'dev'
terraform init -input=false -lockfile=readonly -reconfigure "-backend-config=$backend" "-backend-config=key=verikyb/inventory/$stage.tfstate"
terraform plan -input=false -lock-timeout=5m "-var-file=environments/$stage.tfvars"
```

Repeat with `$stage = 'qa'` and its own key. Expect only the selected inventory and zero managed-resource actions. Do not migrate inventory state into adoption state. If a managed resource appears in an inventory plan, stop and check the backend.

## First adoption gate

Before planning, confirm the group has no other Terraform owner. The adoption root uses an import block and checks group metadata plus both apps. Keep ARM access read-only. Review the source commit and the backend key. Keep the saved plan on private local storage outside Git. It can contain sensitive metadata. The first-adoption guard reads JSON from a pipe, checks one exact existing group ID and refuses create, update, delete, replacement, drift, deferred actions or extra managed resources.

```powershell
terraform -chdir=adopt-group init -input=false -lockfile=readonly -reconfigure "-backend-config=$backend" "-backend-config=key=verikyb/shared/group.tfstate"
$plan = Join-Path ([System.IO.Path]::GetTempPath()) ("verikyb-group-" + [guid]::NewGuid() + ".tfplan")
terraform -chdir=adopt-group plan -input=false -lock-timeout=5m "-out=$plan"
if ($LASTEXITCODE -ne 0) { throw 'Review adoption plan failure.' }
terraform -chdir=adopt-group show -json "$plan" | python -B adopt-group/verify_import.py --subscription "$env:TF_VAR_subscription_id"
if ($LASTEXITCODE -ne 0) { throw 'Import gate rejected this plan.' }
Get-FileHash -Algorithm SHA256 -LiteralPath $plan
```

Require the plan summary **1 to import, 0 to add, 0 to change, 0 to destroy**. Share only the summary, plan hash and reviewed resource address. Stop for separate approval. The plan guard cannot authorize an apply. Once imported, a fresh plan should show zero changes. The first-import guard intentionally rejects a later ordinary no-op plan.

## Ownership and recovery

- The import is the only managed-resource declaration. Terraform's `prevent_destroy` operates while that declaration remains. Preserve it through code review and enforce ARM Reader for adoption. Keep `setup.sh` out of routine operations after adoption.
- Before any state write verify backend version recovery. On a rejected plan, abandon the plan and keep the existing Azure resources intact. For an incorrect state binding, freeze writers, review the prior blob version and request a state-only correction. Review a Terraform `removed` block with `destroy = false` and remove the import directive in the same reviewed change if relinquishing ownership. Reconcile the corrected state before resuming.
- Future registry, environment, job or app adoption needs separate schema and secret-read review, explicit unique state addresses, live no-change plans and CD ownership reconciliation. A Terraform plan can include plaintext secret values. Preserve application and role-assignment ownership throughout.

See [Azure Blob backend and Azure DevOps WIF](https://developer.hashicorp.com/terraform/language/backend/azurerm), [import blocks](https://developer.hashicorp.com/terraform/language/block/import), [lifecycle](https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle), [mock providers](https://developer.hashicorp.com/terraform/language/tests/mocking), [plan JSON](https://developer.hashicorp.com/terraform/internals/json-format).
