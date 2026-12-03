# Build once and deploy the same image

This change prepares the VeriKYB build and deployment flow locally. It does not
authorize a service connection, start a pipeline, push an image or change Azure.
Release-image publishing is disabled by default. Existing branch and PR quality
checks continue to run without Azure credentials.

## What the timeout evidence establishes

The reported failures occur while uv connects to `files.pythonhosted.org` for
locked package downloads. Different runs name different packages, including
`reportlab`, `grpcio`, `langgraph` and `tokenizers`. Dependency resolution succeeds
before the connection timeout. The five-retry message confirms the retry setting
is in effect; increasing retries did not establish reliable connectivity.

The available logs do not establish whether DNS, routing, a proxy, TLS transport
or connection concurrency is responsible. A successful local build uses a
different machine and network. Image pulls and Debian downloads also do not
prove that PyPI HTTPS works inside a BuildKit `RUN`. The separate network
diagnostic pipeline remains useful; these changes do not run it or claim to
resolve the underlying network fault.

Moving the application build to trusted CI removes dependency downloads from CD.
A cold CI build can still fail if its network cannot reach a required package.
Such a run must not produce an eligible release.

## Release flow

1. Preserve GitHub PR reviews and the existing Ruff, formatting, mypy, pytest and
   JUnit checks. PR validation has no image-publishing service connection.
2. After the configuration and permissions below are separately approved, queue
   CI for the intended protected `dev` or `main` commit with
   `publishReleaseImage=true`. The default remains `false`, so a normal
   quality-only CI run has no release image to deploy.
3. Run the production Docker build and `/health`, `/docs` and `/openapi.json`
   smoke checks in a job without Azure credentials. Build the application image
   once and publish the `ci-image-build` transfer artifact containing the Docker
   archive and its evidence.
4. A fresh publisher job verifies the selected source, archive and image metadata,
   loads the archive and pushes it to the existing ACR. It does not start the
   application or install application dependencies. It publishes the small
   `ci-image` evidence artifact with the pushed immutable registry digest.
5. Queue CD manually using that exact completed, successful CI run ID and source
   commit. CD checks the authenticated Azure DevOps run metadata, the evidence
   and the registry digest. It does not build an image, install dependencies or
   select a tag such as `latest`.
6. CD creates its own release/session evidence, then deploys the same digest to
   the protected Dev environment. Existing identity, ingress, scale, port and
   private HTTP verification remain required. A scaled-to-zero state alone is
   insufficient for a successful runtime receipt.
7. Keep UAT synchronization and QA promotion disabled. If separately enabled in
   a future reviewed run, they require the successful Dev receipt, UAT source
   provenance and protected approvals. QA uses the identical image digest.

```mermaid
flowchart LR
  Q[CI quality checks] --> B[Credential-free build and smoke tests]
  B --> T[ci-image-build archive and evidence]
  T --> P[Fresh authorized publisher job]
  P --> R[ACR image by digest]
  P --> E[ci-image evidence]
  E --> C[Manual CD exact-run verification]
  R --> C
  C --> D[Protected Dev deployment and private HTTP proof]
  D --> U[UAT and QA remain disabled by default]
```

The CI definition ID is a trusted setting, currently `1`. A successful older
quality-only run is not a substitute for the successful run that produced the
selected image. A push can succeed before a later CI step fails; CD must still
reject that failed or incomplete CI run. Missing or expired evidence and missing
registry images stop CD. There is no automatic rebuild or tag-based fallback.

CI records build facts while its run is still executing. The final CI status and
result come from the authenticated Azure DevOps API when CD validates the run.
The local Docker-reported `buildImageId` and pushed registry `digest` are recorded
separately; they must not be assumed to be interchangeable.
CD-owned run IDs and promotion flags are generated for the current CD session;
they must not be accepted from an arbitrary producer JSON file.

## Separate approval and permissions

The proposed CI publisher contains the literal placeholder
`REPLACE_WITH_VERIFIED_ACR_ONLY_WIF`. It is deliberately not a claim that a new
service connection exists. Before enabling publishing:

1. Separately approve and configure a verified build-only workload identity
   federation service connection, then replace the placeholder with its exact
   literal name through the normal PR process.
2. Grant only the registry access required for the publisher: `AcrPush` and any
   required registry metadata Reader access, scoped to
   `verikybacrps2026`. Do not grant app deployment permissions, resource-group or
   subscription Contributor, role-assignment rights, or registry admin access.
3. Authorize only the intended trusted build pipeline. Do not enable access for
   all pipelines. Keep resource administration separate from pipeline editing.
4. Configure service-connection checks outside YAML for the allowed protected
   branches `refs/heads/dev` and `refs/heads/main`; require protection and fail
   when protection cannot be verified. Review required-template or approval
   checks and pipeline queue/edit permissions as appropriate.
5. Ensure the CD Build Service can view the selected CI definition/run and
   download its artifacts. Retain the existing CD environment permissions,
   approval checks, locks and private-probe permissions.

The existing `verikyb-azure-wif` connection remains the CD connection. Its current
principal also has Dev/QA app Contributor permissions. Authorizing it for CI
would expose those permissions to CI; a new CI authorization is not implicit in
this code change. No passwords, registry admin credentials or API keys are
introduced.

Compile-time PR/branch exclusion and the disabled publishing parameter reduce
accidental use. They do not replace server-side checks: someone able to edit a
YAML file can change its conditions. Protect source branches, the service
connection, pipeline permissions and artifact administration.

The publisher uses a fresh agent so dependency installers and the application
smoke-test process do not share an agent with its WIF login. Its source checkout
provides the reviewed DevOps verification helpers; it does not execute the
application. Digests and checksums bind content to trusted pipeline evidence;
they are not an independent image signature or proof against a compromised
pipeline administrator.

## Cache behavior

| Cache | Purpose and boundary |
| --- | --- |
| CI host uv Cache@2 | Reuses uv downloads for locked host dependency installation. Key includes OS, architecture, Python, uv and `uv.lock`. Always run the locked sync and quality checks. |
| BuildKit local layer Cache@2 | Explicitly exports/imports Docker build layers across fresh hosted agents. The Docker builder and its cache directory are separate from the host uv cache. |
| ACR release image | Required immutable release artifact. CD verifies and deploys it; it is not a disposable dependency cache. |

The Docker layer cache uses a per-commit key with a constrained dependency-input
restore prefix. BuildKit also validates the actual Dockerfile, base and context
inputs; a restored cache is never an instruction to trust a stale image. A new
commit can save updated cache content because Azure cache entries are immutable.
Each cache is saved only after its owning job succeeds. Do not skip a locked
sync or a security/test check just because Cache@2 reports a hit.

`UV_NO_CACHE=1` remains in the Docker builder. It disables persistent uv cache
reuse, so merely adding a uv cache mount would not help. It does not disable
reuse of a complete Docker dependency layer. `UV_LINK_MODE=copy` and both locked
production sync commands remain unchanged.

The host `.venv` is not copied into the image. Ubuntu host and Debian builder
glibc/Python/platform differences can change which wheels are compatible. A host
cache hit therefore does not prove that an offline Docker installation can
succeed. No offline wheel-bundle guarantee is introduced.

Caches can miss after lockfile, Dockerfile, dependency-input, platform or tool
changes, eviction, expiry or a new visible branch scope. A cold build still
downloads packages and may fail. There is no promise that a dependency will be
downloaded only once forever. Azure scopes PR cache writes separately from
trusted target-branch caches; retain that isolation and avoid publishing caches
that contain credentials or application secrets.

## Alternatives considered

| Approach | Decision |
| --- | --- |
| A. Trusted CI pushes one verified image to ACR; CD consumes its digest | Preferred and prepared here. Publishing stays disabled until the build-only WIF name, permissions and server-side protections are approved. |
| B. CI publishes a verified Docker archive or an offline wheel bundle when it cannot push | An archive handoff to CD could preserve a single application build using existing CD authorization, but adds a large transfer and delays the registry digest until CD pushes. A wheel bundle needs explicit platform/build-backend completeness and does not by itself avoid rebuilding. These are alternatives, not automatic fallbacks implemented here. |
| C. External BuildKit registry cache | Deferred. It needs a compatible builder, explicit export/import, trust separation and ACR storage/cleanup review. The prepared local layer cache avoids adding registry cache data. |

## Cost, retention and cleanup

No new Azure resource or paid monitoring/network service is introduced. ACR Basic
continues its existing recurring charges. Retained release images can increase
storage use; shared layers may reduce duplication, but actual retained bytes
must be measured. The new pipeline does not purge or delete registry content.

The archive between build and publisher jobs can be hundreds of megabytes and
adds upload/download time and hosted-agent usage. Azure documents pipeline
caching and pipeline artifacts as available without storage charges; hosted
parallel-job/minute entitlements and other usage still need review. Do not infer
that every pipeline run or Azure image operation is free.

Keep the INR 500/month target in the all-in cost review. It is not a spending
cap, and this implementation invents no cost estimate. Before enabling trusted
publishing, agree on a small release-retention policy and inspect existing
storage and subscription spending.

Retain the CI run and its evidence together with the ACR digest for as long as
that release may be deployed or audited. Delete old archives/images only through
a separately reviewed manual cleanup process, after checking active revisions
and retained release references. A cache can be disposable; a required release
artifact cannot silently disappear. If evidence or an image is removed, CD must
fail closed instead of rebuilding it.

Local smoke containers, temporary Docker authentication directories and temporary
builder state are cleaned up by their owning job. Cache directories intended for
the Cache@2 post-job save remain until that save; the hosted agent is temporary.
No automatic Azure resource deletion, registry purge or role assignment is added.

## Validation and rollout

CI explicitly runs the offline DevOps suites in `deploy/ci` and `deploy/azure`
in addition to the existing application tests, with separate JUnit reporting.

Local validation covers YAML/Bash/Python syntax, cache hit/miss command selection,
archive and digest/source binding, rejected failed/untrusted/mismatched producers,
missing artifacts, and preservation of private runtime and promotion gates.
Mocks do not establish a successful Azure pipeline run, registry push or private
HTTP request. Server-side YAML compilation, service-connection checks and the
first trusted build/CD run require separate approval.

Do not enable UAT/QA as part of the first rollout. First review the local diff,
configure the separately approved build-only identity and pipeline access, run
trusted CI for one approved exact commit, then select that successful run in a
separately approved manual Dev CD execution. Verify the deployed digest and
private HTTP receipt before considering any promotion.

References: [Azure cache behavior and isolation](https://learn.microsoft.com/en-us/azure/devops/pipelines/release/caching?view=azure-devops),
[specific-run artifact downloads](https://learn.microsoft.com/en-us/azure/devops/pipelines/tasks/reference/download-pipeline-artifact-v2?view=azure-pipelines),
[approvals and branch-control checks](https://learn.microsoft.com/en-us/azure/devops/pipelines/process/approvals?view=azure-devops),
[uv cache safety](https://docs.astral.sh/uv/concepts/cache/),
[Docker cache backends](https://docs.docker.com/build/cache/backends/).
