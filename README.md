# VeriKYB

Before a bank or payment firm takes on a business customer, it has to find out who the business is,
who owns and runs it, and whether any of them is sanctioned, politically exposed or in the news.

VeriKYB is a Know-Your-Business workbench for that job. Agents gather the evidence and cite it,
fixed rules suggest the risk tier, and a person makes the decision.

- **Due diligence:** an analyst creates a request. The agents return a cited summary, a 25-question
  questionnaire and a report with a PDF.
- **Review:** a reviewer decides. Choosing another risk tier needs a reason, and approving a
  high-risk customer needs a second reviewer.
- **Chat:** answers questions about the customer from the case file, and cites its evidence.
- **Admin console:** users, what the models cost, run limits, reports, and a shared library of
  policies.

One command runs all of it, the API and the UI:

| Where | Command | Settings | Data |
| --- | --- | --- | --- |
| Production, or a test server | `make run-prod` | `.env.production` | Real companies, from the live registers |
| A developer's machine | `make run-dev` | `.env` | The demo's made-up companies |

## Run it in production

A test server runs the same way, with a database of its own.

### What you need

- A Linux server with GNU make and [uv](https://docs.astral.sh/uv/), which also installs Python.
  Allow 4 GB of memory and 5 GB of disk.
- Postgres 16 or later with pgvector 0.8 or later, and an empty database that nothing else uses.
- API keys for Companies House and the FCA register. Both are free:
  [docs/data-sources.md](docs/data-sources.md) has the links, and the terms of every source.
- Outgoing HTTPS to the registers and lists named there, to the language models' provider, and to
  `huggingface.co`: the first start downloads about 900 MB of local models from it.
- Optional: a key for the language models. Without one, every model step falls back to code, and
  the pages say so.
- Optional: an SMTP account, to email temporary passwords. Without one, the admin console shows
  each password once instead.

### Start it

1. Copy `.env.production.example` to `.env.production` and fill it in. Git ignores the copy.
2. Run `make run-prod`. It installs the packages, creates the tables or brings them up to date,
   downloads the sanctions lists the first time, and runs the API and the UI. The first start takes
   several minutes. Ctrl+C stops both.
3. In another terminal, create the first admin, once. This prints a temporary password:

   ```
   uv run --no-dev --env-file .env.production verikyb users create-admin --username asha --email asha@example.com --name "Asha Rao"
   ```

4. Check that `curl http://127.0.0.1:5000/health` answers `{"status":"ok"}`. Then set up HTTPS, sign
   in as the admin, and add everyone else in the admin console.

For settings in another file, such as a test server's: `make run-prod PROD_ENV=.env.qa`.

### HTTPS

The UI listens on this machine only, and people can sign in over HTTPS only, so it needs a proxy in
front of it. In nginx:

```nginx
location / {
    proxy_pass http://127.0.0.1:5000;
    proxy_set_header Host $http_host;    # without it, every form is refused
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;             # pages follow the agents live
    client_max_body_size 60m;            # five documents of 10 MB
}
```

To try it without HTTPS, set `VERIKYB_WEB_SECURE_COOKIES=false` and open http://127.0.0.1:5000 on the
server itself.

### Keep it running

- **As services:** have systemd, or what you use, run `make api-prod` and `make web-prod` in this
  folder, so each starts with the server and again after a crash.
- **Every day:** run `make lists` for the day's sanctions lists, then restart the API to use them.
- **For a new version:** back up the database, put the new code in place, and run `make run-prod`
  again. With services, run `make db-prod` and restart both.
- **Backups:** the database, and `data/state/`, which has the only copy of the documents customers
  sent.

### Leave out the tests and the demo data

Production and test servers use neither. `make package` packs the last commit into
`verikyb.tar.gz` without them: no `tests/`, no `data/fixtures/`, no `data/synthetic/`. Unpack it on the
server and start it as above. The container image for production, built with `--target runtime`,
doesn't hold them either.

### In containers

The image built with `docker build --target runtime` holds the code and `config/`, and nothing else.
Run two containers from it, with the settings as environment variables. Both listen on port 8000.

| Container | Command | Set as well |
| --- | --- | --- |
| API | The image's own | `VERIKYB_STATE_DIR`, `VERIKYB_SANCTIONS_DIR`, `VERIKYB_CACHE_DIR` and `VERIKYB_MODELS_DIR`: folders on a volume that user 10001 can write to |
| UI | `gunicorn --config python:verikyb.web.gunicorn_conf` | `VERIKYB_API_URL`: the API's address |

Before each new version starts, run `verikyb db upgrade` once with the API's settings. The image does
not download the sanctions lists: put them in `VERIKYB_SANCTIONS_DIR` (`make lists` writes them to
`data/processed/sanctions/`).

Without `--target`, the build gives the demo image that the Dev and QA sites use. It adds the demo's
records, and one container runs both parts: the UI on `$PORT` (8000 without one), and the API on an
address that only the container itself can reach. Never use it with real customers.

### Before the first real customer

- **The risk policy** the rules cite, `config/policies/internal_risk_policy.md`, is a model. The
  firm's compliance officer has to adapt and approve it.
- **OpenSanctions** needs a commercial licence for business use. Without it, take its list out of
  `VERIKYB_SANCTIONS_LISTS`.
- **PyMuPDF**, which reads the documents, is licensed under AGPL-3.0 or commercially by Artifex.
  Check which one suits you.
- **UK companies only:** there is no live source for the Indian registry yet.

## Development

Development runs the demo: made-up companies, five demo users without passwords, and recorded
answers in place of the registers. It needs no keys, only a Postgres with pgvector on your own
machine ([on Windows, build pgvector once](https://github.com/pgvector/pgvector#windows)).

1. Create a database: `psql -U postgres -h localhost -c "CREATE DATABASE verikyb"`.
2. Create `.env` with your server's user and password:

   ```
   VERIKYB_DATABASE_URL=postgresql://postgres:<password>@localhost:5432/verikyb
   VERIKYB_TEST_DATABASE_URL=postgresql://postgres:<password>@localhost:5432/postgres
   VERIKYB_WEB_SECURE_COOKIES=false
   ```

3. Run `make setup` once, for the packages and the git hooks. Then `make run-dev` runs the whole app
   on http://127.0.0.1:5000, and reloads it when the code changes.
4. Sign in as `analyst-1` and create a request for `Ardent Freight Services Ltd`, United Kingdom.

`make test` runs the lint, the type check and the tests, and `make help` lists every command. On
Windows, run make from Git Bash.

| Path | Contents |
| --- | --- |
| `src/verikyb/agents/`, `src/verikyb/mcp_server/` | The LangGraph pipeline and its steps; the read-only tools they use |
| `src/verikyb/rules/`, `src/verikyb/guardrails/` | The risk rules; prompt-injection defence and output checks |
| `src/verikyb/chat/`, `src/verikyb/rag/` | The chat assistant; search over the policies and the evidence |
| `src/verikyb/llm/` | One door for every model call, routed from `config/models.yaml` |
| `src/verikyb/sources/`, `src/verikyb/finance/` | The registers, lists and news; filed figures, exactly as filed |
| `src/verikyb/api/`, `src/verikyb/web/` | The FastAPI service, the only part that talks to the database, the registers and the models; the Flask UI, which talks only to the API |
| `src/verikyb/db/`, `src/verikyb/accounts/` | The Postgres tables and their migrations; users and sign-in |
| `config/` | The questionnaire, thresholds, model routes, risk policy and policy corpus |
| `data/` | The demo's recordings and made-up companies, and what the app downloads: [what each folder is for](docs/data-sources.md#the-data-folder) |
| `tests/`, `deploy/` | The offline test suite; the image build and deployment scripts. [How to operate the Azure demo](docs/operations.md) |

## Licence

[Apache License 2.0](LICENSE). VeriKYB supports a decision a person makes; it is not legal or
compliance advice.
