# Azure FinOps and retention review

Current budget target is INR 500 per month. The earlier seven-day estimate is historical, not current billing. Obtain actual month-to-date costs, a forecast, all other remaining subscription spending and an all-in seven-day estimate including registry, apps, probe executions, egress, monitoring, storage and taxes. Reuse the current resource inventory and pricing calculator. Azure budgets send notifications and do not enforce a hard spending cap.

## Read-only inventory and cost checks for Prakhar

Run these commands in your approved Azure Cloud Shell after confirming the expected subscription. Project only non-secret metadata. Do not copy general App configuration, role credentials, secret values or billing account identifiers into the report.

```bash
az account show --query "{id:id,state:state}" -o json
az resource list -g verikyb-rg --query "[].{name:name,type:type,location:location}" -o json
az acr show -g verikyb-rg -n verikybacrps2026 --query "{name:name,sku:sku.name,adminEnabled:adminUserEnabled}" -o json
az containerapp env show -g verikyb-rg -n verikyb-env --query "{name:name,loggingDestination:properties.appLogsConfiguration.destination}" -o json
for app in verikyb-dev verikyb-qa; do
  az containerapp show -g verikyb-rg -n "$app" --query "{name:name,minReplicas:properties.template.scale.minReplicas,maxReplicas:properties.template.scale.maxReplicas,externalIngress:properties.configuration.ingress.external}" -o json
done
az containerapp job show -g verikyb-rg -n verikyb-health-probe --query "{name:name,triggerType:properties.configuration.triggerType,replicaTimeout:properties.configuration.replicaTimeout}" -o json
```

In Azure Portal, open Cost Management + Billing, Cost Analysis. Select the actual subscription, current month, INR view, Actual Cost and Forecast. Group by resource group then resource. Inspect recurring Basic registry costs, idle apps, Job executions, egress, logging, storage and resources outside the project group. The pricing calculator is an estimate; billing reports may lag and actual taxes or other subscriptions may differ.

In Cost Management, Budgets, inspect the existing monthly budget and notifications. If absent, request separate approval to create a monthly INR 500 subscription budget with notifications at reviewed actual/forecast thresholds such as 50%, 80% and 100%. Use the authorized billing owner and approved email recipients. Confirm thresholds and recipients in the read-only budget view. Creating budgets, diagnostic settings, paid alert rules or new resources is an operator action. See [Azure budgets](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets).

The offline audit tool consumes a sanitized JSON object with currency, monthToDateInr, plannedRemainingMonthInr, azureMonthForecastInr, reviewedAllInSevenDayInr and resources, where each resource has name, type, location and the appropriate additional fields from the commands. The seven-day estimate must already be included in the planned remainder to avoid double counting. It chooses the higher of the reviewed monthly plan and Azure forecast, flags resource discrepancies and reports headroom. Missing billing or inventory evidence requires review; a green projection cannot guarantee future charges.

```powershell
python -B deploy/finops/audit.py cost reviewed-cost-inventory.json
```

## ACR and artifact retention

Keep every currently deployed Dev and QA digest, approved rollback images, any pending promotion digest, and their original CI/CD evidence artifacts. ACR Basic has a recurring charge while idle. Identify old untagged candidates only after reviewing all consumer references and rollback requirements.

```bash
az acr manifest list-metadata --registry verikybacrps2026 --name verikyb-backend --query "[].{digest:digest,tags:tags,lastUpdateTime:lastUpdateTime}" -o json
```

Check the exact current Dev and QA image references using sanitized Azure CLI projections, then use the authenticated Azure DevOps run and artifact inventory for rollback decisions. The retention review tool accepts minimumAgeDays, protectedDigests (dev, qa, rollback, pending arrays) and manifests with digest, tags and lastUpdatedUtc. Convert lastUpdateTime to lastUpdatedUtc in the reviewed input. Require complete evidence; if a target is still a placeholder, review manually instead of fabricating a protected digest. Candidates are old, untagged and outside the reviewed protected set.

```powershell
python -B deploy/finops/audit.py retention reviewed-registry-inventory.json
```

No automatic deletion is scheduled. Basic registry and OCI manifests may have separate costs, and ACR built-in untagged retention is tier-dependent. Review the [ACR retention policy](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-retention-policy). Before any cleanup, Prakhar reviews current billing, exact resource IDs, disposal authorization and evidence retention. Prefer a narrow cleanup of explicitly approved unused manifests or disposable artifacts. Never delete the resource group merely because its intended seven-day test window expired without reviewing its current contents, ownership and rollback obligations.
