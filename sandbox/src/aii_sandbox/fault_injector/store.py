"""Tables for the deploy registry and fault ground truth (the ``control`` database).

Agents may later read ``deployments`` (through MCP), but ``fault_injections`` is
ground truth for evaluation only and must never be exposed to them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Deployment(Base):
    __tablename__ = "deployments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    service: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[str] = mapped_column(String(64))
    previous_version: Mapped[str | None] = mapped_column(String(64))
    git_sha: Mapped[str | None] = mapped_column(String(64))
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    config_diff: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    deployed_by: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)
    deployed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "service": self.service,
            "version": self.version,
            "previous_version": self.previous_version,
            "git_sha": self.git_sha,
            "config": self.config,
            "config_diff": self.config_diff,
            "deployed_by": self.deployed_by,
            "reason": self.reason,
            "deployed_at": self.deployed_at.isoformat(),
        }


class FaultInjection(Base):
    __tablename__ = "fault_injections"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    fault_type: Mapped[str] = mapped_column(String(64), index=True)
    target_service: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), index=True)
    expected_root_cause: Mapped[str] = mapped_column(Text)
    duration_s: Mapped[int] = mapped_column(Integer)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovery_status: Mapped[str] = mapped_column(String(16), default="pending")
    recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "fault_type": self.fault_type,
            "target_service": self.target_service,
            "status": self.status,
            "expected_root_cause": self.expected_root_cause,
            "duration_s": self.duration_s,
            "details": self.details,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "recovery_status": self.recovery_status,
            "recovered_at": self.recovered_at.isoformat() if self.recovered_at else None,
            "error": self.error,
        }


def make_engine(url: str) -> AsyncEngine:
    return create_async_engine(url, pool_pre_ping=True)


async def create_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
