# VeriKYB runtime identity and Key Vault review

This is an offline design for the existing apps in `verikyb-rg`. The samples use fictional identifiers, vault names and two example profiles. Live resource state, role assignments, connectivity, billing and runtime secret resolution still require operator evidence. Keep release publishing off pending the CD changes and checks below.

## Test the proposed reference contract

Use Python 3.14 from the repository root. The CLI needs only the standard library. The tests use the locked development environment.

```powershell
$folder = 'deploy/security/identity'
python -B "$folder/reference_policy.py" dev "$folder/policy.example.json" "$folder/dev.example.json"
python -B "$folder/reference_policy.py" qa "$folder/policy.example.json" "$folder/qa.example.json"
uv run --no-sync pytest -q deploy/security/identity
```

Both examples should pass. The validator checks a projected metadata document against a separately approved policy. Protect the policy with required review. The caller must supply the expected target from the protected deployment job. Never derive it from the input document or expose policy selection through a queue-time variable.

Each app needs the exact subscription, resource group, name, system principal, unique vault, secret aliases and environment bindings. The policy permits only versionless HTTPS URIs in Azure public cloud for that vault and target. It rejects raw values, missing or extra entries, aliases pointing at another secret, reused principals or vaults, duplicate fields and additional containers. Supply only the sanitized projection. A passing sample validates structure, leaving the actual identities and vault ownership to the operator.

| Profile | Secret environment name | Container Apps alias | Key Vault secret name |
| --- | --- | --- | --- |
| Both | `VERIKYB_DATABASE_URL` | `database-url` | `verikyb-<target>-database-url` |
| Both | `VERIKYB_API_TOKEN` | `api-token` | `verikyb-<target>-api-token` |
| Combined API and UI only | `VERIKYB_WEB_SECRET_KEY` | `web-secret-key` | `verikyb-<target>-web-secret-key` |

The combined profile assumes a single container that runs both services. Confirm that architecture separately. The local Compose demo uses two containers. Give the UI and API the same API token only within their environment. Use a separate low-privilege database login for each environment and a separate migration identity. Keep test database configuration out of either app. The selected profile describes secret references only. The validator rejects all additional environment variables, including plaintext settings.

The current production profile requires live sources, real-firm screening and demo accounts disabled. The live register integrations need approved Companies House, FCA and SEC configuration. Review the requirements in src/verikyb/settings.py and docs/running.md. The sample policies cover a subset of the required secret references. Review a production-specific allowlist, writable paths, migration ownership and the separate Web container before binding production settings to Dev or QA.

## Effective permission review

The table lists target permissions based on the current files. Compare direct, inherited and group assignments against each principal's **object ID** before proposing changes. A service connection name alone does not establish effective access.

| Principal and evidence | Narrow target | Remaining decision |
| --- | --- | --- |
| Quality, dependency preparation, image build | Local data, database and image only | Preserve credential isolation. Keep `publishReleaseImage` false and authorize only trusted pipelines and branches. |
| Publisher via `verikyb-acr-push-wif` in `azure-pipelines.yml` | Registry-scoped `AcrPush` plus registry metadata read for `az acr show` on `verikybacrps2026` | Verify this principal differs from CD. The existing classic RBAC mode grants push across the registry. Repository-scoped ABAC would need a separate reviewed migration. |
| CD via `verikyb-azure-wif` in `azure-pipelines.backend.yml` | Registry metadata read and `AcrPull` for digest lookup, `Microsoft.App/managedEnvironments/read` on `verikyb-env`, app read, write and revisions/read at each exact app scope, plus the probe role below | Previously reported RG Reader supplies broader metadata access. Check for inherited Contributor and obsolete CD `AcrPush`. App Contributor includes delete and wildcard actions such as secret listing. Pilot a narrower role before withdrawing known working rights. Confirm any additional provider authorization from an approved run. |
| Dev and QA app system identities in `deploy/azure/setup.sh` | `AcrPull` on this registry and `Key Vault Secrets User` on each app's own dedicated RBAC vault | Require distinct principals and environment-specific vaults. Neither app needs the other vault, secret writes, registry push, role assignment or subscription scope. |
| CD principal operating `verikyb-health-probe` | Existing `deploy/azure/private-probe-role.json` on the exact Job. It grants jobs/read, jobs/start/action, jobs/executions/read and jobs/stop/execution/action under Microsoft.App | Keep the actual Job identity-free and secretless. Starting a Job permits command overrides. Protect the connection and reviewed source, retain the nonce and named-execution checks, and exclude Job write, stop-all and secret-list actions. |
| Key custodians and access administrators | Separate approved human roles for secret management and scoped assignment changes | Keep Key Vault data roles, role-assignment writes and credential administration out of CI, CD, the probe and Terraform state. |

App write access can run code that uses its managed identity. Restrict pipeline editing, service connection approvals, deployment environments and authorized source branches accordingly. A single CD principal with both app scopes can affect QA through any pipeline that can use it. Verify server-side restrictions before relying on YAML approval jobs. Consider separate Dev and QA federated principals with separately protected connections for stronger isolation.

See [ACR roles](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-rbac-built-in-roles-directory-reference), [Container Apps Contributor permissions](https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles/containers#container-apps-contributor) and [Microsoft.App operations](https://learn.microsoft.com/en-us/azure/role-based-access-control/permissions/compute#microsoftapp).

## Operator inventory before any change

Prakhar can review the existing subscription, resource group and each app under **Identity** and **Access control (IAM) → Check access**. Compare the Azure DevOps service connections' application IDs with their Entra service principals. Use the object ID for the scope checks. Look for inherited roles, group assignments, conditions and deny assignments. Check the vault's RBAC permission model, network reachability and cost before deciding whether an existing dedicated vault is reusable.

These are read-only Bash examples for a separately authorized operator with resource and role-assignment read permissions. Use a trusted subscription ID and verified non-secret principal IDs. Repeat the scope check for the appropriate registry, app, environment, probe Job and approved vault. Role-assignment listing alone may miss group-derived access and deny rules.

```bash
set -euo pipefail
: "${AZURE_SUBSCRIPTION_ID:?Set the reviewed subscription ID}"
test "$(az account show --query id -o tsv --only-show-errors)" = "$AZURE_SUBSCRIPTION_ID"
for app in verikyb-dev verikyb-qa; do
  az containerapp show -g verikyb-rg -n "$app" --subscription "$AZURE_SUBSCRIPTION_ID" \
    --query '{id:id,identityType:identity.type,principalId:identity.principalId,external:properties.configuration.ingress.external}' \
    --only-show-errors -o json
done
az acr show -n verikybacrps2026 -g verikyb-rg --subscription "$AZURE_SUBSCRIPTION_ID" \
  --query '{id:id,admin:adminUserEnabled,mode:roleAssignmentMode}' --only-show-errors -o json
: "${PRINCIPAL_OBJECT_ID:?Set the verified principal object ID}"
: "${RESOURCE_SCOPE:?Set the exact existing resource ID}"
[[ "$RESOURCE_SCOPE" == "/subscriptions/$AZURE_SUBSCRIPTION_ID/"* ]]
az role assignment list --assignee-object-id "$PRINCIPAL_OBJECT_ID" --scope "$RESOURCE_SCOPE" \
  --subscription "$AZURE_SUBSCRIPTION_ID" --include-inherited --fill-principal-name false \
  --query '[].{role:roleDefinitionName,scope:scope,conditional:condition!=`null`}' --only-show-errors -o table
```

Expected evidence includes two distinct system principals, private ingress, a disabled ACR admin account and scoped role names. Share only redacted role and scope summaries. Exclude tokens, connection strings, full application or vault exports, secret values and request headers.

## Protected integration order

1. Confirm the live vault inventory and resolve owner, access, network and cost decisions first. Prefer one dedicated Standard RBAC vault per app environment. Reuse matching dedicated vaults when available. Use soft delete, purge protection and restricted network access compatible with the actual Container Apps environment. Verify DNS and egress. Keep the current private ingress. Avoid assuming the trusted-services bypass covers every path. [Key Vault RBAC guidance](https://learn.microsoft.com/en-us/azure/key-vault/general/rbac-guide), [network security](https://learn.microsoft.com/en-us/azure/key-vault/general/network-security)
2. Obtain approved low-privilege runtime database endpoints, reviewed migrations and a replay-data strategy. Explicitly decide runtime mode and demo-account behavior. In `src/verikyb/settings.py`, the default is development. The QA deployment name is distinct from the application mode. Before cloud use, design and validate a separate allowlist for required non-secret settings such as `VERIKYB_ENVIRONMENT`. Production starts with an already migrated database. Keep release blocked until these changes are reviewed.
3. In a separately approved administrative change, the custodian stores only required secrets in the appropriate vault. The access administrator grants each existing system identity `Key Vault Secrets User` at its vault. Container Apps resolves the references using `identity: system`. The runtime receives the alias using `secretRef`. Keep all secret values outside YAML, Terraform, image layers, job output and run artifacts. [Container Apps secret references](https://learn.microsoft.com/en-us/azure/container-apps/manage-secrets)
4. Review CD support **before binding any environment settings**. The current `APP_QUERY` in `azure-pipelines.backend.yml` projects secret names and environment counts. `plan_patch` rejects nonempty environment arrays and emits empty arrays for empty fields. `preserved` compares secret names. None of these checks establish URI or alias integrity. Keep the current rejection until the helper validates the entire approved projection before PATCH, copies only approved environment mappings into the replacement container array, omits app-level secrets from the PATCH and rechecks the exact mappings after revision creation and HTTP verification. Preserve every existing gate. Test drift and rollback on sanitized inputs first.
5. `project-references.jmespath` is the candidate projection for an existing Container Apps ARM GET (API `2025-01-01`). It returns reference metadata and boolean inline-value indicators. Apply to all rows. Never filter out extra bindings to pass the policy. Reject unavailable fields or unexpected results. Never call `listSecrets`. An omitted value in a GET cannot prove the absence of hidden data. Confirm the provider exposes the required reference fields in a controlled read before wiring this into CD. [ARM schema](https://learn.microsoft.com/en-us/azure/templates/microsoft.app/2025-01-01/containerapps)
6. Add model or tracing access only after a new allowlist and budget review. `config/models.yaml` currently selects `MESH_API_KEY` for hosted routes. Keep direct OpenAI, Anthropic and Groq credentials excluded. Tracing needs both `VERIKYB_LANGFUSE_PUBLIC_KEY` and `VERIKYB_LANGFUSE_SECRET_KEY` plus an approved destination. The initial profiles exclude these integrations.
7. For a future approved release, test Dev first with the immutable CI digest, private HTTP receipt and an authenticated, non-sensitive database-backed check. Retain source synchronization proof, separate protected QA approval with self-approval disabled and identical digest promotion. Verify logs and artifacts contain only non-sensitive evidence.

**Rotation and recovery.** Versionless references can refresh within 30 minutes and restart affected active revisions. Overlap old and new database credentials, coordinate the UI and API token change, and expect web signing key rotation to invalidate sessions. Validate the private endpoint and database after rotation. For rollback, have the custodian restore the last known-good content as a new latest secret version and confirm fresh resolution. A revision rollback alone cannot revert an app-scoped secret. Review the previous immutable application digest and database compatibility separately. [Rotation behavior](https://learn.microsoft.com/en-us/azure/container-apps/manage-secrets)

**Cost.** Offline validation incurs no Azure spend. Estimate operations, rotation, network, monitoring and any new endpoints against the remaining ₹500 monthly budget before approval. Vault availability and the subscription's actual remaining allowance are pending evidence. [Key Vault pricing](https://azure.microsoft.com/en-in/pricing/details/key-vault/)
