# Local Compose and CI image checks for VeriKYB

The Compose project in `deploy/local` targets the current checkout. Keep the wheelhouse outside Git. It covers the local API and UI services in [#33](https://github.com/APLonly/verikyb/issues/33) and prepares the smoke checks for [#104](https://github.com/APLonly/verikyb/issues/104). The single-container Azure design still requires a reviewed production WSGI server and shutdown strategy.

## Prepare

Use Linux amd64 containers and a current Docker Compose installation. The API build requires a verified wheelhouse for this exact checkout. An earlier dependency bundle can fail the lockfile or project hash check. To prepare a new one from the source checkout on Linux amd64 with Python 3.14, pip and uv 0.12.5 installed, run the following. A cache miss downloads public packages.

```bash
python deploy/ci/prepare_wheelhouse.py prepare --directory "$(dirname "$(pwd -P)")/verikyb-phase2-wheelhouse"
```

Alternatively, extract the matching trusted CI `ci-dependency-seed` artifact into the sibling `verikyb-phase2-wheelhouse` directory next to the repository. The directory must directly contain `manifest.json`, `requirements.txt` and `wheels/`. The Dockerfile verifies the bundle before installing offline.

## Validate and exercise locally

Run from `deploy/local` in PowerShell. The first two Compose commands only validate the configuration. The remaining commands build and start an isolated local stack and exercise it. Stop on the first failed command.

```powershell
$env:COMPOSE_DISABLE_ENV_FILE = '1'
docker-compose -f compose.yaml config --quiet
docker-compose -f compose.yaml config --services
docker-compose -f compose.yaml build api
docker-compose -f compose.yaml pull database
docker-compose -f compose.yaml up --no-build --pull never --wait --wait-timeout 240
docker-compose -f compose.yaml exec -T ui python /opt/preview/smoke.py
docker-compose -f compose.yaml ps
```

The single app image supplies both services. Open `http://127.0.0.1:5000`. Only the UI has a published host port. The smoke check requires successful UI and API health endpoints, a rendered homepage, demo login buttons fetched through the authenticated API, and a local stylesheet. It requires HTTP 401 for anonymous account, Swagger and OpenAPI requests, then verifies authenticated Swagger, the schema and active demo accounts from PostgreSQL. It also checks CSRF rejection, a valid synthetic session and logout.

## Disposable image check

After building the image and pulling the pinned database, run `python verify_image.py verikyb-local:phase2` in this folder with Python 3.14 and a local Docker engine. Compose must support `!reset`. This is an alternative to starting the interactive stack. It reuses the image without building or pulling and verifies the image ID of each application service. The smoke override removes host port publishing and makes every network internal.

The runner uses a unique project and removes that project's containers, networks and volumes in a final cleanup step. After an interruption, inspect the exact printed project name with `docker-compose -p <project> -f compose.yaml ps --all` before considering cleanup. Never remove volumes belonging to a persistent project.

## Release build integration

The trusted image job in `azure-pipelines.yml` calls `deploy/ci/build_image.sh`. It verifies the source and local image labels, then passes the image tag and ID to `verify_image.py`. The runner pulls only the digest-pinned PostgreSQL image on the agent, verifies the resolved Compose configuration and starts the services with `--no-build --pull never`. It checks each application container against that ID and emits the HTTP result only after cleanup succeeds. The builder checks the ID again before writing `smoke.json` and saving the image archive. Any missing evidence, failed request, image switch or cleanup error stops the build.

Keep `publishReleaseImage` false for normal CI. During the rollout, a separate false condition on `PublishImage` holds the ACR publisher even for an explicitly requested trusted build. A build-only rehearsal can create the internal CI build artifact. Review the hosted smoke result, scanner policies, artifact and release authorization before changing the hold. Keep the hold covered by the contract tests.

If verification fails, check Docker Compose support for [port reset](https://docs.docker.com/reference/compose-file/merge/) and [health waiting](https://docs.docker.com/reference/cli/docker/compose/up/), the pinned database pull, and the presence of the synthetic replay and policy folders in the checkout. Check database readiness and migration errors before troubleshooting the UI. Keep raw logs private. A live deployment requires a separate database and migration plan, independent replay configuration and approved secret references.

## Local security and lifecycle

- The one-shot initializer runs with a read-only root filesystem, all capabilities dropped and no network. It creates independent random credentials in project-scoped Docker volumes. Each consumer mounts only its required volumes, read-only. Anyone who administers the Docker engine can access these volumes. Use synthetic data on a trusted development machine.
- PostgreSQL uses the reviewed 16.14 / pgvector 0.8.2 image digest. Initial setup installs the extension and gives the application role permission to create schema objects. The application role cannot create databases or roles. Development startup runs the real migrations. Preserve the database, app data and their key volumes together across restarts.
- The UI and API run as UID/GID 10001 with dropped capabilities, read-only root filesystems and bounded memory. The API reads replay fixtures and policy data from two read-only binds. The internal database network excludes the UI. The API has no external network. Model-dependent journeys require approved local model data in the app volume. OCR and additional browser journeys require separate validation.
- The threaded Flask development server and HTTP session cookies apply only to the loopback demo. Keep the cloud UI behind TLS, preserve private ingress and secure cookies, and use an approved production server before deploying the combined image.

Stop only this Compose project with `docker-compose -f compose.yaml down`. This preserves its volumes. Inspect project ownership and data retention before any separate volume deletion. Avoid printing or sharing container environments, volumes, raw responses or customer records.
