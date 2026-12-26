.DEFAULT_GOAL := help
.PHONY: help install up up-platform urls down logs ps test test-unit test-llm lint fmt typecheck \
	check seed secrets clean faults fault faults-status revert deploy deployments dashboards \
	migrate migration investigate eval eval-leak evidence llm-serve llm-bench

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install: ## Install dependencies and git hooks
	uv sync
	uv run pre-commit install

GIT_SHA := $(shell git rev-parse --short HEAD 2>/dev/null)

up: ## Start everything (platform, sandbox, observability, load) and wait until healthy
	SANDBOX_GIT_SHA=$(GIT_SHA) docker compose up -d --build --wait
	@$(MAKE) --no-print-directory migrate
	@$(MAKE) --no-print-directory urls

up-platform: ## Start only the platform: Postgres, Redis and the API
	docker compose up -d --build --wait postgres redis s3 api
	@$(MAKE) --no-print-directory migrate

urls: ## Print the local URLs
	@echo "Grafana         http://localhost:3000"
	@echo "Shop gateway    http://localhost:8080"
	@echo "Fault injector  http://localhost:8090/docs"
	@echo "Locust          http://localhost:8089"
	@echo "Prometheus      http://localhost:9090"
	@echo "Alertmanager    http://localhost:9093"
	@echo "Platform API    http://localhost:8000/docs"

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

test-llm: ## Call real models (local needs llm-serve, Gemini needs GEMINI_API_KEY)
	uv run pytest -m llm -o log_cli=true -o log_cli_level=INFO

# Local model. The port, alias and context size match LOCAL_LLM_* in .env.example.
# 9B instead: make llm-serve MODEL_NAME=qwen3.5-9b MODEL_FILE=$HOME/models/gguf/Qwen3.5-9B-Q4_K_M.gguf
MODEL_FILE ?= $(HOME)/models/gguf/Qwen3.5-4B-Q4_K_M.gguf
MODEL_NAME ?= qwen3.5-4b
LLM_PORT ?= 8081
LLM_CTX ?= 16384

llm-serve: ## Serve the local model on port 8081 (Ctrl+C to stop)
	llama-server -m "$(MODEL_FILE)" -a $(MODEL_NAME) --host 127.0.0.1 --port $(LLM_PORT) \
		-c $(LLM_CTX) -np 1 -ngl all -fa on --cache-ram 1024 --ctx-checkpoints 8 --metrics

llm-bench: ## Benchmark the local model (stop llm-serve first)
	llama-bench -m "$(MODEL_FILE)" -ngl 99 -fa on -p 1024,4096 -n 128 -r 3 --delay 8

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

seed: ## Seed data (the fault injector records baseline deployments itself on start)
	@echo "Nothing to seed: the fault injector records baseline deployments when it starts."

FAULT ?= connection_leak
DURATION ?= 180

faults: ## List available faults
	uv run faults types

fault: ## Trigger a fault: make fault FAULT=connection_leak DURATION=180
	uv run faults trigger $(FAULT) --duration $(DURATION)

faults-status: ## Show recent faults with ground truth and recovery status
	uv run faults status

revert: ## Revert a fault now: make revert ID=flt_...
	uv run faults revert $(ID)

deploy: ## Deploy a service: make deploy SERVICE=payments VERSION=v1.9.1 CONFIG='{"pool_size":50}'
	./sandbox/deploy.sh $(SERVICE) $(VERSION) '$(or $(CONFIG),null)' '$(REASON)'

deployments: ## Show the deploy registry history
	uv run faults deployments

migrate: ## Apply database migrations (Alembic)
	uv run alembic upgrade head

migration: ## Create a migration: make migration MSG="add investigations table"
	uv run alembic revision -m "$(MSG)"

INCIDENT ?= fixtures/inc_2026_001.json

investigate: ## Investigate an incident: make investigate INCIDENT=fixtures/inc_2026_001.json
	uv run investigate --incident $(INCIDENT)

eval: ## Run every fault through the investigator once and score it (~30 min)
	uv run evaluate --keep-going

eval-leak: ## Exit-criteria run: connection_leak five times
	uv run evaluate --fault connection_leak --repeat 5 --keep-going

evidence: ## Show a stored piece of evidence: make evidence ID=evd_...
	uv run python -m aii_evidence.show $(ID)

dashboards: ## Regenerate Grafana dashboard JSON
	uv run python infrastructure/grafana/build_dashboards.py

secrets: ## Scan the working tree and git history for secrets
	uv run pre-commit run gitleaks --all-files

clean: ## Stop services and delete their data volumes
	docker compose down -v
