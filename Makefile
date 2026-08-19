UV ?= uv
PYTHON := .venv/bin/python
RUFF := .venv/bin/ruff
MYPY := .venv/bin/mypy

.PHONY: help install lint format-check typecheck test test-final-image docs-gen docs-check check release-check release-artifacts migrate run worker admin compose-up

help: ## Show available commands
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "%-16s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Create .venv and install runtime plus development dependencies
	$(UV) venv --python 3.12 .venv
	$(UV) sync --extra dev

lint: ## Run Ruff lint checks
	$(RUFF) check src tests

format-check: ## Verify Ruff formatting without rewriting files
	$(RUFF) format --check src tests

typecheck: ## Run strict mypy checks over the application package
	$(MYPY)

test: ## Run the full suite with the enforced 90 percent coverage floor
	$(PYTHON) -m pytest

test-final-image: ## Build the capture image and run deterministic real-Chromium controls
	./scripts/run_final_image_tests.sh

docs-gen: ## Regenerate .env.example and the README config table from src/config.py
	$(PYTHON) scripts/gen_config_docs.py
	$(PYTHON) scripts/gen_openapi.py

docs-check: ## Fail when generated config docs drift from src/config.py
	$(PYTHON) scripts/gen_config_docs.py --check
	$(PYTHON) scripts/gen_openapi.py --check

check: lint format-check typecheck test docs-check ## Run the same quality gates as CI

release-check: check test-final-image ## Run source and hardened real-browser release gates

release-artifacts: ## Build tagged source, Python, and Docker release identities
	$(PYTHON) scripts/build_release_artifacts.py

migrate: ## Apply every PostgreSQL component migration and provision the runtime role
	$(PYTHON) -m src.db.migrate

run: ## Start the FastAPI service on port 5006
	$(PYTHON) -m uvicorn src.app:app --host 0.0.0.0 --port 5006 --reload

worker: ## Start the RabbitMQ extraction worker
	$(PYTHON) -m src.workers.scrape_worker

admin: ## Start the admin interface on port 5007
	$(PYTHON) -m src.admin.app

compose-up: ## Build and run the complete local stack
	docker compose up --build
