"""EvidenceStore: every tool result is saved here before the model sees any of it.

A save writes the full result as canonical JSON to blob storage, then a row to the
``evidence`` table. The row is written last, so a row never points to a missing blob.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aii_core.config import Settings
from aii_core.ids import IdPrefix, new_id
from aii_evidence.blobs import BlobStore, S3BlobStore
from aii_evidence.tables import evidence as evidence_table
from aii_schemas import Evidence, EvidenceSource

REQUIRED_KEYS = ("tool", "source", "query", "time_range", "summary", "data")


class EvidenceError(Exception):
    pass


class EvidenceNotFoundError(EvidenceError):
    pass


class EvidenceIntegrityError(EvidenceError):
    """The stored blob no longer matches the hash recorded when it was saved."""


def canonical_bytes(envelope: Mapping[str, Any]) -> bytes:
    """Serialize deterministically, so the same result always hashes the same."""
    return json.dumps(
        envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _parse_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        return _aware(value)
    return _aware(datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def async_database_url(url: str) -> str:
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url.removeprefix("postgresql://")
    return url


class EvidenceStore:
    def __init__(self, engine: AsyncEngine, blobs: BlobStore) -> None:
        self.engine = engine
        self.blobs = blobs

    @classmethod
    def from_settings(cls, settings: Settings) -> EvidenceStore:
        engine = create_async_engine(async_database_url(settings.database_url), pool_size=5)
        blobs = S3BlobStore(
            endpoint=settings.s3_endpoint,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key.get_secret_value(),
            bucket=settings.evidence_bucket,
            region=settings.s3_region,
        )
        return cls(engine, blobs)

    async def prepare(self) -> None:
        """Make sure the blob bucket exists. Call once at startup."""
        ensure = getattr(self.blobs, "ensure_bucket", None)
        if ensure is not None:
            await ensure()

    async def save(
        self,
        investigation_id: str,
        envelope: Mapping[str, Any],
        *,
        args: Mapping[str, Any] | None = None,
    ) -> Evidence:
        missing = [key for key in REQUIRED_KEYS if key not in envelope]
        if missing:
            raise EvidenceError(f"tool result is missing {missing}")
        evidence_id = new_id(IdPrefix.EVIDENCE)
        data = canonical_bytes(envelope)
        blob_uri = await self.blobs.put(f"{investigation_id}/{evidence_id}.json", data)
        time_range = envelope["time_range"]
        record = Evidence(
            evidence_id=evidence_id,
            investigation_id=investigation_id,
            source=EvidenceSource(envelope["source"]),
            tool=str(envelope["tool"]),
            args=dict(args or {}),
            query=str(envelope["query"]),
            time_from=_parse_time(time_range["start"]),
            time_to=_parse_time(time_range["end"]),
            summary=str(envelope["summary"]),
            blob_uri=blob_uri,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            truncated=bool(envelope.get("truncated", False)),
            created_at=datetime.now(UTC),
        )
        async with self.engine.begin() as conn:
            await conn.execute(evidence_table.insert().values(**record.model_dump()))
        return record

    async def get(self, evidence_id: str) -> tuple[Evidence, dict[str, Any]]:
        """Return the record and the full stored result, after re-checking its hash."""
        record = await self.get_record(evidence_id)
        data = await self.blobs.get(record.blob_uri)
        if hashlib.sha256(data).hexdigest() != record.sha256:
            raise EvidenceIntegrityError(f"{evidence_id}: blob does not match its hash")
        return record, json.loads(data)

    async def get_record(self, evidence_id: str) -> Evidence:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    sa.select(evidence_table).where(evidence_table.c.evidence_id == evidence_id)
                )
            ).first()
        if row is None:
            raise EvidenceNotFoundError(evidence_id)
        return _to_record(dict(row._mapping))

    async def existing(self, evidence_ids: Iterable[str]) -> set[str]:
        """Which of these IDs have a row in the store."""
        ids = list(set(evidence_ids))
        if not ids:
            return set()
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                sa.select(evidence_table.c.evidence_id).where(evidence_table.c.evidence_id.in_(ids))
            )
            return {row[0] for row in rows}

    async def list_for_investigation(self, investigation_id: str) -> list[Evidence]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                sa.select(evidence_table)
                .where(evidence_table.c.investigation_id == investigation_id)
                .order_by(evidence_table.c.created_at)
            )
            return [_to_record(dict(row._mapping)) for row in rows]

    async def close(self) -> None:
        await self.engine.dispose()


def _to_record(row: Mapping[str, Any]) -> Evidence:
    values = dict(row)
    for key in ("time_from", "time_to", "created_at"):
        values[key] = _aware(values[key])
    return Evidence.model_validate(values)
