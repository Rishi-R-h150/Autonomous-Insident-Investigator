.DEFAULT_GOAL := help
.PHONY: help install up down logs ps test test-unit test-llm lint fmt typecheck check seed secrets clean

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install: ## Install dependencies and git hooks
	uv sync
	uv run pre-commit install

up: ## Start Postgres, Redis and the API, and wait until healthy
	docker compose up -d --build --wait

down: ## Stop all services (keeps data volumes)
	docker compose down

logs: ## Follow service logs
	docker compose logs -f

ps: ## Show service status
	docker compose ps

test: ## Run all tests (integration tests skip if services are down)
	uv run pytest

test-unit: ## Run unit tests only
	uv run pytest tests/unit

test-llm: ## Call Gemini for real (needs GEMINI_API_KEY)
	uv run pytest -m llm -o log_cli=true -o log_cli_level=INFO

lint: ## Lint, check formatting and type-check
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright

fmt: ## Auto-fix lint issues and format code
	uv run ruff check --fix .
	uv run ruff format .

typecheck: ## Type-check only
	uv run pyright

check: lint test ## Everything CI runs

seed: ## Load seed data (nothing to seed until Phase 1)
	@echo "No seed data yet. Phase 1 adds the sandbox and fault records."

secrets: ## Scan the working tree and git history for secrets
	uv run pre-commit run gitleaks --all-files

clean: ## Stop services and delete their data volumes
	docker compose down -v
