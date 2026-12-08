"""Deploy registry: applies a version + config to a service and records it."""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aii_sandbox.fault_injector.store import Deployment

SERVICES = ("gateway", "auth", "cart", "orders", "inventory", "payments", "provider-mock")


class ServiceDirectory:
    """Talks to the services' ``/admin`` endpoints."""

    def __init__(self, urls: dict[str, str], client: httpx.AsyncClient | None = None) -> None:
        self.urls = urls
        self.client = client or httpx.AsyncClient(timeout=10.0)

    def url(self, service: str) -> str:
        try:
            return self.urls[service]
        except KeyError as exc:
            raise ValueError(f"unknown service: {service}") from exc

    async def admin(
        self, service: str, method: str, path: str, json: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = await self.client.request(method, f"{self.url(service)}/admin{path}", json=json)
        response.raise_for_status()
        return response.json()

    async def aclose(self) -> None:
        await self.client.aclose()


def config_diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Keys whose value changed, with ``from`` and ``to`` values."""
    return {
        key: {"from": old.get(key), "to": new.get(key)}
        for key in sorted(set(old) | set(new))
        if old.get(key) != new.get(key)
    }


class DeployRegistry:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        services: ServiceDirectory,
        *,
        default_git_sha: str | None = None,
    ) -> None:
        self.sessions = sessions
        self.services = services
        self.default_git_sha = default_git_sha

    async def latest(self, service: str) -> Deployment | None:
        async with self.sessions() as session:
            return await session.scalar(
                select(Deployment)
                .where(Deployment.service == service)
                .order_by(Deployment.id.desc())
                .limit(1)
            )

    async def history(self, service: str | None = None, limit: int = 50) -> list[Deployment]:
        query = select(Deployment).order_by(Deployment.id.desc()).limit(limit)
        if service is not None:
            query = query.where(Deployment.service == service)
        async with self.sessions() as session:
            return list((await session.scalars(query)).all())

    async def deploy(
        self,
        service: str,
        version: str,
        config: dict[str, Any] | None = None,
        *,
        git_sha: str | None = None,
        deployed_by: str = "manual",
        reason: str | None = None,
    ) -> Deployment:
        """Apply the deploy to the running service, then record it."""
        self.services.url(service)  # validate the name before doing anything
        previous = await self.latest(service)
        old_config = previous.config if previous else {}
        new_config = dict(config) if config is not None else dict(old_config)
        await self.services.admin(
            service, "POST", "/deploy", json={"version": version, "config": new_config}
        )
        row = Deployment(
            service=service,
            version=version,
            previous_version=previous.version if previous else None,
            git_sha=git_sha or self.default_git_sha,
            config=new_config,
            config_diff=config_diff(old_config, new_config),
            deployed_by=deployed_by,
            reason=reason,
        )
        async with self.sessions() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
        return row

    async def seed_baseline(self, baselines: dict[str, tuple[str, dict[str, Any]]]) -> int:
        """Record the starting version of each service that has no history yet."""
        created = 0
        async with self.sessions() as session:
            for service, (version, config) in baselines.items():
                exists = await session.scalar(
                    select(Deployment.id).where(Deployment.service == service).limit(1)
                )
                if exists is None:
                    session.add(
                        Deployment(
                            service=service,
                            version=version,
                            git_sha=self.default_git_sha,
                            config=config,
                            config_diff={},
                            deployed_by="bootstrap",
                            reason="initial deployment",
                        )
                    )
                    created += 1
            await session.commit()
        return created
