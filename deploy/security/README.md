# CI source, Terraform and image checks

This patch targets dev with PostgreSQL-backed release smoke and Terraform adoption already merged. The Quality job checks the tracked source and Terraform on PRs. A manually requested trusted image build also scans the Docker archive after the database-backed smoke test. No check requires an Azure account, application secrets or a Docker registry login.

| Check | Input and decision |
|---|---|
| Gitleaks 8.30.1 | Scans a clean snapshot of Git-tracked files using the pinned scanner. The exact root paths .env.example and .env.production.example are omitted without being opened. A designated reviewer must inspect template changes separately for placeholders and accidental secrets. A tracked credential or state filename in the deny list stops preparation before copying that file. Potential findings fail Quality. Only a filename, line and rule are printed. UAT still needs its separate approved scan of reachable Git history. |
| Checkov 3.4.15 | Scans the Terraform configuration with its built-in rules and the repository's adoption policy. The mandatory policy checks the existing resource group name and region. Skips, parsing errors, an absent mandatory result or a failed rule block the check. Live data resources and Azure role assignments need their own review. |
| Trivy 0.77.0 | Reads the exact smoke-tested archive. The SHA-256 must match build evidence before and after scanning. The archive tag and config hash must agree with the scan and SBOM. The scanner must report OS and language packages. Any HIGH or CRITICAL finding blocks image handoff unless an approved exception covers it. A finding with a published fix always blocks. |
| CycloneDX SBOM | Keeps a package inventory and the image configuration identity. The sanitized summary includes package names, versions, severity, advisory IDs and the vulnerability database timestamp. A successful inventory alone cannot authorize publishing. |

The smoke test records Docker's local `buildImageId`. A classic Docker archive must name the exact tag and hash its configuration to that ID. A dual-format archive must also contain a single OCI manifest. The verifier checks the manifest and config digests, descriptor sizes, layer hashes and layer order against Docker's view. The tested ID must match the verified manifest or its verified config. Trivy and the SBOM must identify that config. A nested index or ambiguous tag blocks scanning. Inspect the builder driver and export format before retrying. Keep provenance enabled and retain the publisher hold until the actual hosted format passes.

## Exceptions

`exceptions.json` lists findings that have no fix yet. Each entry names the CVE, severity, exact package versions, reason, owner and last valid day. The scan ignores the whole file until `approval` is filled in. The project owner approves by reviewing the pull request that sets it:

```json
"approval": {"approvedBy": "GitHub login", "approvedOn": "YYYY-MM-DD", "reference": "pull request link"}
```

An exception lasts at most 30 days from the approval. It stops applying after `expiresOn`, when the package version or severity changes, or when a fix is published. Accepted findings stay in the report. To renew one, check the advisory again and open a new pull request.

The scanner image digests are in `scan.py`. Docker may download these public images. The CVE database fetch has network access and mounts only its new cache directory. The runs that see source, IaC or the archive use a read-only root, dropped capabilities and no network. The pipeline uses a fresh Docker client configuration. Scanners receive neither a host Docker socket nor credentials. The CVE database must be no more than 24 hours old. Hosted-agent disk space, pull limits, clock drift and database outages can stop a run. A retry needs a complete fresh check.

For local review on a Linux Docker host with Python 3.11 or newer, run the following from a clean checkout. The last command uses the archive and sibling `build-image.json` produced by the real build script, and a new output directory. It can exit nonzero after writing a complete findings report.

```bash
python3 -I -B deploy/security/scan.py --source-only
python3 -I -B deploy/security/scan.py --iac-only
python3 -I -B deploy/security/scan.py --archive "$IMAGE_ARCHIVE" --reports "$SCAN_REPORTS"
```

The trusted job can retain a complete `ci-security` report after a policy failure. The separate `ci-image-build` handoff requires success. The publisher also has a hard rollout hold. Keep it until the reviewed candidate passes real smoke and security checks, the hosted controls have been verified and the team approves a separate change. CI and CD continue to use distinct service connections.

For each finding, compare the package and installed version with the SBOM, verify the vendor advisory and assign remediation to the base-image or dependency owner. Rebuild from reviewed inputs, run the same smoke test and scan the new archive. Review scanner version or policy updates as code. Never hand-edit receipts. Restrict access and retention of the SBOM and findings in Azure DevOps. The checks use hosted-agent minutes and artifact storage when run there. Confirm existing quotas before a hosted run.

The source scanner protects PR feedback. An approved release additionally needs evidence for the exact binary that will be deployed. This design reuses the existing Docker archive and CI controls. A dedicated registry scanner or a managed scanning service would need a separate budget and permission review.

References: [Gitleaks](https://github.com/gitleaks/gitleaks), [Checkov custom policies](https://www.checkov.io/3.Custom%20Policies/YAML%20Custom%20Policies.html), [Trivy SBOM](https://trivy.dev/latest/docs/supply-chain/sbom/).
