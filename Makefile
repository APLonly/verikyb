# Install make:
#   Windows : winget install ezwinports.make   (or: choco install make / scoop install make)
#   macOS   : xcode-select --install           (or: brew install make, then run as gmake)
#   Linux   : sudo apt install make            (Debian/Ubuntu)
#             sudo dnf install make            (Fedora/RHEL)

# Install uv (also downloads Python and creates .venv for you):
#   Windows : winget install astral-sh.uv
#             (or: powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex")
#   macOS   : brew install uv
#             (or: curl -LsSf https://astral.sh/uv/install.sh | sh)
#   Linux   : curl -LsSf https://astral.sh/uv/install.sh | sh
#   Any OS  : pip install uv
#
# First-time setup order:  install make -> install uv -> make setup

.DEFAULT_GOAL := help
.PHONY: help setup test fix api web run record data evals evals-fast judge redteam

ENV_FILE := $(if $(wildcard .env),--env-file .env)

help: ## List the targets
	@uv run python scripts/help.py $(MAKEFILE_LIST)

setup: ## Install the pinned dependencies and the git hooks
	uv sync --locked
	uv run pre-commit install

test: ## Lint, type-check and run the offline test suite
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pytest

fix: ## Auto-fix lint issues and reformat
	uv run ruff check --fix .
	uv run ruff format .

api: ## Run the API on http://127.0.0.1:8000, reloading on code changes
	uv run $(ENV_FILE) uvicorn verikyb.api.app:create_app --factory --port 8000 --reload

web: ## Run the UI on http://127.0.0.1:5000, reloading on code changes
	uv run $(ENV_FILE) flask --app verikyb.web.app:create_app run --port 5000 --debug

run: ## Run the API and the UI together; Ctrl+C stops both
	$(MAKE) -j2 api web

data: ## Build the synthetic world, then download the lists and policies (network)
	uv run python data/synthetic/generate.py
	uv run python data/scripts/download.py

record: ## Record the real demo firms into data/fixtures (keys from .env; GLEIF needs none)
	uv run $(ENV_FILE) python data/scripts/record.py

evals: ## Run the evaluation suite, write docs/eval-report.md, fail on a regression (a model with keys in .env)
	uv run $(ENV_FILE) python -m evals.run_evals

evals-fast: ## The golden requests only, no model and no ML models: what CI runs
	uv run python -m evals.run_evals --fast --model none --report evals/out/eval-report-fast.md

judge: ## Judge each report claim against its evidence with DeepEval, write docs/judge-report.md (after make evals; a key in .env)
	uv run $(ENV_FILE) --script evals/judge.py

redteam: ## Red-team the chat of a running API (make api) with DeepTeam, write docs/redteam-report.md (a key in .env)
	uv run $(ENV_FILE) --script evals/redteam.py
