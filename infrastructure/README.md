# Infrastructure

| Path | What it configures |
| --- | --- |
| `observability.compose.yml` | Collector, Prometheus, Alertmanager, Loki, Tempo and Grafana containers |
| `otel-collector/` | OTLP in; traces to Tempo, logs to Loki |
| `prometheus/` | Scrape config (each shop service's `/metrics`) and alert rules |
| `alertmanager/` | Routes every alert to the platform webhook `POST /api/v1/alerts/prometheus` |
| `loki/`, `tempo/` | Single-node storage; Tempo also writes service-graph metrics to Prometheus |
| `grafana/` | Provisioned datasources (with Loki → Tempo trace links) and dashboards |
| `shop-db/` | Creates the sandbox's `control` database for the deploy registry and ground truth |

Dashboards are generated: edit `grafana/build_dashboards.py`, then run `make dashboards`.

Alert rules (`prometheus/rules/shop-alerts.yml`): `CheckoutHighErrorRate`,
`CheckoutHighLatency`, `PaymentsHighLatency`, `ServiceHighErrorRate`,
`DatabasePoolSaturated`, `DatabasePoolTimeouts`, `ServiceDown`.

Database migrations (Alembic) for the platform arrive in Phase 3.
