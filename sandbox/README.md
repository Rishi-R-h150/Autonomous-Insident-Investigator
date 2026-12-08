# Sandbox: the shop the investigator investigates

A seven-service e-commerce app that emits real metrics, logs and traces, plus a
fault injector that breaks it on demand and records the ground truth.

New to this code? Read [docs/phase1/README.md](../docs/phase1/README.md). It walks
every file, with the code and an explanation of each import.

```
gateway ─▶ auth
   │
   ├────▶ cart ─────────────▶ inventory        (cart caches the catalog in Redis)
   │
   └────▶ orders ─┬─▶ inventory   (reserve stock)
                  └─▶ payments ─▶ provider-mock (external payment provider)
                        │
                  shop Postgres (orders + payments)
```

All seven services share one package (`src/aii_sandbox`) and one Docker image; each
runs in its own container (see `compose.yml`). Locust (`loadgen/`) sends ~20 req/s.

## Telemetry

| Signal | Path | Where to look |
| --- | --- | --- |
| Metrics | each service's `/metrics`, scraped by Prometheus every 5 s | Grafana → Shop overview |
| Traces | OTLP → OTel Collector → Tempo | Grafana → Explore → Tempo |
| Logs | OTLP → OTel Collector → Loki, with `trace_id` on every line | Grafana → Explore → Loki |

Key metrics: `http_requests_total`, `http_request_duration_seconds`,
`http_client_requests_total`, `db_pool_in_use`, `db_pool_size`, `db_pool_waiting`,
`db_pool_timeouts_total`, `cache_requests_total`, `service_info`, `process_resident_memory_bytes`.

In Loki, expand any log line and click **View trace** to open its trace in Tempo.

## Faults

```bash
make faults                                  # list them
make fault FAULT=connection_leak DURATION=180
make faults-status                           # ground truth + recovery status
make revert ID=flt_...                       # revert early
```

| Fault | Target | What happens |
| --- | --- | --- |
| `slow_dependency` | provider-mock | Provider answers ~4 s slower; payments and checkout slow down |
| `service_outage` | inventory | Inventory returns 503; checkouts fail |
| `connection_leak` | payments | Deploys v1.9.0, which leaks a DB connection per charge; pool exhausts |
| `cache_stampede` | cart | Catalog cache flushed every second; misses flood inventory |
| `bad_config` | payments | Deploys v1.8.2 with pool size 50 → 2; charges queue and time out |

Each run writes a row to `fault_injections` in the `control` database: fault type, target,
start and end times, the expected root cause, details (such as the deploy and config diff),
and whether the system recovered after the revert. The fault auto-reverts after its
duration, then the injector polls Prometheus until checkout errors are under 2% and
checkout p99 is under 1.5 s.

`fault_injections` is ground truth for evaluation. Never expose it to the agents.

## Deploy registry

Every deploy, including the ones faults make and their rollbacks, is recorded in the
`deployments` table with version, previous version, git SHA, config, config diff, who
deployed it and why.

```bash
./sandbox/deploy.sh payments v1.9.1 '{"pool_size": 50, "leak_connections": false}' "Fix leak"
make deployments
```

A deploy here changes a running service's version and config in place (payments rebuilds
its connection pool), which is how the faults simulate bad releases.
