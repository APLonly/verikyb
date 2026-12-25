# UAT promotion review and reachable-history evidence

Both UAT synchronization and QA promotion remain false by default. The existing sync helper now requires the most recent Dev stage attempt to have succeeded. A QA promotion additionally requires the latest Sync_uat stage to have completed successfully and rechecks both protected environments, including the UAT exclusive lock. Ambiguous repeated attempts fail closed. The image still comes from the original verified CI release digest.

## Operator handover

The Dev repository is APLonly/verikyb and the separate UAT repository is abhishek-tiwari-nitrr/verikyb-qa. Verify the UAT repository metadata and refs first. The writer must be a dedicated GitHub App installation or an approved expiring repository-scoped token with Contents write only on UAT. The Azure Pipelines GitHub App needs source read and build-status access scoped to the required repositories. Azure WIF remains Azure-only.

In GitHub, open the UAT repository's Settings, Rules. Create an active ruleset targeting refs/heads/main. Restrict creations and updates to the approved promotion actor, prohibit deletion and non-fast-forward updates, and restrict ruleset administration and bypass. Verify whether the repository's plan supports the chosen rule. If a necessary protection is unavailable, do not enable synchronization. Use the Azure DevOps verikyb-uat-sync environment with approval, self-approval disabled, exclusive lock and pipeline-specific authorization. QA has a separate approval. The operator can inspect rulesets and refs with these read-only commands, using their existing approved GitHub authentication.

```powershell
gh api repos/abhishek-tiwari-nitrr/verikyb-qa/rulesets --jq '.[] | {id,name,enforcement,target}'
gh api repos/abhishek-tiwari-nitrr/verikyb-qa/branches --jq '.[].name'
git ls-remote --refs https://github.com/abhishek-tiwari-nitrr/verikyb-qa.git
```

Inspect the individual ruleset in GitHub rather than treating its name as proof. Verify permitted bypass actor and targeted branch, and confirm no unauthorized branch or tag. The normal fast-forward push and the exclusive lock protect against concurrent writes only when the promotion actor is the only permitted writer.

## Prepare and review history clearance

The history_scan.py helper runs a pinned, redacted Gitleaks scan on an independently prepared complete bare clone. It validates the exact approved commit/tree, refuses shallow history, alternate objects and replace refs, and scans history reachable from the approved commit, including merge-parent diffs. The scanner has no network or credential mounts. The command prints metadata, counts, a report checksum and the commit, file, rule and line of each unreviewed finding. It never prints a value, and it deletes the redacted report. An unreviewed finding or a malformed response prevents clearance. This scan is one input to human review; consider scanner coverage of binary, encoded and large objects and investigate ignored history outside its supported formats.

Git history cannot be cleaned without changing commit IDs, so `history_reviewed.json` lists false positives that were checked by hand. Each entry names one exact commit, file, rule and line, with a reason. Add an entry only through a reviewed pull request, after proving that the value is not a secret. If a value is or was real, do not list it: revoke it first. The command needs Python 3.14.

These are operator-only commands after reviewing the approved Dev release and without writing to UAT.

```powershell
$commit = '<approved-40-character-source-commit>'
$tree = '<approved-40-character-tree-id>'
$bare = Join-Path $PWD 'verikyb-approved-history.git'
git clone --bare --no-tags --single-branch --branch dev https://github.com/APLonly/verikyb.git $bare
git -C $bare cat-file -t $commit
git -C $bare rev-parse "${commit}^{tree}"
python -B deploy/uat/history_scan.py --bare-repository $bare --commit $commit --tree $tree
```

Use the branch from the actual release if it is main. The expected tree must match the protected release artifact; the bare clone and reports stay outside Git. Record the complete sanitized JSON and tool outcome through the approved security review. Only after a reviewer accepts a result with no unreviewed findings, reads the reviewed list and completes any additional history review should they produce the existing protected clearance JSON in README.md. Set scanReference to the reviewed report's retained reference and checksum. Bind the clearance to the exact release commit/tree and expected UAT tip, with the agreed expiry. A scan result by itself is not approval.

When authorized, run the existing CD pipeline with the correct successful branch CI run, enable syncUat, and leave promoteQa false for source-only validation. Verify the committed UAT SHA/tree and publisher digest against Dev evidence. A later authorized run may request both actions; the separate QA approval and reverified UAT evidence remain mandatory. Do not initialize UAT, execute any push or enable QA until both repositories, protected resources and approvals have been verified by Prakhar.

References: [GitHub repository rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets), [Azure Pipelines approvals and checks](https://learn.microsoft.com/en-us/azure/devops/pipelines/process/approvals), [Gitleaks](https://github.com/gitleaks/gitleaks).
