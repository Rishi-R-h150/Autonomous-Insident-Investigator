"""A Postgres connection pool with pool metrics, swappable at "deploy" time."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import QueuePool

from aii_sandbox.metrics import (
    DB_POOL_ACQUIRE,
    DB_POOL_IN_USE,
    DB_POOL_SIZE,
    DB_POOL_TIMEOUTS,
    DB_POOL_WAITING,
)
from aii_sandbox.telemetry import telemetry_enabled

log = logging.getLogger(__name__)


class PoolExhaustedError(Exception):
    """No connection became free within the pool timeout."""


class PooledDatabase:
    def __init__(
        self, service: str, dsn: str, *, pool_size: int, pool_timeout_s: float = 2.0
    ) -> None:
        self.service = service
        self.dsn = dsn
        self.pool_timeout_s = pool_timeout_s
        self._waiting = 0
        self._leaked: list[AsyncConnection] = []
        self.engine = self._create_engine(pool_size)
        self.pool_size = pool_size
        DB_POOL_SIZE.labels(service).set_function(lambda: self.pool_size)
        DB_POOL_IN_USE.labels(service).set_function(self._in_use)
        DB_POOL_WAITING.labels(service).set_function(lambda: self._waiting)

    def _create_engine(self, pool_size: int) -> AsyncEngine:
        engine = create_async_engine(
            self.dsn,
            pool_size=pool_size,
            max_overflow=0,
            pool_timeout=self.pool_timeout_s,
            pool_pre_ping=True,
        )
        if telemetry_enabled():
            SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)
        return engine

    def _in_use(self) -> int:
        pool = self.engine.pool
        return pool.checkedout() if isinstance(pool, QueuePool) else 0

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncConnection]:
        """Acquire a pooled connection, recording wait time and timeouts."""
        self._waiting += 1
        started = time.perf_counter()
        try:
            conn = await self.engine.connect()
        except PoolTimeoutError as exc:
            DB_POOL_TIMEOUTS.labels(self.service).inc()
            raise PoolExhaustedError(
                f"pool size {self.pool_size}, timeout {self.pool_timeout_s}s"
            ) from exc
        finally:
            self._waiting -= 1
            DB_POOL_ACQUIRE.labels(self.service).observe(time.perf_counter() - started)
        try:
            yield conn
        finally:
            await conn.close()

    async def leak_connection(self) -> None:
        """Check out a connection and never return it (the connection-leak bug)."""
        self._waiting += 1
        started = time.perf_counter()
        try:
            conn = await self.engine.connect()
        except PoolTimeoutError as exc:
            DB_POOL_TIMEOUTS.labels(self.service).inc()
            raise PoolExhaustedError(
                f"pool size {self.pool_size}, timeout {self.pool_timeout_s}s"
            ) from exc
        finally:
            self._waiting -= 1
            DB_POOL_ACQUIRE.labels(self.service).observe(time.perf_counter() - started)
        self._leaked.append(conn)

    async def reconfigure(self, pool_size: int) -> None:
        """Swap in a fresh engine, as a new deploy would, and drop leaked connections."""
        old, leaked = self.engine, self._leaked
        self.engine = self._create_engine(pool_size)
        self.pool_size = pool_size
        self._leaked = []
        await asyncio.gather(*(c.close() for c in leaked), return_exceptions=True)
        await old.dispose()
        log.info("database pool reconfigured: pool_size=%d", pool_size)

    async def wait_until_ready(self, attempts: int = 30) -> None:
        for attempt in range(1, attempts + 1):
            try:
                async with self.connection() as conn:
                    await conn.exec_driver_sql("SELECT 1")
                return
            except Exception as exc:
                if attempt == attempts:
                    raise
                log.warning("database not ready (attempt %d): %s", attempt, type(exc).__name__)
                await asyncio.sleep(1)

    async def dispose(self) -> None:
        await asyncio.gather(*(c.close() for c in self._leaked), return_exceptions=True)
        await self.engine.dispose()
