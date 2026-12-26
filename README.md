# Autonomous Incident Investigator

A multi-agent platform that detects, investigates and diagnoses production incidents,
then recommends a fix that waits for human approval.

The full plan is in [docs/BUILD_PLAN.md](docs/BUILD_PLAN.md). **Current status: Phase 2
(single-agent investigator).** An agent, running on a local model or Gemini, investigates an
incident through two MCP servers (Prometheus and Loki), saves every tool result as evidence before it sees a summary,
and returns a structured diagnosis in which every claim cites an evidence ID. An evaluation
harness injects each fault into the Phase 1 shop and scores the agent against ground truth.

## Repository layout

```
apps/api/            FastAPI gateway (health checks, alert webhook stub)
packages/core/       aii_core: settings, structured logging, ID helpers
packages/schemas/    aii_schemas: Incident, AgentTask, AgentFinding, Evidence, Diagnosis
packages/llm/        aii_llm: provider-neutral LLMClient (text, JSON, tool calling): local or Gemini
packages/evidence/   aii_evidence: evidence store (Postgres row + S3 blob, SHA-256 checked)
packages/agents/     aii_agents: tool bridge, investigator loop, citation check, `investigate`
mcp_servers/         aii_mcp: Prometheus and Loki MCP servers (8 read-only tools)
evaluation/          aii_eval: fault -> alert -> incident -> investigation -> score (`evaluate`)
fixtures/            Example incident (INC-2026-001)
sandbox/             The shop: 7 services, fault injector, deploy registry, load generator
infrastructure/      Collector, Prometheus, Alertmanager, Loki, Tempo, Grafana, S3 configs; migrations
tests/unit/          Fast tests, no network
tests/integration/   Postgres/Redis checks and the live model smoke tests
docs/                Build plan and diagrams
```

## Prerequisites

- Python 3.12
- [uv](https://docs.astral.sh/uv/) 0.12+
- Docker with Compose v2
- For real LLM calls, one of:
  - llama.cpp (`brew install llama.cpp`) and a GGUF model, see [Local model](#local-model)
  - a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey)

## Setup

```bash
cp .env.example .env        # local model by default; for Gemini set LLM_PROVIDER and the key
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
[docs/phase1/README.md](docs/phase1/README.md) and
[docs/phase2/README.md](docs/phase2/README.md).

## Local model

The agents use a local model by default, served by llama.cpp's OpenAI-compatible server.
Download it once (2.7 GB), then keep the server running in its own terminal:

```bash
uvx --from huggingface_hub hf download lmstudio-community/Qwen3.5-4B-GGUF \
  Qwen3.5-4B-Q4_K_M.gguf --local-dir ~/models/gguf
make llm-serve
```

It listens on port 8081, because the shop gateway uses 8080. The `LOCAL_LLM_*` settings in
`.env.example` must match the server's model name and context size. To use Gemini instead,
set `LLM_PROVIDER=gemini` and `GEMINI_API_KEY`.

## Running an investigation

The agent needs a model (above) and the stack from `make up`. Break the shop,
wait about a minute for the alert, then investigate:

```bash
make fault FAULT=connection_leak DURATION=300
make investigate                      # uses fixtures/inc_2026_001.json, started 2 minutes ago
make evidence ID=evd_...              # open any evidence ID the diagnosis cites
```

The run prints the diagnosis (suspected service, fault category, root cause, claims with
their evidence IDs), the tool calls and the token totals, and saves the full record to
`var/runs/<investigation_id>.json`. See [packages/agents/README.md](packages/agents/README.md)
for how the loop, budgets and citation check work.

## Evaluating the investigator

```bash
make eval        # every fault once (~30 min): inject, wait for the alert, investigate, score
make eval-leak   # the Phase 2 exit criterion: connection_leak five times
```

A run passes when the diagnosis names the right service and fault category and every
citation is valid. Results go to `var/eval/<timestamp>.jsonl` and a table on screen.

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
| `make up-platform` | Start only Postgres, Redis, the S3 store and the API |
| `make migrate` | Apply database migrations (also run by `make up`) |
| `make investigate INCIDENT=…` | Run the investigator on an incident file |
| `make evidence ID=evd_…` | Show a stored piece of evidence and the summary the model saw |
| `make eval` / `make eval-leak` | Score the investigator against injected faults |
| `make fault FAULT=… DURATION=…` | Inject a fault (`make faults` lists them) |
| `make faults-status` | Recent faults with ground truth and recovery status |
| `make deploy SERVICE=… VERSION=… CONFIG=…` | Deploy through the registry |
| `make dashboards` | Regenerate Grafana dashboards |
| `make test` | Run all tests; integration tests skip if services are down |
| `make llm-serve` / `make llm-bench` | Serve or benchmark the local model |
| `make test-llm` | Call the local model and Gemini for real, skipping whichever isn't set up |
| `make lint` | Ruff lint, format check and Pyright |
| `make fmt` | Auto-fix lint issues and format |
| `make secrets` | Scan the repo for secrets with gitleaks |
| `make clean` | Stop services and delete their data volumes |

## Using the LLM client

Agents call `LLMClient`, never a provider or SDK directly. The client owns retries,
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
- pytest with real Postgres, Redis and S3 containers, after applying migrations
- Docker builds of the API and sandbox images, and a Compose config check
- A gitleaks scan of the full git history

The live Gemini smoke test runs in CI only if you add a `GEMINI_API_KEY` repository secret.

## Secrets

`.env` is git-ignored. Only `.env.example` is committed. The pre-commit hook and CI both run
gitleaks.
