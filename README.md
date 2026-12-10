# VeriKYB

A Know-Your-Business workbench for compliance analysts. Agents gather and structure the
evidence, deterministic rules set the risk tier, and a person makes the decision.

## Run it

You need [uv](https://docs.astral.sh/uv/) and GNU make (on Windows, run make from Git Bash).

    make setup    # install the pinned dependencies and the git hooks
    make test     # lint, type-check and run the offline test suite
    make data     # build the synthetic world, download the lists and policies (network, no key)
    make run      # the API on http://127.0.0.1:8000 and the UI on http://127.0.0.1:5000

`make api` and `make web` start one each, in separate terminals. `make data` skips a list
downloaded less than a day ago, and prints the policies to save by hand (FATF and RBI block
scripts). `make record` records the real demo firms from the live APIs into `data/fixtures`:
GLEIF always, and SEC EDGAR, Companies House and the FCA register when their keys are in `.env`,
the only place it reads them from; the tests replay those recordings offline.

Copy `.env.example` to `.env` for the settings. With the API running, `/health` reports its
status and version, and `/docs` documents every route.

## Layout

| Path | Contents |
| --- | --- |
| `src/verikyb/models/` | Pydantic domain schemas shared by agents, API, UI and evals |
| `src/verikyb/settings.py` | Runtime settings, read only from environment variables |
| `src/verikyb/config.py` | Loads the YAML config and checks it at start |
| `src/verikyb/llm/` | The LLM gateway: one door for every model call, routed from config |
| `src/verikyb/api/` | The FastAPI service; `api/schemas.py` is its contract with the web UI |
| `src/verikyb/sources/` | The data sources; `http.py` replays recordings offline, records live answers and keeps each source's rate limit |
| `src/verikyb/finance/` | Filed financial figures, exactly as filed, behind one provider interface |
| `data/` | `fixtures/`: recorded answers and the synthetic sanctions list; `scripts/`: `record.py` and `download.py`; `synthetic/`: the fictional companies (`companies.yaml`), `generate.py`, which writes their recordings and documents the same way every time, and `ground_truth.json`, their expected outcomes |
| `docs/data-sources.md` | Every source and list, with its terms, rate limit and licence |
| `src/verikyb/web/` | The Flask UI: app factory, blueprints, templates sharing `base.html`, and `api_client.py`, its only way to the API |
| `config/` | Questionnaire, thresholds, high-risk countries, model routes |
| `tests/` | The offline test suite |
