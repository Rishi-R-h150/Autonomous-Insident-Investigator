"""Generate the Grafana dashboards for the shop sandbox.

Run ``uv run python infrastructure/grafana/build_dashboards.py`` after editing.
The JSON files it writes are what Grafana provisions.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path(__file__).parent / "dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}

CHECKOUT_ERRORS = (
    '(sum(rate(http_requests_total{service="gateway",route="/checkout",status=~"5.."}[1m]))'
    ' or vector(0)) / sum(rate(http_requests_total{service="gateway",route="/checkout"}[1m]))'
)


def p99(selector: str, by: str = "") -> str:
    group = f"le{', ' + by if by else ''}"
    return (
        f"histogram_quantile(0.99, sum by ({group}) "
        f"(rate(http_request_duration_seconds_bucket{{{selector}}}[1m])))"
    )


class Layout:
    def __init__(self) -> None:
        self.panels: list[dict[str, Any]] = []
        self.y = 0
        self.next_id = 1

    def row(self, title: str) -> None:
        self.panels.append(
            {
                "id": self._id(),
                "type": "row",
                "title": title,
                "collapsed": False,
                "gridPos": {"h": 1, "w": 24, "x": 0, "y": self.y},
                "panels": [],
            }
        )
        self.y += 1

    def add(self, panels: list[dict[str, Any]], height: int) -> None:
        width = 24 // len(panels)
        for i, panel in enumerate(panels):
            panel["id"] = self._id()
            panel["gridPos"] = {"h": height, "w": width, "x": i * width, "y": self.y}
            self.panels.append(panel)
        self.y += height

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id - 1


def target(expr: str, legend: str = "", ref: str = "A") -> dict[str, Any]:
    return {"datasource": PROM, "expr": expr, "legendFormat": legend, "refId": ref}


def timeseries(
    title: str,
    targets: list[dict[str, Any]],
    unit: str = "short",
    description: str = "",
    thresholds: list[tuple[float, str]] | None = None,
) -> dict[str, Any]:
    steps = [{"color": "green", "value": None}] + [
        {"color": color, "value": value} for value, color in (thresholds or [])
    ]
    return {
        "type": "timeseries",
        "title": title,
        "description": description,
        "datasource": PROM,
        "targets": targets,
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "custom": {
                    "lineWidth": 2,
                    "fillOpacity": 10,
                    "showPoints": "never",
                    "thresholdsStyle": {"mode": "dashed" if thresholds else "off"},
                },
                "thresholds": {"mode": "absolute", "steps": steps},
            },
            "overrides": [],
        },
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom"},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


def stat(title: str, expr: str, unit: str, thresholds: list[tuple[float, str]]) -> dict[str, Any]:
    steps = [{"color": "green", "value": None}] + [
        {"color": color, "value": value} for value, color in thresholds
    ]
    return {
        "type": "stat",
        "title": title,
        "datasource": PROM,
        "targets": [target(expr)],
        "fieldConfig": {
            "defaults": {"unit": unit, "thresholds": {"mode": "absolute", "steps": steps}},
            "overrides": [],
        },
        "options": {
            "colorMode": "background",
            "graphMode": "area",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        },
    }


def logs(title: str, expr: str) -> dict[str, Any]:
    return {
        "type": "logs",
        "title": title,
        "description": "Expand a line and use the TraceID link to open its trace in Tempo.",
        "datasource": LOKI,
        "targets": [{"datasource": LOKI, "expr": expr, "refId": "A"}],
        "options": {
            "showTime": True,
            "wrapLogMessage": True,
            "sortOrder": "Descending",
            "enableLogDetails": True,
            "prettifyLogMessage": False,
        },
    }


def versions_table() -> dict[str, Any]:
    return {
        "type": "table",
        "title": "Running versions",
        "datasource": PROM,
        "targets": [
            {
                **target("max by (service, version) (service_info)"),
                "format": "table",
                "instant": True,
            }
        ],
        "transformations": [
            {
                "id": "organize",
                "options": {"excludeByName": {"Time": True, "Value": True}},
            }
        ],
    }


def dashboard(uid: str, title: str, layout: Layout, templating: list[Any]) -> dict[str, Any]:
    return {
        "uid": uid,
        "title": title,
        "tags": ["shop", "sandbox"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        "refresh": "10s",
        "time": {"from": "now-30m", "to": "now"},
        "templating": {"list": templating},
        "annotations": {"list": []},
        "panels": layout.panels,
    }


def overview() -> dict[str, Any]:
    lay = Layout()
    lay.row("Checkout health")
    lay.add(
        [
            stat(
                "Checkout error rate",
                CHECKOUT_ERRORS,
                "percentunit",
                [(0.02, "orange"), (0.05, "red")],
            ),
            stat(
                "Checkout p99",
                p99('service="gateway",route="/checkout"'),
                "s",
                [(1, "orange"), (2, "red")],
            ),
            stat(
                "Payments p99",
                p99('service="payments",route="/charge"'),
                "s",
                [(1, "orange"), (2, "red")],
            ),
            stat(
                "Checkout throughput",
                'sum(rate(http_requests_total{service="gateway",route="/checkout"}[1m]))',
                "reqps",
                [],
            ),
        ],
        height=5,
    )
    lay.add(
        [
            timeseries(
                "Checkout error rate",
                [target(CHECKOUT_ERRORS, "checkout 5xx ratio")],
                "percentunit",
                thresholds=[(0.05, "red")],
            ),
            timeseries(
                "p99 latency: checkout vs payments vs provider",
                [
                    target(p99('service="gateway",route="/checkout"'), "gateway /checkout", "A"),
                    target(p99('service="payments",route="/charge"'), "payments /charge", "B"),
                    target(
                        p99('service="provider-mock",route="/v1/charges"'), "provider-mock", "C"
                    ),
                ],
                "s",
                thresholds=[(2, "red")],
            ),
        ],
        height=8,
    )
    lay.row("Dependencies")
    lay.add(
        [
            timeseries(
                "DB pool in use vs size",
                [
                    target("db_pool_in_use", "{{service}} in use", "A"),
                    target("db_pool_size", "{{service}} size", "B"),
                ],
            ),
            timeseries(
                "DB pool waiters and acquisition timeouts",
                [
                    target("db_pool_waiting", "{{service}} waiting", "A"),
                    target(
                        "sum by (service) (rate(db_pool_timeouts_total[1m]))",
                        "{{service}} timeouts/s",
                        "B",
                    ),
                ],
            ),
            timeseries(
                "Cart catalog cache hit ratio",
                [
                    target(
                        'sum(rate(cache_requests_total{result="hit"}[1m])) / sum(rate(cache_requests_total[1m]))',
                        "hit ratio",
                    )
                ],
                "percentunit",
            ),
        ],
        height=8,
    )
    lay.row("All services")
    lay.add(
        [
            timeseries(
                "Requests per second",
                [target("sum by (service) (rate(http_requests_total[1m]))", "{{service}}")],
                "reqps",
            ),
            timeseries(
                "5xx ratio by service",
                [
                    target(
                        'sum by (service) (rate(http_requests_total{status=~"5.."}[1m])) '
                        "/ sum by (service) (rate(http_requests_total[1m]))",
                        "{{service}}",
                    )
                ],
                "percentunit",
            ),
            timeseries("p99 latency by service", [target(p99("", "service"), "{{service}}")], "s"),
        ],
        height=8,
    )
    lay.add(
        [
            timeseries(
                "Resident memory",
                [target('process_resident_memory_bytes{job="shop"}', "{{service}}")],
                "bytes",
            ),
            versions_table(),
        ],
        height=8,
    )
    lay.row("Error logs")
    lay.add(
        [logs("Error logs (all services)", '{service_namespace="shop"} | severity_text="ERROR"')],
        height=10,
    )
    return dashboard("shop-overview", "Shop overview", lay, [])


def service_detail() -> dict[str, Any]:
    lay = Layout()
    sel = 'service="$service"'
    lay.add(
        [
            timeseries(
                "Requests per second by route and status",
                [
                    target(
                        f"sum by (route, status) (rate(http_requests_total{{{sel}}}[1m]))",
                        "{{route}} {{status}}",
                    )
                ],
                "reqps",
            ),
            timeseries(
                "5xx ratio by route",
                [
                    target(
                        f'sum by (route) (rate(http_requests_total{{{sel},status=~"5.."}}[1m])) '
                        f"/ sum by (route) (rate(http_requests_total{{{sel}}}[1m]))",
                        "{{route}}",
                    )
                ],
                "percentunit",
            ),
        ],
        height=8,
    )
    lay.add(
        [
            timeseries(
                "Latency by route (p50 / p99)",
                [
                    target(
                        "histogram_quantile(0.5, sum by (le, route) "
                        f"(rate(http_request_duration_seconds_bucket{{{sel}}}[1m])))",
                        "p50 {{route}}",
                        "A",
                    ),
                    target(p99(sel, "route"), "p99 {{route}}", "B"),
                ],
                "s",
            ),
            timeseries(
                "Outbound calls by target and status",
                [
                    target(
                        f"sum by (target, status) (rate(http_client_requests_total{{{sel}}}[1m]))",
                        "{{target}} {{status}}",
                    )
                ],
                "reqps",
            ),
        ],
        height=8,
    )
    lay.add(
        [
            timeseries(
                "DB pool (if any)",
                [
                    target(f"db_pool_in_use{{{sel}}}", "in use", "A"),
                    target(f"db_pool_size{{{sel}}}", "size", "B"),
                    target(f"db_pool_waiting{{{sel}}}", "waiting", "C"),
                ],
            ),
            timeseries(
                "Resident memory",
                [target(f'process_resident_memory_bytes{{job="shop",{sel}}}', "{{service}}")],
                "bytes",
            ),
        ],
        height=8,
    )
    lay.add([logs("Logs", '{service_name="$service"}')], height=12)
    templating = [
        {
            "name": "service",
            "label": "Service",
            "type": "custom",
            "query": "gateway,auth,cart,orders,inventory,payments,provider-mock",
            "current": {"text": "payments", "value": "payments"},
            "options": [],
        }
    ]
    return dashboard("shop-service", "Shop service detail", lay, templating)


def main() -> None:
    OUT.mkdir(exist_ok=True)
    for board in (overview(), service_detail()):
        path = OUT / f"{board['uid']}.json"
        path.write_text(json.dumps(board, indent=2) + "\n")
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
