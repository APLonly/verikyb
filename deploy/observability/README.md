# Local observability and Azure monitoring design

This phase extends the Phase 2 Compose stack with pinned Prometheus, blackbox exporter, OpenTelemetry Collector Contrib and Grafana images. It uses the existing private /health and /login routes, runs synthetic probes every 30 seconds and records availability, latency and sample coverage. The only interactive monitoring port is Grafana on 127.0.0.1:3000. No production credentials or application responses are collected as metrics. Prometheus and the Collector have no published ports; Grafana's local anonymous Viewer access is for this synthetic lab only. Never use that access configuration in Azure.

From the repository root on the local Docker engine, set VERIKYB_SMOKE_IMAGE to a release image that you have already built. Run `docker images verikyb-local` to see the tags. Nothing is built or downloaded for the application.

```powershell
$env:COMPOSE_DISABLE_ENV_FILE = '1'
$env:VERIKYB_SMOKE_IMAGE = '<local image tag>'
$project = 'verikyb-monitor-review'
docker-compose -p $project -f deploy/local/compose.yaml -f deploy/local/compose.smoke.yaml -f deploy/observability/compose.yaml config --quiet
docker-compose -p $project -f deploy/local/compose.yaml -f deploy/local/compose.smoke.yaml -f deploy/observability/compose.yaml up --no-build --pull never --wait --wait-timeout 240
docker-compose -p $project -f deploy/local/compose.yaml -f deploy/local/compose.smoke.yaml -f deploy/observability/compose.yaml ps
```

The local dashboard shows the latest private probe, coverage, latency and observed success ratio. A missing sample means unknown availability. The Collector's OTLP endpoint is internal and accepts only the metric named verikyb.synthetic.requests for export. Resource and datapoint attributes are stripped, except the fixed synthetic service name. There is no traces or logs pipeline and no external exporter. The application already has a Langfuse-oriented OpenTelemetry implementation. Integrating its real traces with this Collector requires developer review of the exporter selection and privacy policy. Do not point existing real trace credentials or private records at this lab. Use Prometheus alert rules for probe failure, missing samples and slow responses. These are local notification conditions; an external alert delivery channel requires separate authorization.

For local automated smoke, add the deploy/observability/compose.smoke.yaml overlay to remove even the Grafana loopback port. All monitoring data is ephemeral. When finished with the known disposable review project, run the same compose files and project name with down --volumes. Do not reuse a persistent project's name for this command.

## Azure Monitor: reuse the existing apps

The current environment was provisioned with logging disabled to control cost. Verify its actual configuration and billing before enabling additional diagnostic settings or a workspace. From an approved Cloud Shell session, these checks only read Azure metadata. Use the expected subscription ID from the existing deployment runbook.

```bash
az account show --query "{id:id,state:state}" -o json
az containerapp env show -g verikyb-rg -n verikyb-env --query "{location:location,logging:properties.appLogsConfiguration.destination}" -o json
DEV_ID=$(az containerapp show -g verikyb-rg -n verikyb-dev --query id -o tsv)
az monitor metrics list-definitions --resource "$DEV_ID" --query "[].{name:name.value,unit:unit}" -o table
az monitor diagnostic-settings list --resource "$DEV_ID" --query "[].{name:name,logCategories:logs[?enabled].category}" -o json
az monitor metrics list --resource "$DEV_ID" --metric Replicas,RestartCount,UsageNanoCores,WorkingSetBytes --interval PT5M --aggregation Average -o json
```

Repeat for verikyb-qa. Review Requests by revision and status code separately, compare replica count with the expected zero-to-one bounds, restart count and memory. A zero replica count without requests can be normal. Treat HTTP availability as a request-based or authorized private synthetic SLI, not a replica count. Microsoft lists the metric names and supported dimensions in [Container Apps metrics](https://learn.microsoft.com/en-us/azure/container-apps/metrics).

For a Portal dashboard, open the existing Container App, Monitoring, Metrics. Pin replica, restart, CPU, memory and request status charts to a private dashboard. Choose a short review interval during the seven-day deployment window. Before enabling metric alert rules or Log Analytics, price the actual alert and ingestion options for Central India and obtain budget approval. Reuse an approved workspace only if the data retention and access policies are acceptable. Prefer aggregate system information; omit detailed application request bodies and tracing exports. If a workspace is later authorized, use Logs in the workspace, inspect the actual table schema, and run the aggregate queries in queries.kql. Configure short reviewed retention and a daily ingestion cap where supported. The daily cap and budgets are alerts or controls with possible delays, so monitor actual charges. Rollback for a newly approved diagnostic setting is to disable that exact reviewed setting through the Portal, preserving unrelated diagnostics and any shared workspace.

Required operator permission for read-only inspection is resource-scoped Reader or Monitoring Reader with access to the selected metrics. Creating alerts or diagnostic settings requires separately scoped Azure Monitor permissions. Querying a workspace requires its authorized log access. Do not expand deployment WIF permissions for monitoring.

References: [Azure log monitoring](https://learn.microsoft.com/en-us/azure/container-apps/log-monitoring), [Prometheus alert rules](https://prometheus.io/docs/prometheus/latest/configuration/alerting_rules/), [Collector transform processor](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/processor/transformprocessor).
