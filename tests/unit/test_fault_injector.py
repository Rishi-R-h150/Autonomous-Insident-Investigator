"""Deploy registry, fault runner and the injector API, against SQLite and fake services."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aii_sandbox.fault_injector.app import create_app
from aii_sandbox.fault_injector.catalog import FAULTS, PAYMENTS_BASELINE, FaultContext
from aii_sandbox.fault_injector.registry import (
    SERVICES,
    DeployRegistry,
    ServiceDirectory,
    config_diff,
)
from aii_sandbox.fault_injector.runner import (
    FaultConflictError,
    FaultError,
    FaultRunner,
    UnknownFaultError,
)
from aii_sandbox.fault_injector.store import create_schema, make_engine

URLS = {s: f"http://{s}:8000" for s in SERVICES}


class FakeServices:
    """Records admin calls and answers like the real services."""

    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.fail_on = fail_on

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        call = (request.method, f"{request.url.host}{request.url.path}", body)
        self.calls.append(call)
        if self.fail_on and self.fail_on in call[1]:
            return httpx.Response(500, json={"detail": "boom"})
        return httpx.Response(200, json=body or {"deleted": 3})

    def directory(self) -> ServiceDirectory:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return ServiceDirectory(URLS, client)


async def wait_for_recovery_status(runner: FaultRunner, fault_id: str) -> str:
    status = "pending"
    for _ in range(100):
        status = (await runner.get(fault_id)).recovery_status
        if status not in ("pending", "checking"):
            return status
        await asyncio.sleep(0.01)
    return status


@pytest.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'control.db'}")
    await create_schema(engine)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def make_runner(
    sessions: async_sessionmaker[AsyncSession], fake: FakeServices, **kwargs: Any
) -> FaultRunner:
    directory = fake.directory()
    registry = DeployRegistry(sessions, directory, default_git_sha="abc1234")
    ctx = FaultContext(directory, registry, stampede_interval_s=0.01)
    return FaultRunner(sessions, ctx, recovery_poll_s=0.01, **kwargs)


def test_config_diff_lists_only_changed_keys() -> None:
    assert config_diff({"pool_size": 50, "leak": False}, {"pool_size": 5, "leak": False}) == {
        "pool_size": {"from": 50, "to": 5}
    }
    assert config_diff({}, {"a": 1}) == {"a": {"from": None, "to": 1}}
    assert config_diff({"a": 1}, {"a": 1}) == {}


async def test_registry_records_deploys_with_diff_and_previous_version(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeServices()
    registry = DeployRegistry(sessions, fake.directory(), default_git_sha="abc1234")
    assert await registry.seed_baseline({"payments": ("v1.8.1", dict(PAYMENTS_BASELINE))}) == 1
    assert await registry.seed_baseline({"payments": ("v1.8.1", dict(PAYMENTS_BASELINE))}) == 0

    row = await registry.deploy("payments", "v1.8.2", {**PAYMENTS_BASELINE, "pool_size": 5})

    assert row.previous_version == "v1.8.1"
    assert row.config_diff == {"pool_size": {"from": 50, "to": 5}}
    assert row.git_sha == "abc1234"
    assert fake.calls[-1] == (
        "POST",
        "payments/admin/deploy",
        {"version": "v1.8.2", "config": {"pool_size": 5, "leak_connections": False}},
    )
    history = await registry.history("payments")
    assert [d.version for d in history] == ["v1.8.2", "v1.8.1"]
    with pytest.raises(ValueError, match="unknown service"):
        await registry.deploy("billing", "v1")


async def test_connection_leak_lifecycle_writes_ground_truth(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeServices()
    runner = make_runner(sessions, fake)
    await runner.ctx.registry.seed_baseline({"payments": ("v1.8.1", dict(PAYMENTS_BASELINE))})

    row = await runner.start("connection_leak", duration_s=600)
    assert row.status == "active"
    assert row.target_service == "payments"
    assert "leaks database connections" in row.expected_root_cause
    assert row.details["deployed_version"] == "v1.9.0"
    assert row.details["config_diff"] == {"leak_connections": {"from": False, "to": True}}

    with pytest.raises(FaultConflictError):
        await runner.start("slow_dependency", duration_s=60)

    reverted = await runner.revert(row.id)
    recovery = await wait_for_recovery_status(runner, row.id)
    final = await runner.get(row.id)

    assert reverted.status == "reverted"
    assert final.ended_at is not None
    assert recovery == "skipped"  # no Prometheus configured
    versions = [d.version for d in await runner.ctx.registry.history("payments")]
    assert versions == ["v1.8.1", "v1.9.0", "v1.8.1"]  # rollback is a real deploy
    await runner.shutdown()


async def test_auto_revert_after_duration_and_recovery_check(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeServices()

    async def healthy() -> bool:
        return True

    runner = make_runner(sessions, fake, health=healthy)
    row = await runner.start("slow_dependency", duration_s=0)
    for _ in range(50):
        await asyncio.sleep(0.01)
        if (await runner.get(row.id)).recovery_status == "recovered":
            break
    final = await runner.get(row.id)
    assert final.status == "reverted"
    assert final.recovery_status == "recovered"
    assert (
        "PUT",
        "provider-mock/admin/faults",
        {"latency_ms": 4000, "latency_jitter_ms": 500},
    ) in fake.calls
    assert ("DELETE", "provider-mock/admin/faults", None) in fake.calls
    await runner.shutdown()


async def test_cache_stampede_flushes_until_reverted(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeServices()
    runner = make_runner(sessions, fake)
    row = await runner.start("cache_stampede", duration_s=600)
    await asyncio.sleep(0.05)
    await runner.revert(row.id)
    flushes = sum(1 for c in fake.calls if c[1] == "cart/admin/cache/flush")
    await asyncio.sleep(0.05)
    assert flushes >= 2
    assert sum(1 for c in fake.calls if c[1] == "cart/admin/cache/flush") == flushes
    await runner.shutdown()


async def test_failed_apply_is_recorded(sessions: async_sessionmaker[AsyncSession]) -> None:
    runner = make_runner(sessions, FakeServices(fail_on="inventory"))
    with pytest.raises(FaultError):
        await runner.start("service_outage", duration_s=60)
    rows = await runner.list_recent()
    assert rows[0].status == "failed"
    assert rows[0].error
    assert await runner.active() is None
    with pytest.raises(UnknownFaultError):
        await runner.start("meteor_strike", duration_s=60)


async def test_orphaned_faults_are_reverted_on_restart(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeServices()
    first = make_runner(sessions, fake)
    row = await first.start("service_outage", duration_s=600)
    for task in list(first._tasks):  # simulate the process dying: timers never fire
        task.cancel()

    second = make_runner(sessions, fake)
    assert await second.revert_orphans() == 1
    assert (await second.get(row.id)).status == "reverted"
    await second.shutdown()


def test_every_fault_has_ground_truth() -> None:
    assert set(FAULTS) == {
        "slow_dependency",
        "service_outage",
        "connection_leak",
        "cache_stampede",
        "bad_config",
    }
    for spec in FAULTS.values():
        assert spec.target_service in SERVICES
        assert len(spec.expected_root_cause) > 40


def test_injector_api(tmp_path: Path) -> None:
    fake = FakeServices()
    app = create_app(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'api.db'}",
        services=fake.directory(),
        prometheus_url="",
    )
    with TestClient(app) as client:
        assert len(client.get("/faults/types").json()) == 5
        baseline = client.get("/deployments", params={"service": "payments"}).json()
        assert baseline[0]["version"] == "v1.8.1"
        assert baseline[0]["deployed_by"] == "bootstrap"

        started = client.post("/faults", json={"fault_type": "bad_config", "duration_s": 60})
        assert started.status_code == 201
        fault = started.json()
        assert fault["details"]["config_diff"] == {"pool_size": {"from": 50, "to": 2}}
        assert client.post("/faults", json={"fault_type": "bad_config"}).status_code == 409
        assert client.post("/faults", json={"fault_type": "nope"}).status_code == 404

        reverted = client.post(f"/faults/{fault['id']}/revert").json()
        assert reverted["status"] == "reverted"
        assert client.get("/faults/flt_missing").status_code == 404

        deployed = client.post(
            "/deployments",
            json={"service": "auth", "version": "v1.8.3", "config": {"x": 1}, "git_sha": "f00"},
        )
        assert deployed.status_code == 201
        assert deployed.json()["config_diff"] == {"x": {"from": None, "to": 1}}
        assert (
            client.post("/deployments", json={"service": "nope", "version": "v1"}).status_code
            == 404
        )
