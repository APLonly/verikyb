# Local Kubernetes engineering lab

This optional chart runs VeriKYB in a throwaway [kind](https://kind.sigs.k8s.io) cluster on one computer: the UI, the API and PostgreSQL with pgvector, each in its own pod. It is for learning and practice. Dev, QA and UAT stay on Azure Container Apps, with their own pipelines, and nothing here touches Azure.

The chart accepts only the `verikyb-kind` namespace and a locally loaded `verikyb-local:dev-<commit>` image. Put no real credentials in this cluster.

## Review without a cluster

Use Helm 4.3.3 and kind 0.33.0, and check their published checksums. The kind node image is pinned to Kubernetes 1.37.0 by digest. `image.tag` in `chart/values.yaml` names the commit the image was built from.

```powershell
helm lint deploy/kubernetes/chart --namespace verikyb-kind --strict
helm template verikyb deploy/kubernetes/chart --namespace verikyb-kind
helm template verikyb deploy/kubernetes/chart --namespace verikyb-kind --set autoscaling.enabled=true
```

Every Service is ClusterIP. The pods run as non-root with a read-only root filesystem, no Linux capabilities and no service account token.

The network policies allow only UI to API, API to database, and DNS. kind's own network plugin enforces them.

## Operator-only local cluster creation

Start Docker Desktop first and allow it 4 GB of memory. The default image already holds the demo records and policies, so the chart needs no other image. Build it as [the local guide](../local/README.md) describes, which names it `verikyb-local:phase2`, then name it after its commit.

```powershell
$app = 'verikyb-local:dev-363c170'
docker tag verikyb-local:phase2 $app
kind create cluster --config deploy/kubernetes/kind.yaml
kubectl --context kind-verikyb-kind create namespace verikyb-kind
kubectl --context kind-verikyb-kind label namespace verikyb-kind pod-security.kubernetes.io/enforce=restricted
kind load docker-image $app --name verikyb-kind
```

Generate disposable random secrets using the following operator procedure. Do not display their contents or use a production database. Kubernetes Secret encoding alone does not encrypt the values; these values are synthetic and local.

```powershell
function New-LabHex {
    $bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return (($bytes | ForEach-Object { $_.ToString('x2') }) -join '')
}
$temp = Join-Path $env:TEMP ('verikyb-kind-secrets-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $temp | Out-Null
try {
    $admin = New-LabHex
    $appPassword = New-LabHex
    [IO.File]::WriteAllText((Join-Path $temp 'admin-password'), $admin)
    [IO.File]::WriteAllText((Join-Path $temp 'app-password'), $appPassword)
    [IO.File]::WriteAllText((Join-Path $temp 'database-url'), "postgresql://verikyb:${appPassword}@verikyb-database:5432/verikyb")
    [IO.File]::WriteAllText((Join-Path $temp 'token'), (New-LabHex))
    [IO.File]::WriteAllText((Join-Path $temp 'signing-key'), (New-LabHex))
    kubectl --context kind-verikyb-kind -n verikyb-kind create secret generic verikyb-local-db --from-file="admin-password=$temp/admin-password" --from-file="app-password=$temp/app-password" --from-file="database-url=$temp/database-url"
    if ($LASTEXITCODE -ne 0) { throw 'Database Secret creation failed' }
    kubectl --context kind-verikyb-kind -n verikyb-kind create secret generic verikyb-local-api --from-file="token=$temp/token"
    if ($LASTEXITCODE -ne 0) { throw 'API Secret creation failed' }
    kubectl --context kind-verikyb-kind -n verikyb-kind create secret generic verikyb-local-web --from-file="signing-key=$temp/signing-key"
    if ($LASTEXITCODE -ne 0) { throw 'Web Secret creation failed' }
} finally {
    foreach ($name in @('admin-password','app-password','database-url','token','signing-key')) {
        $path = Join-Path $temp $name
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }
    Remove-Item -LiteralPath $temp
}
```

Install the chart, wait for the pods, then open the UI at http://127.0.0.1:5000 through the port-forward. The cluster pulls the pinned PostgreSQL image itself.

```powershell
helm upgrade --install verikyb deploy/kubernetes/chart --kube-context kind-verikyb-kind --namespace verikyb-kind --wait --timeout 5m
kubectl --context kind-verikyb-kind -n verikyb-kind get pods,svc,pvc
kubectl --context kind-verikyb-kind -n verikyb-kind rollout status deployment/verikyb-api --timeout=240s
kubectl --context kind-verikyb-kind -n verikyb-kind rollout status deployment/verikyb-ui --timeout=240s
kubectl --context kind-verikyb-kind -n verikyb-kind port-forward --address 127.0.0.1 svc/verikyb-ui 5000:5000
```

Stop the port-forward after testing. Inspect Helm history and use a reviewed compatible revision number for a local rollback with helm rollback and the same context/namespace. The HPA is off by default. Only enable the one-to-two-replica local preview after an approved metrics-server setup and validating shared state and contention across replicas. The actual ACA bounds remain 0–1.

## Manual local Argo CD GitOps

Argo CD 3.6.7 is the reviewed reference version. Install only inside the dedicated local cluster using a reviewed versioned manifest from its official release. Argo CD has administrative permissions within its configured trust boundary; review its roles and restrict project sources and destinations. Do not expose its API publicly or paste its admin credentials. The proposed AppProject limits the Git source and destination to this project and local namespace. Application.example.yaml requires the exact approved commit containing this path before use. Keep automatic sync, prune and self-heal disabled. Review the diff and manually sync after local Secret/image preparation. Use either Helm's manual workflow or Argo CD ownership for the lab; do not manage the same release simultaneously without a reviewed ownership transition.

Cleanup the exact disposable kind cluster only after approving loss of its synthetic PVCs: kind get clusters, verify verikyb-kind, and then kind delete cluster --name verikyb-kind. No production cluster is touched.

References: [kind configuration](https://kind.sigs.k8s.io/docs/user/configuration/), [Kubernetes network policies](https://kubernetes.io/docs/concepts/services-networking/network-policies/), [Argo CD projects](https://argo-cd.readthedocs.io/en/stable/user-guide/projects/).
