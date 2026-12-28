# Operating VeriKYB

How to release, check and recover the VeriKYB demo on Azure. It describes the setup as of 28 December 2026. The linked guides have the details.

## What runs where

| Part | Where |
| --- | --- |
| CI: checks, tests, release image | Azure Pipelines, `azure-pipelines.yml` |
| CD: deploys a tested image | Azure Pipelines, `azure-pipelines.backend.yml`, started by hand |
| Images | Azure Container Registry `verikybacrps2026` |
| Dev | Container App `verikyb-dev`: one container with the UI, and the API private behind it |
| Health check | Container Apps job `verikyb-health-probe`, inside the same environment |
| Database | Hosted PostgreSQL with pgvector, demo data only |
| Secrets | A Key Vault for each environment. The app reads them with its own identity |
| QA and UAT | Prepared in the pipeline, not deployed yet |

Dev sleeps when nobody uses it, and never runs more than one copy. The first visit after a sleep is slower while the app starts.

## Release to Dev

1. Merge the reviewed PR into `dev`. Wait for CI to pass.
2. Run `APLonly.verikyb` on `dev` with **Build and publish a trusted release image** ticked. Both stages must pass. Note the run ID.
3. Run the CD pipeline on `dev` with that run ID. Leave the QA and UAT boxes unticked.
4. Check that `DeployDev` is green, then open the site and sign in.
5. Open a PR from `dev` to `main`.

Merge nothing into `dev` between steps 2 and 3. CD only accepts an image built from the latest commit on the branch.

## When something fails

| Message or symptom | Likely cause | What to do |
| --- | --- | --- |
| CI is green, but CD finds no `ci-image` | The run only ran the tests | Build again with the release box ticked |
| `CI did not validate this exact commit` | `dev` moved after the build | Build a new image from the latest commit |
| `needs exactly the approved settings` | A setting was added to or removed from the app by hand | Compare it with [the list of approved settings](../deploy/azure/README.md#prepare-an-app-for-its-first-release) |
| `Settings must be Key Vault references` | A setting holds text instead of a reference | Replace it with a Key Vault reference, and change the exposed secret |
| `needs at least 1.5 vCPU` | The app is too small to load its models | Set 1.5 vCPU and 3 GiB |
| The new revision never becomes healthy | Often the database: wrong address, or not reachable | Read the revision's logs, then check the database |
| The site refuses you with 403 | Your address isn't on the allow list | Update the IP rule |
| The image scan fails | A new High or Critical finding | Update the package, or have the project owner approve a dated exception |

A failed check before the update changes nothing in Azure. Find the cause before running CD again.

## Close the site quickly

This makes Dev private again. It keeps the app, its data and its IP rules.

```bash
az containerapp ingress update -g verikyb-rg -n verikyb-dev --type internal -o none
```

## Go back to an earlier version

Prefer a new fix, or a revert merged into `dev`, released in the usual way. To return to an older image, follow [the recovery guide](../deploy/cd/README.md#rollback-decision-and-preparation) and check first that the older version works with the current database tables. A live rollback on Azure has not been practised yet.

## Regular checks

| When | Check |
| --- | --- |
| Each release | Both pipelines are green, and you can sign in |
| Each week | Cost so far this month, with [the cost guide](../deploy/finops/README.md) |
| Each month | Old images in the registry, IP rules, and who has access to Key Vault |
| Before 24 January 2027 | The approved image-scan exceptions expire. Fix or renew them |

The service target is 99.5% successful health checks over 30 days. [The reliability guide](../deploy/reliability/README.md) explains how to measure it. Nothing measures it on Azure yet.

## Known gaps

- **Uploaded documents are not permanent.** They are stored in the container and can be lost when it restarts or sleeps. This needs permanent storage before UAT.
- **Demo users have no passwords.** The IP allow list is the only lock on Dev. [Turn the demo sign-in off](../deploy/azure/README.md#open-the-dev-site-to-everyone) before opening the site to everyone.
- **No AI key in Dev.** AI answers have not been tested on Azure.
- **No backup has been restored from the hosted database.** The backup drill uses test databases only.
- **The budget sends alerts only.** It doesn't stop spending.

## Who decides

| Decision | Who |
| --- | --- |
| Pipelines, Azure setup, deployments, monitoring | DevOps |
| Application code, AI prompts, database tables | Developers |
| Public access, spending, scan exceptions, real data | Project owner |
| Merging into `dev` and `main` | The code owner reviews |
