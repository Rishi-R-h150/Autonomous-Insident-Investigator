# Autonomous Incident Investigator

A multi-agent platform that detects, investigates and diagnoses production incidents,
then recommends a fix that waits for human approval.

The full plan is in [docs/BUILD_PLAN.md](docs/BUILD_PLAN.md). **Current status: Phase 1
(fault sandbox and observability).** A seven-service shop runs under load with metrics,
logs and traces in Grafana, and a fault injector breaks it on demand while recording the
ground truth. The investigator agents arrive in Phase 2.

## Repository layout

```
apps/api/            FastAPI gateway (health checks, alert webhook stub)
packages/core/       aii_core: settings, structured logging, ID helpers
packages/schemas/    aii_schemas: Incident, AgentTask, AgentFinding, Evidence, Diagnosis
packages/llm/        aii_llm: provider-neutral LLMClient + Gemini provider
sandbox/             The shop: 7 services, fault injector, deploy registry, load generator
infrastructure/      Collector, Prometheus, Alertmanager, Loki, Tempo, Grafana configs
tests/unit/          Fast tests, no network
tests/integration/   Postgres/Redis checks and the live Gemini smoke test
docs/                Build plan and diagrams
```

## Prerequisites

- Python 3.12
- [uv](https://docs.astral.sh/uv/) 0.12+
- Docker with Compose v2
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey) (only for real LLM calls)

## Setup

```bash
cp .env.example .env        # then set GEMINI_API_KEY
make install                # uv sync + git hooks
make up                     # everything: platform, shop, observability, load
make test                   # unit + integration tests
```

`make up` starts about 20 containers. Then open:

| What | URL |
| --- | --- |
| Grafana (Shop overview dashboard) | http://localhost:3000 |
| Shop gateway | http://localhost:8080 |
| Fault injector API | http://localhost:8090/docs |
| Locust load generator | http://localhost:8089 |
| Prometheus / Alertmanager | http://localhost:9090 / http://localhost:9093 |
| Platform API | http://localhost:8000/docs |

Break something and watch it:

```bash
make fault FAULT=connection_leak DURATION=180
make faults-status
```

See [sandbox/README.md](sandbox/README.md) for the faults, telemetry and deploy registry.
A file-by-file walkthrough for readers new to the code is in
[docs/phase1/README.md](docs/phase1/README.md).

Check the API:

```bash
curl localhost:8000/healthz   # {"status":"ok"}
curl localhost:8000/readyz    # {"status":"ok","checks":{"postgres":"ok","redis":"ok"}}
```

## Make targets

| Target | What it does |
| --- | --- |
| `make install` | Install dependencies and pre-commit hooks |
| `make up` / `make down` | Start or stop everything |
| `make up-platform` | Start only Postgres, Redis and the API |
| `make fault FAULT=… DURATION=…` | Inject a fault (`make faults` lists them) |
| `make faults-status` | Recent faults with ground truth and recovery status |
| `make deploy SERVICE=… VERSION=… CONFIG=…` | Deploy through the registry |
| `make dashboards` | Regenerate Grafana dashboards |
| `make test` | Run all tests; integration tests skip if services are down |
| `make test-llm` | Call Gemini for real and log the tokens used (needs `GEMINI_API_KEY`) |
| `make lint` | Ruff lint, format check and Pyright |
| `make fmt` | Auto-fix lint issues and format |
| `make secrets` | Scan the repo for secrets with gitleaks |
| `make clean` | Stop services and delete their data volumes |

## Using the LLM client

Agents call `LLMClient`, never the Gemini SDK directly. The client owns retries,
structured-output validation, token accounting and logging.

```python
from aii_core import get_settings
from aii_llm import LLMClient
from aii_schemas import Diagnosis

client = LLMClient.from_settings(get_settings())

reply = await client.generate("Summarize this alert ...", agent="supervisor")
result = await client.generate_structured(Diagnosis, "Diagnose ...", agent="hypothesis")

print(result.parsed.root_cause, client.ledger.by_agent())
```

- Retries cover rate limits (429), timeouts and 5xx errors, with exponential backoff.
- Blocked, empty, truncated or schema-mismatched responses raise typed errors from `aii_llm.errors`.
- Token usage (input, output, thinking, cached) is logged for every call and summed in `client.ledger`.
- `GEMINI_MODEL` defaults to `gemini-flash-latest`. Pin an exact model ID for reproducible runs.
- A new provider only needs to implement `LLMProvider.generate()`. `FakeProvider` covers tests.

## IDs

- Incidents: `INC-YYYY-NNN`, for example `INC-2026-001`.
- Everything else: a prefixed ULID, for example `fnd_01JD3Q7K8Z6X2V0M4N5P9R1S2T`.
  Prefixes are `inv_`, `run_`, `tsk_`, `fnd_`, `evd_` and `hyp_`.

## CI

GitHub Actions runs on every push and pull request:

- Ruff lint, format check and Pyright
- pytest with real Postgres and Redis service containers
- Docker builds of the API and sandbox images, and a Compose config check
- A gitleaks scan of the full git history

The live Gemini smoke test runs in CI only if you add a `GEMINI_API_KEY` repository secret.

## Secrets

`.env` is git-ignored. Only `.env.example` is committed. The pre-commit hook and CI both run
gitleaks.
