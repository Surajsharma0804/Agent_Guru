"""SQLite durability and indexing across slow encoders, interruption and restart."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from Agent_Guru.memory import memory_manager
from Agent_Guru.memory.memory_manager import MemoryManager


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "turns.db"
    monkeypatch.setattr(MemoryManager, "_resolve_db_path", staticmethod(lambda: path))
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        yield db


@pytest.fixture
def encoder(monkeypatch):
    started = asyncio.Event()
    ready = asyncio.Event()

    async def embed(text):
        started.set()
        await ready.wait()
        return [1.0, 0.0]

    monkeypatch.setattr(memory_manager, "_embed_text_async", embed)
    return started, ready


async def test_concurrent_saves_are_durable_before_search_and_survive_cancellation(database, encoder):
    started, ready = encoder
    manager = MemoryManager(platform_override="windows")
    try:
        assert await manager.initialize()
        assert await manager.store_interaction("guru", "first", "reply")
        await asyncio.wait_for(started.wait(), 2)
        assert all(await asyncio.gather(
            manager.store_interaction("guru", "second", "reply"),
            manager.store_interaction("maya", "third", "reply"),
        ))
        assert database.execute("SELECT count(*) FROM interactions").fetchone() == (3,)
        assert [r["user_message"] for r in await manager.recall("GURU")] == ["second", "first"]
        search = asyncio.create_task(manager.search("question"))
        await asyncio.sleep(0)
        search.cancel()
        with pytest.raises(asyncio.CancelledError):
            await search
        ready.set()
        hits = await manager.search("question", personality="MAYA")
        assert [r["user_message"] for r in hits] == ["third"]
        vectors = database.execute("SELECT embedding FROM interactions").fetchall()
        assert [json.loads(row[0]) for row in vectors] == [[1.0, 0.0]] * 3
    finally:
        await manager.shutdown()


async def test_insert_failure_leaves_no_cache_entry_or_pending_write(database, encoder):
    started, ready = encoder
    ready.set()
    manager = MemoryManager(platform_override="linux")
    try:
        assert await manager.initialize()
        database.execute("CREATE TRIGGER reject_save BEFORE INSERT ON interactions "
                         "BEGIN SELECT RAISE(ABORT, 'write failed'); END")
        assert not await manager.store_interaction("GURU", "failed save", "reply")
        assert not started.is_set()
        assert manager.interaction_count() == 0
        assert await manager.recall("GURU") == []
        database.execute("DROP TRIGGER reject_save")
        assert await manager.store_interaction("GURU", "second", "reply")
        assert [r["user_message"] for r in await manager.search("question")] == ["second"]
        assert database.execute("SELECT user_message FROM interactions").fetchall() == [("second",)]
    finally:
        await manager.shutdown()


async def test_failed_index_update_retries_after_restart_without_duplicate_rows(database, encoder):
    _, ready = encoder
    ready.set()
    manager = MemoryManager(platform_override="windows")
    try:
        assert await manager.initialize()
        database.execute("CREATE TRIGGER reject_index BEFORE UPDATE ON interactions "
                         "BEGIN SELECT RAISE(ABORT, 'index failed'); END")
        assert await manager.store_interaction("GURU", "first", "reply")
        assert await manager.search("question") == []
        saved = await manager.recall("GURU")
        assert [r["user_message"] for r in saved] == ["first"]
        assert await manager.shutdown()
        database.execute("DROP TRIGGER reject_index")
        assert await manager.initialize()
        assert await manager.search("question") == saved
        assert await manager.recall("GURU") == saved
        assert json.loads(database.execute("SELECT embedding FROM interactions").fetchone()[0]) == [1.0, 0.0]
    finally:
        await manager.shutdown()


async def test_restart_indexes_pending_history_outside_cache_without_changing_legacy_rows(database, encoder):
    started, ready = encoder
    manager = MemoryManager(platform_override="windows")
    try:
        assert await manager.initialize()
        assert await manager.store_interaction("GURU", "oldest", "reply")
        await asyncio.wait_for(started.wait(), 2)
        assert await manager.shutdown()
        database.executemany(
            "INSERT INTO interactions (personality,user_message,ai_message,timestamp) VALUES ('GURU',?,'ok',?)",
            [(f"legacy {i}", 3_000_000_000 + i) for i in range(500)],
        )
        ready.set()
        assert await manager.initialize()
        assert manager.interaction_count() == 500
        assert await manager.search("question") == []
        # Searching the active cache need not wait for archived rows.
        await asyncio.wait_for(manager._index_task, 5)
        assert database.execute("SELECT count(*) FROM interactions WHERE embedding IS NULL").fetchone() == (500,)
        vector = database.execute("SELECT embedding FROM interactions WHERE user_message='oldest'").fetchone()
        assert json.loads(vector[0]) == [1.0, 0.0]
        assert len(await manager.recall("GURU", limit=501)) == 501
    finally:
        await manager.shutdown()


@pytest.mark.parametrize("attempt", range(5))
async def test_two_managers_can_finish_the_same_pending_turn(database, encoder, attempt):
    started, ready = encoder
    first, second = (MemoryManager(platform_override="windows") for _ in range(2))
    try:
        assert await first.initialize()
        assert await first.store_interaction("GURU", f"first {attempt}", "reply")
        await asyncio.wait_for(started.wait(), 2)
        assert await second.initialize()
        ready.set()
        expected = await first.recall("GURU")
        results = await asyncio.gather(first.search("question"), second.search("question"))
        assert results == [expected, expected]
        assert database.execute("SELECT count(*) FROM interactions").fetchone() == (1,)
    finally:
        await first.shutdown()
        await second.shutdown()


async def test_indexer_cannot_recreate_a_deleted_turn_or_overwrite_a_replacement(database, encoder):
    started, ready = encoder
    manager = MemoryManager(platform_override="windows")
    try:
        assert await manager.initialize()
        assert await manager.store_interaction("GURU", "original", "reply")
        assert await manager.store_interaction("MAYA", "removed", "reply")
        await asyncio.wait_for(started.wait(), 2)
        database.execute("DELETE FROM interactions WHERE personality='MAYA'")
        database.execute("UPDATE interactions SET user_message='replacement' WHERE personality='GURU'")
        ready.set()
        assert await manager.search("question") == []
        assert await manager.recall("MAYA") == []
        assert database.execute("SELECT user_message, embedding FROM interactions").fetchall() == [
            ("replacement", "[]"),
        ]
    finally:
        await manager.shutdown()


async def test_stalled_maya_index_does_not_block_guru_history(database, monkeypatch):
    stalled = asyncio.Event()

    async def embed(text):
        if text == "wait reply":
            stalled.set()
            await asyncio.Event().wait()
        return [1.0, 0.0]

    monkeypatch.setattr(memory_manager, "_embed_text_async", embed)
    manager = MemoryManager(platform_override="windows")
    try:
        assert await manager.initialize()
        assert await manager.store_interaction("guru", "first", "reply")
        assert await manager.store_interaction("maya", "wait", "reply")
        await asyncio.wait_for(stalled.wait(), 2)
        hits = await asyncio.wait_for(manager.search("question", personality="GURU"), 2)
        assert hits == await manager.recall("GURU")
    finally:
        await manager.shutdown()


async def test_cancelled_caller_does_not_strand_a_committed_insert(database, encoder, monkeypatch):
    _, ready = encoder
    ready.set()
    manager = MemoryManager(platform_override="windows")
    committed = asyncio.Event()
    resume = asyncio.Event()
    try:
        assert await manager.initialize()
        execute = manager._db.execute

        async def delayed_insert(sql, args):
            cursor = await execute(sql, args)
            committed.set()
            await resume.wait()
            return cursor

        with monkeypatch.context() as patch:
            def intercept(sql, args):
                return delayed_insert(sql, args) if sql.startswith("INSERT") else execute(sql, args)

            patch.setattr(manager._db, "execute", intercept)
            task = asyncio.create_task(manager.store_interaction("GURU", "first", "reply"))
            await asyncio.wait_for(committed.wait(), 2)
            task.cancel()
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert database.execute("SELECT count(*) FROM interactions").fetchone() == (1,)
        assert manager.interaction_count() == 1
        assert await manager.search("question") == await manager.recall("GURU")
    finally:
        resume.set()
        await manager.shutdown()
