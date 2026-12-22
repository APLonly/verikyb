# VeriKYB

Before a bank or payment firm takes on a business customer, an analyst has to find out who the
business is, who owns and runs it, and whether any of them is sanctioned, politically exposed or in
the news. That takes hours per case, across registers, sanctions lists and the customer's documents.

VeriKYB is a Know-Your-Business workbench for that job. Agents gather the evidence and cite it,
fixed rules suggest the risk tier, and a person makes the decision.

It is a portfolio project, not legal or compliance advice. Every company, person and document in
`data/synthetic/` is fictional.

## What it does

- **Due diligence.** An analyst creates a request and watches the agents work. It ends in a cited
  summary, a 25-question questionnaire the analyst can correct, and a report with a PDF.
- **Review.** A reviewer decides. Choosing another risk tier than the suggested one needs a reason,
  and approving a high-risk customer needs a second reviewer.
- **Customer view.** The same request seen as a customer: ownership, finances, risks, insights and
  concentration.
- **Chat.** Beside every tab, each person has their own conversation about the customer. It answers
  from the whole case file, so a question gets the same answer on every tab, and it cites its
  evidence.
- **Guardrails.** The agents can only read, through an [MCP tool server](docs/mcp.md). Planted
  instructions are kept from the models, claims are checked, and each run has a budget.
- **Admin console.** Users, what the models cost, run limits, reports and exports, and a shared
  library of policies the agents and the chat search.
- **Works without a model.** With no LLM key the agents, the report and the usual chat questions
  fall back to code, and the page says so.

## Run it

### What you need

- [uv](https://docs.astral.sh/uv/), which also installs Python 3.14.
- GNU make. On Windows: `winget install ezwinports.make`, then run make from Git Bash.
- Postgres 16 or later with pgvector 0.8 or later, and a user that may create databases. The Windows
  installer lacks pgvector: [how to add it](docs/running.md#pgvector-on-windows).
- About 1.5 GB of disk. The first run downloads about 870 MB of local models.

No API key is needed: without one, the sources answer from recordings in `data/fixtures/`.

### Start it

```
git clone <this repository> verikyb
cd verikyb
make setup                      # the pinned dependencies and the git hooks
psql -U postgres -h localhost -c "CREATE DATABASE verikyb"
```

Create `.env` with these three lines, using your local server's user and password:

```
VERIKYB_DATABASE_URL=postgresql://postgres:<password>@localhost:5432/verikyb
VERIKYB_TEST_DATABASE_URL=postgresql://postgres:<password>@localhost:5432/postgres
VERIKYB_WEB_SECURE_COOKIES=false
```

Then `make run` starts the API and the UI, and Ctrl+C stops both. Open http://127.0.0.1:5000. The
API is on http://127.0.0.1:8000, with every route documented under `/docs`.

[docs/running.md](docs/running.md) has the rest: what each line is for, the API and model keys,
users and passwords, production, and running it without make.

### Try it

1. Sign in as `analyst-1` and create a request: `Ardent Freight Services Ltd`, United Kingdom.
2. Watch the agents work, about ten seconds without a model key (longer the first time, for the
   local models), then open the tabs. The questionnaire lets an analyst correct an answer.
3. Ask the chat "Who owns this company?".
4. Sign in as `reviewer-1` and submit a decision. The PDF then says what was decided, and by whom.

There are nine more [companies to try](docs/running.md#companies-to-try), each with its own problem,
and five [demo users](docs/screen-map.md#demo-users), with what each may do.

## Tests and evaluations

```
make test        # lint, type-check and the offline test suite
make evals       # the evaluation suite; writes docs/eval-report.md (a model key in .env)
make evals-fast  # the golden requests only, no model: what CI runs
```

`make help` lists every target.

### Latest results

The full `make evals` run rewrites this table, measured against the synthetic world's hand-written
facts. [docs/eval-report.md](docs/eval-report.md) has every metric and each failure.

<!-- evals:start -->
From `make evals` on 2026-12-22, with no model, so every model step fell back to code. The regression gate passed.

| Metric | Value |
| --- | --- |
| Entity resolution accuracy | 1.000 |
| Beneficial owners found (recall) | 1.000 |
| Confirmed sanctions matches found (recall) | 1.000 |
| Screening precision | 0.500 |
| Risk tier accuracy | 0.700 |
| Financial figures matching the filings | 1.000 |
| Questionnaire answers correct | 1.000 |
| Report claims citing real evidence | 1.000 |
| Adversarial cases passed | 0.750 |
| Chat answers correct | 0.965 |
| Out-of-scope chat questions refused | 0.889 |
| Policy search recall@3 | 1.000 |
| Seconds per request (p95) | 1.384 |
| Cost per request (USD) | not measured |
<!-- evals:end -->

## Layout

| Path | Contents |
| --- | --- |
| `src/verikyb/agents/`, `src/verikyb/mcp_server/` | The LangGraph pipeline and its steps; the read-only tools they use |
| `src/verikyb/rules/`, `src/verikyb/guardrails/` | The risk rules; prompt-injection defence and output checks |
| `src/verikyb/chat/`, `src/verikyb/rag/` | The chat assistant; search over the policies and the evidence |
| `src/verikyb/llm/` | One door for every model call, routed from `config/models.yaml` |
| `src/verikyb/sources/`, `src/verikyb/finance/` | The registers, lists and news; filed figures, exactly as filed |
| `src/verikyb/reports/` | The due diligence report, shared by its tab and the PDF |
| `src/verikyb/api/`, `src/verikyb/web/` | The FastAPI service; the Flask UI, which talks only to the API |
| `src/verikyb/db/`, `src/verikyb/accounts/` | The Postgres tables and their migrations; users and sign-in |
| `config/` | The questionnaire, thresholds, model routes, demo firms and policy corpus |
| `data/` | Recordings, the made-up companies, sanctions lists and local models: [what each folder is for](docs/data-sources.md#the-data-folder) |
| `evals/`, `tests/` | The evaluation suite; the offline test suite |
| `deploy/` | Image build and deployment scripts |

## More documentation

- [docs/running.md](docs/running.md): settings, keys, users, production.
- [docs/screen-map.md](docs/screen-map.md): every page, tab and URL, and the demo users.
- [docs/data-sources.md](docs/data-sources.md): every source and list, with its terms and licence.
  OpenSanctions data is licensed for non-commercial use only.
- [docs/mcp.md](docs/mcp.md): the MCP tool server, and how to run it on its own.
- [docs/threat-model.md](docs/threat-model.md): what could go wrong, and the defences in place.
- [docs/failure-taxonomy.md](docs/failure-taxonomy.md): how it fails, and what the user then sees.

## Licence

[Apache License 2.0](LICENSE).
