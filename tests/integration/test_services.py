"""Checks against real Postgres and Redis.

Locally these skip when `make up` hasn't been run. In CI, AII_REQUIRE_SERVICES=1
turns a missing service into a failure instead of a skip.
"""

import os

import pytest

from aii_api.health import CheckResult, check_postgres, check_redis
from aii_core.config import Settings

pytestmark = pytest.mark.integration


def _require(result: CheckResult) -> None:
    if result.ok:
        return
    message = f"{result.name} unreachable ({result.detail}); run `make up`"
    if os.environ.get("AII_REQUIRE_SERVICES") == "1":
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture
def live_settings() -> Settings:
    return Settings()


async def test_postgres_answers(live_settings: Settings) -> None:
    _require(await check_postgres(live_settings.database_url))


async def test_redis_answers(live_settings: Settings) -> None:
    _require(await check_redis(live_settings.redis_url))
