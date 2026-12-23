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
.PHONY: help setup test fix run-dev run api web run-prod api-prod web-prod db-prod lists package record data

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

# Development: the demo, with the settings in .env

run-dev: ## Development: the whole app, API and UI, reloading on code changes; Ctrl+C stops both
	$(MAKE) -j2 api web

run: run-dev ## The same as run-dev

api: ## Development: the API alone, on http://127.0.0.1:8000
	uv run $(ENV_FILE) uvicorn verikyb.api.app:create_app --factory --port 8000 --reload

web: ## Development: the UI alone, on http://127.0.0.1:5000
	uv run $(ENV_FILE) flask --app verikyb.web.app:create_app run --port 5000 --debug

# Production, and a test server: the settings are in .env.production (start from .env.production.example),
# or already in the environment. Another file, or another address for the UI:
#   make run-prod PROD_ENV=.env.qa WEB_BIND=0.0.0.0:5000
PROD_ENV ?= .env.production
WEB_BIND ?= 127.0.0.1:5000
PROD := uv run --locked --no-dev $(if $(wildcard $(PROD_ENV)),--env-file $(PROD_ENV))
LISTS := data/processed/sanctions/ofac_sdn.jsonl
ifeq ($(OS),Windows_NT)
# gunicorn runs on Linux and macOS only: this one is for trying production out on Windows.
WEB_SERVER := flask --app verikyb.web.app:create_app run --port 5000
else
WEB_SERVER := gunicorn --config python:verikyb.web.gunicorn_conf --bind $(WEB_BIND)
endif

# Whatever the settings file says; and Flask is not to read development's .env on its own.
db-prod api-prod web-prod: export VERIKYB_ENVIRONMENT := production
web-prod: export FLASK_SKIP_DOTENV := 1

run-prod: db-prod $(LISTS) ## Production: the whole app; tables, sanctions lists, then the API and the UI; Ctrl+C stops both
	$(MAKE) -j2 api-prod web-prod

api-prod: ## Production: the API alone, on http://127.0.0.1:8000
	$(PROD) uvicorn verikyb.api.app:create_app --factory --host 127.0.0.1 --port 8000

web-prod: ## Production: the UI alone, on http://127.0.0.1:5000
	$(PROD) $(WEB_SERVER)

db-prod: ## Production: create the tables, or bring them up to date
	@$(if $(wildcard $(PROD_ENV)),,echo "There is no $(PROD_ENV) here: the settings are those already in the environment.")
	$(PROD) verikyb db upgrade

lists: ## Production: download today's sanctions lists (network); then restart the API
	uv run --locked --no-dev python data/scripts/download.py

$(LISTS): # the first time only
	$(MAKE) lists

package: ## Pack the last commit into verikyb.tar.gz for a server: no tests, no demo data (see .gitattributes)
	git -c core.autocrlf=false archive --format=tar.gz --prefix=verikyb/ --output=verikyb.tar.gz HEAD

# Demo data

data: ## Build the synthetic world, then download the lists and policies (network)
	uv run python data/synthetic/generate.py
	uv run python data/scripts/download.py

record: ## Record the real demo firms into data/fixtures (keys from .env; GLEIF needs none)
	uv run $(ENV_FILE) python data/scripts/record.py

# The evaluations' targets, where that folder is: git does not hold it.
-include internal/Makefile
