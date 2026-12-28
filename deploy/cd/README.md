# Advanced CD and recovery review

The existing manual CD pipeline gives both verified Dev and QA deployments an immutable digest, revision and private HTTP receipt. It uploads a Markdown summary only after the exact revision has passed native and private HTTP checks. QA publishes its own receipt after probe cleanup. The existing CI evidence, WIF, approvals, UAT synchronization, private ingress and zero-to-one bounds remain mandatory.

## Database-backed private read

The current /health endpoint only reports process status. A stronger test makes a read-only request to the existing /auth/accounts/{username} route, which queries the account database. database_probe.py checks health, requires an anonymous request to be rejected, and then confirms a separately created active synthetic account via an environment-local API authentication reference. It neither logs the response nor mutates data or invokes a model.

Dev and QA run the UI in front of a private API, so this route can no longer be reached from outside the container and the ACA check below doesn't apply to them. The API there opens the database before it answers, and the UI starts only after that, so a new revision's /health shows that the database was reachable at startup.

The local validation uses --local-compose, the literal http://api:8000 and the isolated test stack's mounted test token. For the future ACA check, run the probe inside the existing environment using the exact HTTPS revision FQDN and the approved environment domain. The synthetic account and token reference must be approved separately for Dev and QA. Configure a narrowly scoped, version-reviewed Key Vault reference and identity for the private probe runner first. Never send a token in Job command/arguments, ARM overrides, task logs or output artifacts. The current credential-free /health job remains intact. A successful health receipt currently does not establish database readiness; the summary says so. Wire the authenticated probe and its exact revision/image-bound receipt into the protected CD gate only after the Phase 4 runtime reference configuration and database provisioning are verified.

## Rollback decision and preparation

Use the same manual CD entry point and prior verified CI image, with UAT and QA false. Before an emergency rollback, obtain the original successful release and Dev receipt from the retained Azure DevOps artifacts. Verify the pipeline definition, exact branch/commit, prior CI and CD results, ACR repository digest and trusted pipeline configuration. Do not reconstruct or edit receipts. Retrieve sanitized current app metadata and confirm the current live revision immediately before release approval. The existing Dev environment lock and private verification must run again.

The recovery.py tool prepares a plan from two pairs of protected receipts, the observed live metadata and an independently reviewed approval. It makes no Azure calls, initiates no run and cannot activate the previous revision. The expected current metadata document has exactly these fields: targetApp, revision, imageReference, internalIngress, minReplicas, maxReplicas. The approval contains approved, approvedBy, previousReceiptSha256, currentReceiptSha256, expiresAtUtc, currentSchemaFingerprint, targetSchemaFingerprint and databaseOwnerApproved. Obtain the fingerprints from the reviewed current migration head and the previous application's approved compatible migration head. Unequal fingerprints block this simple application rollback. Use a separate reviewed database recovery plan in that case.

```powershell
python -B deploy/cd/recovery.py --previous-release previous-release.json --previous-receipt previous-dev-verified.json --current-release current-release.json --current-receipt current-dev-verified.json --live live-dev-metadata.json --approval rollback-review.json
```

Verify the produced CI run ID and source commit against the live Azure DevOps UI. Confirm the selected version includes the mandatory current CI/CD controls before allowing a new run. If unavailable, stop and prepare a reviewed forward fix. The plan only covers Dev. A QA rollback also needs current UAT provenance and separate QA approval. Preserve forward-only UAT history and the protected environment.

Single revision mode is retained. Multiple-revision canary or blue-green rollout, migration orchestration and live rollback execution require separate approved configuration. Review [Container Apps revisions](https://learn.microsoft.com/en-us/azure/container-apps/revisions). The local tests exercise only sanitized synthetic evidence and private disposable containers.
