# VeriKYB

Before a bank or payment firm takes on a business customer, an analyst has to establish who the
business is, who owns and runs it, and whether any of them is sanctioned, politically exposed or
in the news. That means hours per case across company registers, regulators, sanctions lists and
the customer's own documents, with every finding traced to its source.

VeriKYB is a Know-Your-Business workbench for that job. Agents gather and cite the evidence,
deterministic rules set the suggested risk tier, and a person makes the decision.

It is a portfolio project, not legal or compliance advice. Every company, person and document in
`data/synthetic/` is fictional.

## What it does

- **Due diligence workspace.** An analyst creates a request (a company name or number, the UK or
  India, up to five documents) and follows the agents live: the step under way, what is being done
  in it, how long each took, and how full the model's context is. The request then shows an
  evidence-cited summary, a 25-question KYB questionnaire the agents fill in (analysts correct
  answers, each change with a reason and an audit trail entry) and a due diligence report,
  downloadable as a PDF, which says whether a decision has been submitted and by whom.
- **Review with checks.** A reviewer approves or rejects. Choosing a risk tier other than the
  suggested one needs a reason, and approving a high-risk customer needs a second, different
  reviewer.
- **Customer workspace.** The same request seen as a customer: profile with the ownership
  hierarchy, finances with charts and ratios, every risk flag with the policy rule behind it,
  insights, and concentration measures.
- **A chat beside every tab.** It answers only from that request's evidence, cites it, says so when
  the evidence has no answer, and streams its reply, saying meanwhile what it is doing and how much
  of the model's context it uses. The questions it suggests are those of whoever is signed in: an
  analyst prepares the request, a reviewer decides on it.
- **Agents with guardrails.** A LangGraph pipeline whose agents reach every source through a
  read-only MCP tool server ([docs/mcp.md](docs/mcp.md)). Prompt injections in documents and chat
  are kept from the models, claims are checked against the evidence, and each run has a budget.
- **An admin console.** Admins create, change, deactivate and delete users (each new user is
  emailed a temporary password), and see what the models cost: every call is recorded, by day,
  model, user and request, priced from the provider's price list. When the models do not answer, the
  same page says why, and tests them again. They also set how many tokens one run may use: each
  model call is checked against it before it is sent. An admin may do an analyst's and a reviewer's
  work too, recorded as the admin's; a high-risk approval still needs two people.
- **A shared library.** Admins upload policies and guidance (PDF, Markdown or text); the agents and
  the chat search them beside the internal policy, FATF and RBI guidance, for the jurisdictions
  each applies to, and everyone signed in can read them. Each passage is screened for prompt
  injection before it can reach a model.
- **Reports and exports.** Requests by status, decision and risk tier, turnaround, overrides,
  each analyst's and reviewer's work, and spend per request; every request as CSV, and every chat
  question with its answer as JSON Lines, for QA and model training.
- **Works without a model.** With no LLM key every model step falls back to code, the report and the
  usual chat questions included, and the page says so, which is how the demo runs offline.

## Run the demo

### What you need

- [uv](https://docs.astral.sh/uv/). It downloads Python 3.14 and creates the virtual environment.
- GNU make. On Windows: `winget install ezwinports.make`, then run make from Git Bash. No make? See
  [Without make](#without-make).
- Postgres 16 or later, with the pgvector extension, version 0.8 or later: a server on your machine
  for development and the tests, and any hosted one (Supabase, Azure, Neon) for production. A user
  that may create databases: the tests make a throwaway one on each run. Hosted Postgres usually
  has pgvector; on Linux and macOS it is a package (`postgresql-16-pgvector`, `brew install
  pgvector`). The Windows installer lacks it: build it once with Visual Studio Build Tools (the
  "Desktop development with C++" workload), in an "x64 Native Tools Command Prompt" run as
  administrator, with `set "PGROOT=C:\Program Files\PostgreSQL\18"`, then
  `nmake /F Makefile.win` and `nmake /F Makefile.win install` in a clone of
  [pgvector](https://github.com/pgvector/pgvector).
- About 1.5 GB of disk and a network connection the first time. The first run downloads about
  870 MB of local models (search, reranking and the prompt-injection classifier) into
  `data/models/`.

No API key is needed. Without one, the sources answer from recordings in `data/fixtures/` and the
model steps fall back to code.

### Start it

```
git clone <this repository> verikyb
cd verikyb
make setup                      # the pinned dependencies and the git hooks
psql -U postgres -h localhost -c "CREATE DATABASE verikyb"
```

Then create `.env` with these three lines, using your local server's user and password:

```
VERIKYB_DATABASE_URL=postgresql://postgres:<password>@localhost:5432/verikyb
VERIKYB_TEST_DATABASE_URL=postgresql://postgres:<password>@localhost:5432/postgres
VERIKYB_WEB_SECURE_COOKIES=false
```

and start it:

```
make run                        # the API and the UI; Ctrl+C stops both
```

The API creates its tables when it first starts. Open http://127.0.0.1:5000; the API is on
http://127.0.0.1:8000, where `/docs` documents every route and `/health` reports its status.

What each line is for:

- `VERIKYB_DATABASE_URL`: where every table lives. A database records whether development or
  production first used it, and the API refuses one marked for the other, so never point a
  development run at production's database.
- `VERIKYB_TEST_DATABASE_URL`: a server on this machine for the tests and the evaluations, which
  create and drop their own databases there. They refuse to run against anything else.
- `VERIKYB_WEB_SECURE_COOKIES=false`: the session cookie is otherwise sent over HTTPS only, and
  some browsers drop it on `http://`, so signing in seems to do nothing.

Don't copy `.env.example` as it is: its placeholder values (`xx`) would be used as real keys. Copy
only the lines you have values for.

### Walk through it

1. **Sign in** as `analyst-1`. Signing in as another user is how you switch persona: see
   [Demo users](#demo-users).
2. **Create a request:** *New request*, customer name `Ardent Freight Services Ltd`, United
   Kingdom. The run takes about ten seconds without a model key, longer the first time, when it
   downloads its local models. The page shows what the agents are doing as they do it.
3. **Open the tabs.** The summary has the evidence, open issues, screening and the audit trail. The
   questionnaire lets an analyst correct an answer. The report downloads as a PDF. The six customer
   tabs are under *Customers*.
4. **Ask the chat** beside any tab, for example "Who owns this company?".
5. **Decide:** sign in as `reviewer-1`, open the request and submit a decision in the panel beside
   the due diligence tabs. The PDF then says what was decided, and by whom.

#### Companies to try

The synthetic world has ten customers, each built to show one case. Create a request with the name
(or the number) and the jurisdiction below.

| Company | Jurisdiction | Number | What it shows |
| --- | --- | --- | --- |
| Larkfield Ventures Ltd | United Kingdom | 99000101 | Ownership three levels deep |
| Quillon Trade Finance Ltd | United Kingdom | 99000102 | Circular ownership |
| Ardent Freight Services Ltd | United Kingdom | 99000103 | Director shared with a sanctioned company |
| Brookmere Analytics Ltd | United Kingdom | 99000104 | Name close to a sanctioned person, but a different person |
| Calder & Finch Payments Ltd | United Kingdom | 99000105 | Overdue accounts; small company that files a balance sheet only |
| Hollin Bay Money Ltd | United Kingdom | 99000106 | FCA permissions changed since the last review |
| Saraswati Agro Exports Private Limited | India | U46201MH2016PTC990107 | Transliterated name variant |
| Vindhya Textiles Private Limited | India | U13209MP2018PTC990108 | Missing GST certificate |
| Konkan Spice Traders Private Limited | India | U46309GA2015PTC990109 | Expired document |
| Deccan Polymer Works Private Limited | India | U22209MH2017PTC990110 | Address on the document differs from the registry |

The document cases need the customer's documents. `make data` draws them into
`data/synthetic/documents/`, each file named by the company's number, ready to upload on the
*New request* form.

#### More data, real firms and models

- `make data` builds the synthetic documents and downloads the public sanctions lists (network, no
  key). It skips a list downloaded less than a day ago, and prints the policies to save by hand
  (the FATF and RBI sites block scripts). Without the lists, screening uses the synthetic list only
  and says which lists are missing.
- `make record` records the real demo firms (`config/demo_set.yaml`) from the live APIs into
  `data/fixtures/`: GLEIF always, and SEC EDGAR, Companies House and the FCA register when their
  keys are in `.env`, the only place it reads them from. The tests replay those recordings offline.
- A model key in `.env` (see `.env.example`) turns on the model steps: reading documents, judging
  screening hits, writing the report and answering in the chat. Model routes are in
  `config/models.yaml`.

#### Users and sign-in

People sign in with a username and password. Admins create accounts in the admin console: the new
user is emailed a temporary password, which works for 7 days and must be replaced at the first
sign-in. Five wrong passwords in a row lock an account for 15 minutes; an admin's password reset
lifts the lock. Deactivating a user, giving them another role or resetting their password signs
them out at once.

Production starts with no accounts. Create the first admin from the command line, which prints a
temporary password once:

```
uv run verikyb users create-admin --username asha --email asha@example.com --name "Asha Rao"
```

The emails go through any SMTP server (Gmail, Brevo, SendGrid, Office 365), set in `.env`:
`VERIKYB_SMTP_HOST`, `VERIKYB_SMTP_PORT`, `VERIKYB_SMTP_USERNAME`, `VERIKYB_SMTP_PASSWORD`,
`VERIKYB_SMTP_SENDER`, and `VERIKYB_PUBLIC_URL` for the sign-in link. Without a server, or if it
refuses, the console shows the admin the temporary password once, to pass on in person.

#### Production

With `VERIKYB_ENVIRONMENT=production` it starts clean, and nothing of the demo reaches it:

- Its database is marked production when `verikyb db upgrade` first runs on it, and refuses a
  development run. It has no demo accounts, and its first request is KYB-01.
- It never reads `data/fixtures/`, the demo's recordings and synthetic world. The sources answer
  live, so the API needs their keys to start (`VERIKYB_COMPANIES_HOUSE_API_KEY`,
  `VERIKYB_FCA_EMAIL`, `VERIKYB_FCA_API_KEY`, `VERIKYB_SEC_USER_AGENT`). It keeps its own copy of
  each answer in `data/cache/` (`VERIKYB_CACHE_DIR`), reused for `VERIKYB_CACHE_TTL_HOURS` and
  served when a source is down or busy.
- India is not offered: its registry here is the demo's synthetic stand-in. Requests are for UK
  companies.
- Every customer is screened, against the downloaded lists only. Put them in
  `VERIKYB_SANCTIONS_DIR`: `uv run python data/scripts/download.py` writes them to
  `data/processed/sanctions/`. Each screening says which lists it could not search.
- `VERIKYB_DEMO_MODE=true`, `VERIKYB_SOURCES=replay` or `VERIKYB_SCREEN_REAL_FIRMS=false` there
  stops it at start-up, naming the setting.

### Without make

In two terminals, from the repository:

```
uv sync --locked
uv run --env-file .env uvicorn verikyb.api.app:create_app --factory --port 8000
uv run --env-file .env flask --app verikyb.web.app:create_app run --port 5000
```

The `verikyb` command drives the same pipeline without the UI, for example
`uv run verikyb run "Ardent Freight Services Ltd" --jurisdiction GB`. `uv run verikyb --help`
lists its commands.

## Screen map

Every page is server-rendered. HTMX swaps a tab's content without a full reload, but every tab
still has its own URL, so it can be bookmarked and shared. Request IDs look like `KYB-01`.

```mermaid
flowchart LR
    Home["/ : where the work stands"] --> Login["/login : username and password"]
    Login --> DD["/due-diligence/ : requests, filters"]
    DD --> New["/due-diligence/new : create, upload"]
    New --> DDTabs["/due-diligence/KYB-01/summary<br/>/questionnaire /report<br/>(+ report.pdf)"]
    DD --> DDTabs
    Login --> Cust["/customers/ : one row per request"]
    Cust --> CTabs["/customers/KYB-01/summary<br/>/profile /finances /risks<br/>/insights /concentration"]
    DDTabs <--> CTabs
```

### Pages

| Page | Method | URL | What it shows |
| --- | --- | --- | --- |
| Home | GET | `/` | To a visitor, what VeriKYB is; signed in, how many requests are at each stage, what waits for a review and the latest requests; open without signing in |
| Health | GET | `/health` | For the platform's probes: the UI is up; open without signing in |
| Sign in | GET | `/login` | Username and password, and in demo mode the demo users, one button each; open without signing in |
| Change password | GET | `/account/password` | The current or temporary password, then the new one twice; an account on a temporary password is sent here before any other page |
| KYB requests | GET | `/due-diligence/` | Every request, newest first, filtered by search, status, risk tier and assignee (the filters stay in the URL) |
| New KYB request | GET | `/due-diligence/new` | Customer name, company number, jurisdiction and up to five documents (PDF, PNG or JPEG) |
| A request | GET | `/due-diligence/KYB-01` | Redirects to its summary tab |
| Report PDF | GET | `/due-diligence/KYB-01/report.pdf` | The report as a PDF, named with `-draft` until a decision is submitted |
| Customers | GET | `/customers/` | One customer per request, newest first, searched by name, company number or request ID |
| A customer | GET | `/customers/KYB-01` | Redirects to its summary tab |
| Library | GET | `/library/` | The documents admins uploaded for the agents and the chat to search, with whether each is indexed; everyone signed in reads and downloads them, admins also upload, index again and delete |
| A library document | GET | `/library/<document_id>/file` | The document's file, always as an attachment |
| Admin console | GET | `/admin/` | Redirects to its users; admins only |
| Users | GET | `/admin/users` | Every account, filtered by search, role and status, 50 to a page |
| New user | GET | `/admin/users/new` | Full name, email, username and role; the user is emailed a temporary password |
| Spend | GET | `/admin/spend` | Whether the language models answer, and if not, why; what they cost: today, this month and the last 7, 30 or 90 days, by day (a chart and its table), by model, user, request and purpose; the models with no price; each model's price |
| Reports | GET | `/admin/reports` | Requests created in the last 7, 30, 90 or 365 days: created, decided, open and stopped; turnaround; overrides; spend per request; by week (a chart and its table), status, decision and risk tier; each analyst's and reviewer's work; the two exports |
| Settings | GET | `/admin/settings` | The run limits (tokens and model calls one run may use), their defaults, and every change with who made it |
| A user | GET | `/admin/users/<username>` | Edit the name, email and role; deactivate or activate; reset the password; delete; and the account's history |

Any other URL gets a "page not found" page; the header's links still lead back.

### Workspace tabs

Each request has nine tabs in two workspaces. Every tab shows the request ID and status in the
header, and the chat beside it. The three due diligence tabs also show the decision panel.

| Workspace | Tab | URL | What it shows |
| --- | --- | --- | --- |
| Due diligence | Summary | `/due-diligence/KYB-01/summary` | The customer, the suggested risk tier, the agents' live progress, open issues, screening and news, documents checked against the registry, the audit trail |
| Due diligence | KYB questionnaire | `/due-diligence/KYB-01/questionnaire` | 25 questions in six sections, each answer with its evidence; an analyst corrects one in place, with a reason |
| Due diligence | Due diligence report | `/due-diligence/KYB-01/report` | The report as the PDF has it, with the download |
| Customer | Summary | `/customers/KYB-01/summary` | Identifiers, regulatory status, key financials, the top three open risks |
| Customer | Profile | `/customers/KYB-01/profile` | The corporate hierarchy (a graph with a table beside it), persons with significant control, directors and officers, identifiers, FCA permissions |
| Customer | Finances | `/customers/KYB-01/finances` | Up to five years of filed figures and ratios, as charts and tables, and a US-listed parent's figures from SEC EDGAR |
| Customer | Risks | `/customers/KYB-01/risks` | Every risk flag, most severe first, with the policy rule it applies |
| Customer | Insights | `/customers/KYB-01/insights` | What the agents noticed, each with its evidence |
| Customer | Concentration | `/customers/KYB-01/concentration` | Ownership, geography and sector concentration, and the portfolio's |

### Demo users

| User | Persona | What they can do |
| --- | --- | --- |
| analyst-1 | Analyst | Create requests, correct questionnaire answers, confirm which company a request is about, retry a stopped run |
| analyst-2 | Analyst | The same: a second analyst, to see requests assigned to someone else |
| reviewer-1 | Reviewer | Decide, choose a different risk tier with a reason, clear a risk flag with a reason |
| reviewer-2 | Reviewer | The same: the second, different reviewer a high-risk approval needs |
| admin-1 | Admin | All that an analyst and a reviewer can do, and the admin console: users, spend, reports, settings and the library. A high-risk approval still needs a second person |

These five exist only in demo mode, which is development's default and refused in production;
they have no password and sign in from the buttons on the sign-in page. Everyone signed in can see
every request page and use the chat; only an admin opens the admin console. The pages hide what a
persona cannot do, and the API refuses it anyway.

### Behind the pages

What the pages' forms, HTMX and live updates call. None of these is a page of its own.

| Method | URL | What it does |
| --- | --- | --- |
| POST | `/login` | Signs in with a username and password, or as the chosen demo user |
| POST | `/account/password` | Changes one's own password; every other session of the account ends |
| POST | `/logout` | Signs out |
| POST | `/due-diligence/` | Creates a request with its documents, then opens its summary |
| PUT, POST | `/due-diligence/KYB-01/answers/<question_id>` | Saves an analyst's corrected answer (PUT from HTMX returns the row, POST without JavaScript reloads the page) |
| POST | `/due-diligence/KYB-01/decision` | A reviewer's decision |
| POST | `/due-diligence/KYB-01/second-review` | The second reviewer signs off a high-risk approval or sends it back |
| POST | `/due-diligence/KYB-01/flags/<flag_id>/clear` | A reviewer clears a risk flag, with a reason |
| POST | `/due-diligence/KYB-01/entity` | An analyst confirms which company the request is about, or none of them |
| POST | `/due-diligence/KYB-01/retry` | Runs a stopped request again, from where it stopped |
| GET | `/due-diligence/KYB-01/events` | The run's progress as server-sent events, which the summary shows live |
| POST | `/chat/<workspace>/KYB-01/<tab>` | Asks the chat beside a tab (`<workspace>` is `due-diligence` or `customer`) |
| GET | `/chat/<workspace>/KYB-01/<tab>/<message_id>` | The bubble an answer streams into, which *Try again* puts back in the page |
| GET | `/chat/<workspace>/KYB-01/<tab>/<message_id>/answer` | The answer, streamed as server-sent events |
| POST | `/library/` | An admin uploads a document (PDF, Markdown or text), indexed in the background |
| POST | `/library/<document_id>/reindex` | An admin indexes a document again |
| POST | `/library/<document_id>/delete` | An admin takes a document out of the library and of search, once confirmed |
| POST | `/admin/users` | Creates a user and emails the temporary password, or shows it once if no email could go |
| POST | `/admin/users/<username>` | Saves the user's name, email and role (a new role signs them out) |
| POST | `/admin/users/<username>/active` | Deactivates the user (signed out at once) or activates them |
| POST | `/admin/users/<username>/reset-password` | Issues a new temporary password, emailed or shown once, and lifts a lock |
| GET | `/admin/reports/requests.csv` | Every request of the period, one row each with its spend, as CSV (recorded) |
| GET | `/admin/reports/chat.jsonl` | Every chat question of the period with its answer and citations, as JSON Lines for QA and training (recorded) |
| POST | `/admin/settings` | Sets the run limits, from the next run on |
| POST | `/admin/models/check` | Asks each task's model something trivial, now, and shows which answered |
| POST | `/admin/prices` | Sets a model's price per million tokens, from a day or from now |
| POST | `/admin/users/<username>/delete` | Deletes the user, once the username is typed again; the name stays reserved |

## Tests and evaluations

```
make test        # lint, type-check and the offline test suite
make evals       # the evaluation suite; writes docs/eval-report.md (a model key in .env)
make evals-fast  # the golden requests only, no model: what CI runs
make judge       # report faithfulness with DeepEval (after make evals; a key in .env)
make redteam     # DeepTeam attacks on the chat of a running API (a key in .env)
```

`make help` lists every target.

### Latest results

The full `make evals` run rewrites this table; the full report, with every metric, what was not
measured and why, and each failure, is [docs/eval-report.md](docs/eval-report.md). The ground truth
is the synthetic world's hand-written facts, and `evals/thresholds.yaml` gates each run.

<!-- evals:start -->
Not run yet.
<!-- evals:end -->

## Layout

| Path | Contents |
| --- | --- |
| `src/verikyb/models/` | Pydantic domain schemas shared by agents, API, UI and evals |
| `src/verikyb/settings.py` | Runtime settings, read only from environment variables |
| `src/verikyb/db/` | Postgres: the tables, their migrations (`verikyb db upgrade`), the environment check, the pipeline's checkpoints |
| `src/verikyb/library.py` | The shared library: upload checks, background indexing with injection screening, deletion |
| `src/verikyb/accounts/` | Users: passwords (scrypt hashes), sign-in and lock-out, the admin's changes, the temporary-password email |
| `src/verikyb/config.py` | Loads the YAML config and checks it at start |
| `src/verikyb/wording.py` | What people read in place of errors and IDs: the summary no model wrote, why a check was not completed, each source's name |
| `src/verikyb/agents/` | The LangGraph pipeline, its steps, the screening agent and the critic |
| `src/verikyb/mcp_server/` | The read-only MCP tool server the agents use |
| `src/verikyb/llm/` | The LLM gateway: one door for every model call, routed from config |
| `src/verikyb/guardrails/` | Prompt-injection defence and output checks |
| `src/verikyb/rules/`, `src/verikyb/rag/` | The rules engine; hybrid search over the policy and the evidence |
| `src/verikyb/chat/` | The chat assistant, its history and suggested questions |
| `src/verikyb/sources/` | The data sources; `http.py` replays recordings offline, records live answers and keeps each source's rate limit |
| `src/verikyb/finance/` | Filed financial figures, exactly as filed, behind one provider interface |
| `src/verikyb/reports/` | The due diligence report, shared by its tab and the PDF |
| `src/verikyb/api/` | The FastAPI service; `api/schemas.py` is its contract with the web UI |
| `src/verikyb/web/` | The Flask UI: app factory, blueprints, templates sharing `base.html`, and `api_client.py`, its only way to the API |
| `src/verikyb/cli.py` | The `verikyb` command |
| `config/` | Questionnaire, thresholds, high-risk countries, model routes, the real demo firms, the policy corpus |
| `data/` | `fixtures/`: recorded answers and the synthetic sanctions list; `scripts/`: `record.py` and `download.py`; `synthetic/`: the fictional companies (`companies.yaml`), `generate.py`, which writes their recordings and documents the same way every time, and `ground_truth.json`, their expected outcomes |
| `evals/` | Datasets, metrics, the runner and its thresholds, the judge and red-team scripts |
| `deploy/` | Image build and deployment scripts |
| `tests/` | The offline test suite |

## More documentation

- [docs/deployment.md](docs/deployment.md): running it on your machine, as production, and on Azure.
- [docs/data-sources.md](docs/data-sources.md): every source and list, with its terms, rate limit
  and licence. Sanctions and PEP data from OpenSanctions is licensed for non-commercial use only.
- [docs/mcp.md](docs/mcp.md): the MCP tool server and how to run it on its own.
- [docs/threat-model.md](docs/threat-model.md): what could go wrong, the defences in place and the
  risk that remains.
- [docs/failure-taxonomy.md](docs/failure-taxonomy.md): how the system fails, how each failure is
  caught, and what the person using it sees.
- [docs/eval-report.md](docs/eval-report.md): the latest evaluation results.

## Licence

[Apache License 2.0](LICENSE).
