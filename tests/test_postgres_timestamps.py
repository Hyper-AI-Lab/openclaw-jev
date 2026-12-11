"""Naive UTC timestamps on Postgres (specs/WP-26.md WP26-12, D-14). RMP's DateTime columns are timestamp without time
zone and hold naive UTC values: written through asyncpg, such a value reads back unchanged in a database that runs in
Berlin time like production, and an aware value is refused by the driver. WP-03 adds its naive-UTC helper's round trip
here."""
from datetime import datetime, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.db import migrate
from app.db.models import Event

pytest_plugins = ["tests.postgres_fixture"]


@pytest.fixture
async def sessions(pg_database, tmp_path):
    """Sessions through asyncpg on ``pg_database``, which the wrapper built to head as it builds a new install's."""
    lines = []
    assert migrate.run(pg_database.url, command="upgrade", allow_empty=True, backup_root=tmp_path,
                       log=lines.append) == 0, "\n".join(lines)
    engine = create_async_engine(pg_database.async_url)
    yield sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def test_a_naive_utc_value_round_trips_through_asyncpg_in_berlin_time(sessions):
    occurred_at = datetime.now(timezone.utc).replace(tzinfo=None)
    async with sessions() as db:
        db.add(Event(id="e1", event_type="test.naive_utc", occurred_at=occurred_at))
        await db.commit()
    async with sessions() as db:
        assert (await db.get(Event, "e1")).occurred_at == occurred_at
        # Stored as the UTC wall time itself, not shifted to the session's Berlin time.
        stored = await db.execute(text("SELECT to_char(occurred_at, 'YYYY-MM-DD\"T\"HH24:MI:SS.US') FROM events"))
        assert stored.scalar_one() == occurred_at.isoformat(timespec="microseconds")


async def test_an_aware_value_is_refused_by_the_driver(sessions):
    async with sessions() as db:
        db.add(Event(id="e1", event_type="test.aware", occurred_at=datetime.now(timezone.utc)))
        with pytest.raises(DBAPIError, match="offset-naive and offset-aware"):
            await db.commit()


async def test_the_database_runs_in_berlin_time_like_production(sessions):
    async with sessions() as db:
        assert (await db.execute(text("SHOW TimeZone"))).scalar_one() == "Europe/Berlin"
