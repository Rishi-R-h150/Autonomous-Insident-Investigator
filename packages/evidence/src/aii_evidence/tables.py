"""SQLAlchemy table definitions. Alembic migrations in infrastructure/migrations create them."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

metadata = sa.MetaData()

JsonType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

evidence = sa.Table(
    "evidence",
    metadata,
    sa.Column("evidence_id", sa.String(40), primary_key=True),
    sa.Column("investigation_id", sa.String(40), nullable=False, index=True),
    sa.Column("source", sa.String(32), nullable=False),
    sa.Column("tool", sa.String(64), nullable=False),
    sa.Column("args", JsonType, nullable=False),
    sa.Column("query", sa.Text(), nullable=False),
    sa.Column("time_from", sa.DateTime(timezone=True), nullable=False),
    sa.Column("time_to", sa.DateTime(timezone=True), nullable=False),
    sa.Column("summary", sa.Text(), nullable=False),
    sa.Column("blob_uri", sa.Text(), nullable=False),
    sa.Column("sha256", sa.String(64), nullable=False),
    sa.Column("size_bytes", sa.BigInteger(), nullable=False),
    sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    ),
)
