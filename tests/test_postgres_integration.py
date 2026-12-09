"""test-gaps #9 on Postgres (specs/WP-26.md WP26-11): the paths that return [] or None on SQLite, run on a database
built to head, with each module's AsyncSessionLocal swapped to a session on it as tests/test_whole_path.py swaps it."""
from datetime import datetime, timezone

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.db import migrate
from app.db.models import DeepChunk, DeepDocument, DeepIngestJob, MemoryItem, Task, TaskRegistryEntry
from app.deep_memory import index, ingest
from app.memory import router
from app.task_registry import summary

pytest_plugins = ["tests.postgres_fixture"]


@pytest.fixture
async def engine(pg_database, tmp_path):
    """An asyncpg engine on ``pg_database``, which the wrapper built to head as it builds a new install's."""
    lines = []
    assert migrate.run(pg_database.url, command="upgrade", allow_empty=True, backup_root=tmp_path,
                       log=lines.append) == 0, "\n".join(lines)
    engine = create_async_engine(pg_database.async_url)
    yield engine
    await engine.dispose()


@pytest.fixture
def sessions(engine, monkeypatch):
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    for module in (router, index, summary, ingest):
        monkeypatch.setattr(module, "AsyncSessionLocal", maker)
    return maker


def _memory(scope_id, content, **fields):
    return MemoryItem(scope_type="process", scope_id=scope_id, memory_type="semantic", content=content, **fields)


async def test_memory_fts_search_finds_by_keyword(sessions, engine):
    # Many rows in the scope and one with the keyword, so the scope's indexes select nothing and the text index does.
    async with sessions() as db:
        db.add_all([_memory("p1", f"routine note {n} on the weekly report") for n in range(2000)])
        db.add_all([_memory("p1", "the gateway token rotates on Fridays", id="m-key"),
                    _memory("p2", "a gateway token in another scope"),
                    _memory("p1", "a retired gateway token", valid_to=datetime.now(timezone.utc).replace(tzinfo=None))])
        await db.commit()
    async with engine.connect() as conn:
        await conn.exec_driver_sql("ANALYZE memory_items")
        await conn.commit()
    sent = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "to_tsquery" in statement:
            sent.append((statement, tuple(parameters)))

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        hits = await router._fts_search("process", "p1", "gateway token", 5, None)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert [(hit["id"], hit["source"]) for hit in hits] == [("m-key", "postgres_fts")]
    [(statement, parameters)] = sent
    async with engine.connect() as conn:
        await conn.exec_driver_sql("SET enable_seqscan = off")
        plan = (await conn.exec_driver_sql("EXPLAIN " + statement, parameters)).scalars().all()
    assert "ix_memory_items_content_fts" in "\n".join(plan), "\n".join(plan)


async def test_deep_memory_fts_search_finds_a_chunk(sessions):
    async with sessions() as db:
        db.add(DeepDocument(id="d1", kind="tool_document", source_key="url:https://example.test/bread", title="Bread"))
        await db.flush()
        db.add_all([
            DeepChunk(id="c1", document_id="d1", ordinal=0, context_header="Baking notes",
                      text="The sourdough starter needs feeding every day."),
            DeepChunk(id="c2", document_id="d1", ordinal=1, text="Trains leave the station on the hour."),
            DeepChunk(id="c3", document_id="d1", ordinal=2, text="Old sourdough advice.",
                      valid_to=datetime.now(timezone.utc).replace(tzinfo=None)),
        ])
        await db.commit()
    hits = await index.fts_search("sourdough feeding", levels=("chunk",))
    assert [(hit.id, hit.payload["level"], hit.payload["document_id"]) for hit in hits] == [("c1", "chunk", "d1")]


async def test_upsert_registry_entry_twice_keeps_one_row(sessions):
    async with sessions() as db:
        db.add(Task(id="t1", goal="Book the dentist", status="completed"))
        await db.commit()
    first = await summary.upsert_registry_entry("t1")
    second = await summary.upsert_registry_entry("t1")
    async with sessions() as db:
        rows = (await db.execute(select(TaskRegistryEntry))).scalars().all()
    assert first == second and [(row.id, row.task_id, row.intent_snippet) for row in rows] == [
        (first, "t1", "Book the dentist")]


async def test_the_registry_unique_constraint_refuses_a_second_row(sessions):
    async with sessions() as db:
        db.add(Task(id="t1", goal="Book the dentist"))
        await db.flush()
        db.add(TaskRegistryEntry(task_id="t1"))
        await db.commit()
        db.add(TaskRegistryEntry(task_id="t1"))
        with pytest.raises(IntegrityError, match="task_registry_entries_task_id_key"):
            await db.commit()


async def test_a_pending_ingest_job_is_queued_once(sessions):
    await ingest.enqueue_task("t1")
    await ingest.enqueue_task("t1")
    async with sessions() as db:
        jobs = (await db.execute(select(DeepIngestJob))).scalars().all()
        assert [(job.kind, job.ref_id, job.done_at) for job in jobs] == [("task", "t1", None)]
        jobs[0].done_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await db.commit()
    # ux_dm_ingest_pending holds pending jobs only: once the job is done, the task can be queued again.
    await ingest.enqueue_task("t1")
    async with sessions() as db:
        jobs = (await db.execute(select(DeepIngestJob))).scalars().all()
    assert sorted(job.done_at is None for job in jobs) == [False, True]
