from fastapi.testclient import TestClient

from aii_api.health import CheckResult
from aii_api.main import create_app


async def _ok_pg() -> CheckResult:
    return CheckResult("postgres", ok=True)


async def _ok_redis() -> CheckResult:
    return CheckResult("redis", ok=True)


async def _down_redis() -> CheckResult:
    return CheckResult("redis", ok=False, detail="ConnectionError")


def test_healthz_is_always_ok() -> None:
    with TestClient(create_app(checks=[_down_redis])) as client:
        assert client.get("/healthz").json() == {"status": "ok"}


def test_readyz_ok_when_all_dependencies_answer() -> None:
    with TestClient(create_app(checks=[_ok_pg, _ok_redis])) as client:
        res = client.get("/readyz")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "checks": {"postgres": "ok", "redis": "ok"}}


def test_readyz_503_when_a_dependency_is_down() -> None:
    with TestClient(create_app(checks=[_ok_pg, _down_redis])) as client:
        res = client.get("/readyz")
    assert res.status_code == 503
    assert res.json()["checks"]["redis"] == "ConnectionError"


def test_alertmanager_webhook_accepts_alerts() -> None:
    payload = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "CheckoutHighErrorRate", "service": "checkout"},
                "startsAt": "2026-11-28T10:30:00Z",
                "fingerprint": "abc",
            }
        ],
    }
    with TestClient(create_app(checks=[_ok_pg])) as client:
        res = client.post("/api/v1/alerts/prometheus", json=payload)
    assert res.status_code == 202
    assert res.json() == {"received": 1}
