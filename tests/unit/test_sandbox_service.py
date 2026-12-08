"""Shared service toolkit: fault switches, RED metrics and the deploy hook."""

import time

import pytest
from fastapi.testclient import TestClient

from aii_sandbox.faults import DeployState
from aii_sandbox.service import create_service


def build(name: str, on_deploy=None) -> TestClient:  # type: ignore[no-untyped-def]
    app, _ = create_service(name, default_config={"pool_size": 50}, on_deploy=on_deploy)

    @app.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    return TestClient(app)


def test_healthy_request_is_counted_by_route_template() -> None:
    with build("svc-ok") as client:
        assert client.get("/items/7").json() == {"item_id": 7}
        metrics = client.get("/metrics").text
    assert (
        'http_requests_total{method="GET",route="/items/{item_id}",service="svc-ok",status="200"} 1.0'
        in metrics
    )
    assert 'service_info{service="svc-ok",version="v1.8.1"} 1.0' in metrics


def test_outage_returns_503_and_keeps_the_route_label() -> None:
    with build("svc-outage") as client:
        assert client.put("/admin/faults", json={"outage": True}).json()["active"] is True
        assert client.get("/items/1").status_code == 503
        assert client.get("/healthz").status_code == 200  # health stays exempt
        metrics = client.get("/metrics").text
        client.delete("/admin/faults")
        assert client.get("/items/1").status_code == 200
    assert 'route="/items/{item_id}",service="svc-outage",status="503"' in metrics


def test_latency_and_error_rate_faults() -> None:
    with build("svc-slow") as client:
        client.put("/admin/faults", json={"latency_ms": 60})
        started = time.perf_counter()
        client.get("/items/1")
        assert time.perf_counter() - started >= 0.06

        client.put("/admin/faults", json={"error_rate": 1.0})
        assert client.get("/items/1").status_code == 500


def test_deploy_updates_version_and_calls_the_hook() -> None:
    seen: list[DeployState] = []

    async def hook(state: DeployState) -> None:
        if state.config.get("pool_size") == 0:
            raise ValueError("pool_size must be positive")
        seen.append(state)

    with build("svc-deploy", on_deploy=hook) as client:
        res = client.post("/admin/deploy", json={"version": "v1.9.0", "config": {"pool_size": 5}})
        assert res.status_code == 200
        assert client.get("/healthz").json()["version"] == "v1.9.0"
        bad = client.post("/admin/deploy", json={"version": "v2", "config": {"pool_size": 0}})
        assert bad.status_code == 422
        assert client.get("/admin/deploy").json()["version"] == "v1.9.0"
        metrics = client.get("/metrics").text
    assert seen[0].config == {"pool_size": 5}
    assert 'service_info{service="svc-deploy",version="v1.9.0"} 1.0' in metrics
    assert 'service_info{service="svc-deploy",version="v1.8.1"}' not in metrics


@pytest.mark.parametrize("body", [{"error_rate": 2}, {"latency_ms": -1}])
def test_invalid_fault_settings_are_rejected(body: dict[str, float]) -> None:
    with build("svc-validate") as client:
        assert client.put("/admin/faults", json=body).status_code == 422
