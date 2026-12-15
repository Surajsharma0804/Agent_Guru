"""Reminders outlive the app, and one missed while it was off is said late, not lost.

Reminders were asyncio tasks in memory: if the app stopped before one fired it
was gone, with nothing said. The owner chose (2026-10-07) that a reminder due
while the app was off is said on the next start with how late it is.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from Agent_Guru.platform.features.reminders import Delivery, ReminderManager, _how_late


@pytest.fixture
def store(tmp_path):
    return tmp_path / "reminders.json"


def _speaker(said):
    def speak(text):
        said.append(text)
        return Delivery.DELIVERED

    return speak


def _kept(store):
    return json.loads(store.read_text(encoding="utf-8")) if store.exists() else []


def _notification(store):
    row, = _kept(store)
    notice, = row["scheduler_lifecycle"]["notifications"].values()
    return notice


@pytest.mark.parametrize(("result", "state"), [
    (None, "delivery_unknown"), ("raises", "delivery_unknown"),
    (Delivery.UNKNOWN, "delivery_unknown"), (Delivery.PERMANENT_FAILURE, "permanent_failure"),
])
async def test_inconclusive_or_permanent_delivery_survives_restart(store, result, state):
    calls = []

    async def callback(text):
        calls.append(text)
        if result == "raises":
            raise OSError
        return result

    first = ReminderManager(callback, store)
    await first.set_reminder("once", seconds=-1)
    await asyncio.gather(*first._tasks.values())
    assert _notification(store)["state"] == state
    await first.shutdown()
    successor = ReminderManager(callback, store)
    try:
        assert await successor.restore() == []
        assert not successor.list_reminders()
        assert _notification(store)["state"] == state
        assert calls == ["once"]
    finally:
        await successor.shutdown()


async def test_notification_attempts_resume_without_reset_or_extra_attempt(store, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    calls = []

    async def callback(_):
        notice = _notification(store)
        assert notice["state"] == "attempting"
        calls.append((notice["attempt_id"], notice["attempts"]))
        return Delivery.RETRYABLE_FAILURE

    store.write_text(json.dumps([{"reminder_id": "r", "message": "test", "fire_at": now - 1}]))
    for number, delay in enumerate((30, 120, 600, None), start=1):
        manager = ReminderManager(callback, store)
        assert await manager.restore() == []
        await manager.shutdown()
        notice = _notification(store)
        assert notice["attempts"] == number
        if delay:
            assert notice["state"] == "retry_wait"
            assert notice["retry_at"] == now + delay
            early = ReminderManager(callback, store)
            await early.restore()
            await early.shutdown()
            assert len(calls) == number
            now += delay
        else:
            assert notice["state"] == "exhausted"
    final = ReminderManager(callback, store)
    await final.restore()
    await final.shutdown()
    assert [number for _, number in calls] == [1, 2, 3, 4]
    assert len({key for key, _ in calls}) == 4
    assert _notification(store)["state"] == "exhausted"


async def test_overdue_retries_are_spaced_across_restarts(store, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    first = ReminderManager(store_path=store)
    try:
        for message in ("first", "second", "third"):
            await first.set_reminder(message, seconds=-1)
        await asyncio.gather(*first._tasks.values())
    finally:
        await first.shutdown()

    now += 3600
    spoken = []
    for index, message in enumerate(("first", "second", "third")):
        owner = ReminderManager(_speaker(spoken), store)
        try:
            assert await owner.restore() == [message]
            assert len(spoken) == index + 1
            waiting = [n for row in _kept(store) for n in row["scheduler_lifecycle"]["notifications"].values()]
            assert len(waiting) == 2 - index
            assert all(n["attempts"] == 1 and n["retry_at"] > now for n in waiting)
        finally:
            await owner.shutdown()
        now += 30
    assert spoken == ["first", "second", "third"]


async def test_reserved_attempt_is_reused_after_restart(store):
    first = ReminderManager(lambda _: Delivery.RETRYABLE_FAILURE, store)
    await first.set_reminder("once", seconds=-1)
    await asyncio.gather(*first._tasks.values())
    await first.shutdown()
    rows = _kept(store)
    notice, = rows[0]["scheduler_lifecycle"]["notifications"].values()
    notice.update(state="attempt_reserved", retry_at=None)
    store.write_text(json.dumps(rows))
    observed = []

    def callback(_):
        observed.append(_notification(store))
        return Delivery.DELIVERED

    second = ReminderManager(callback, store)
    try:
        assert await second.restore() == ["once"]
        assert observed == [dict(notice, state="attempting")]
        assert _kept(store) == []
    finally:
        await second.shutdown()


async def test_shutdown_keeps_ownership_until_sync_speaker_finishes(store):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow(text):
        entered.set()
        release.wait(10)
        calls.append(text)
        return Delivery.DELIVERED

    old = ReminderManager(slow, store)
    new = ReminderManager(_speaker(calls), store)
    try:
        await old.set_reminder("old", seconds=-1)
        assert await asyncio.to_thread(entered.wait, 5)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(old.shutdown(), 0.05)
        await new.restore()
        assert new.standby
        assert _notification(store)["state"] == "attempting"
        release.set()
        await asyncio.wait_for(old.shutdown(), 5)
        await new.restore()
        assert not new.standby
        assert calls == ["old"]
        assert _notification(store)["state"] == "delivery_unknown"
        assert "I'll remind" in await new.set_reminder("new", seconds=3600)
        assert [r.message for r in new.list_reminders()] == ["new"]
    finally:
        release.set()
        await old.shutdown()
        await new.shutdown()


async def test_a_reminder_is_kept_on_disk_until_it_fires(store):
    said = []
    manager = ReminderManager(speak_callback=_speaker(said), store_path=store)
    await manager.set_reminder("drink water", seconds=0.2)
    assert [r["message"] for r in _kept(store)] == ["drink water"]  # nosec B101
    await asyncio.sleep(0.5)
    assert said == ["drink water"] and _kept(store) == []  # nosec B101


async def test_a_reminder_set_before_a_restart_fires_after_it(store):
    first = ReminderManager(store_path=store)
    await first.set_reminder("call John", seconds=0.4)
    first.close()
    said = []
    again = ReminderManager(speak_callback=_speaker(said), store_path=store)
    assert await again.restore() == []  # nosec B101  not due yet, nothing said now
    await asyncio.sleep(0.7)
    assert said == ["call John"] and _kept(store) == []  # nosec B101


async def test_a_reminder_missed_while_off_is_said_with_how_late(store):
    store.write_text(json.dumps([{"reminder_id": "r1", "message": "take your medicine",
                                  "fire_at": 1000.0, "created_at": 900.0, "fired": False}]), encoding="utf-8")
    said = []
    manager = ReminderManager(speak_callback=_speaker(said), store_path=store)
    out = await manager.restore(now=1000.0 + 40 * 60)
    assert said == out == ["You had a reminder 40 minutes ago: take your medicine"]  # nosec B101
    assert _kept(store) == []  # nosec B101  said once, not again on the next start


async def test_missed_and_pending_reminders_are_sorted_out_together(store):
    now = time.time()
    store.write_text(json.dumps([
        {"reminder_id": "later", "message": "stretch", "fire_at": now + 3600, "created_at": now},
        {"reminder_id": "missed", "message": "lunch", "fire_at": now - 2 * 3600, "created_at": now - 3 * 3600},
    ]), encoding="utf-8")
    said = []
    manager = ReminderManager(speak_callback=_speaker(said), store_path=store)
    await manager.restore(now=now)
    assert said == ["You had a reminder 2 hours ago: lunch"]  # nosec B101
    assert [r["message"] for r in _kept(store)] == ["stretch"]  # nosec B101
    manager.cancel_reminder("later")
    assert _kept(store) == []  # nosec B101  a cancel is kept too


@pytest.mark.parametrize(("seconds", "words"), [
    (30, None), (60, "1 minute"), (40 * 60 + 13, "40 minutes"), (5400, "1 hour 30 minutes"),
    (3 * 86400 + 7200, "3 days"),
])
def test_how_late_is_said_in_words_fit_to_speak(seconds, words):
    assert _how_late(seconds) == words  # nosec B101


@pytest.mark.parametrize("original", [
    b"{not json", b"", b"\xff", b"null", b'{"reminders":[]}', b"[null, {}]",
    b'[{"reminder_id":"x","message":"private","fire_at":false}]',
    b'[{"reminder_id":"x","message":"private","fire_at":1,"fire_at":2}]',
])
async def test_an_unreadable_store_is_set_aside_not_overwritten(store, original, caplog):
    from Agent_Guru.platform.features.reminders import SchedulerError

    old = store.with_suffix(".unreadable.json")
    old.write_bytes(b"earlier evidence")
    store.write_bytes(original)
    said = []
    manager = ReminderManager(_speaker(said), store)
    try:
        for attempt in (1, 2):
            with pytest.raises(SchedulerError):
                await manager.restore()
            with pytest.raises(SchedulerError):
                manager.list_reminders()
            assert "I'll remind" not in await manager.set_reminder("unsafe", seconds=1)
            artifacts = list(store.parent.glob("reminders.recovery.*.json"))
            assert len(artifacts) == attempt
            assert all(path.read_bytes() == original for path in artifacts)
            assert store.read_bytes() == original
            assert old.read_bytes() == b"earlier evidence"
            assert not said
            assert "private" not in caplog.text
    finally:
        manager.close()


def legacy(rid, **overrides):
    return {"reminder_id": rid, "message": rid, "fire_at": time.time() + 3600, **overrides}


async def test_mixed_registry_preserves_invalid_records_and_metadata(store, caplog):
    extra = {"approval": {"by": "owner"}, "kind": "action", "enabled": False}
    valid = legacy("kept", extension=extra)
    raw = json.dumps([valid, legacy("duplicate"), legacy("duplicate", message="conflict"),
                      legacy("invalid", fire_at="private value"), None, legacy("finished", fired=True),
                      legacy("disabled", enabled=False, fire_at=1)]).encode()
    store.write_bytes(raw)
    said = []
    manager = ReminderManager(_speaker(said), store)
    try:
        assert await manager.restore() == []
        assert not said
        assert [r.message for r in manager.list_reminders()] == ["kept", "disabled"]
        assert list(manager._tasks) == ["kept"]
        assert manager.set_enabled("kept", False)
        row = _kept(store)[0]
        assert row["kind"] == "say"
        assert row["approval"] is None
        assert row["extension"] == extra
        assert row["created_at"] == valid["fire_at"]
        assert row["fire_at"] == valid["fire_at"]
        artifact, = store.parent.glob("reminders.recovery.*.json")
        assert artifact.read_bytes() == raw
        assert "private value" not in caplog.text
    finally:
        manager.close()


async def test_missing_and_empty_stores_and_existing_capacity(store, monkeypatch):
    from Agent_Guru.platform.features import reminders

    monkeypatch.setattr(reminders, "MAX_TASKS", 1)
    for rows in (None, [], [legacy("a"), legacy("b")]):
        if rows is not None:
            store.write_text(json.dumps(rows))
        manager = ReminderManager(store_path=store)
        try:
            assert await manager.restore() == []
            assert len(manager.list_reminders()) == len(rows or [])
            assert store.exists() == (rows is not None)
            if rows:
                assert "only keep" in await manager.set_reminder("overflow", seconds=10)
                assert len(_kept(store)) == 2
        finally:
            manager.close()


async def test_reminder_ids_do_not_repeat_across_runs(store):
    first = ReminderManager(store_path=store)
    await first.set_reminder("a", seconds=60)
    first.close()
    second = ReminderManager(store_path=store)
    await second.restore()
    await second.set_reminder("b", seconds=60)
    ids = [r["reminder_id"] for r in _kept(store)]
    assert len(ids) == len(set(ids)) == 2  # nosec B101
    second.close()


async def test_saying_a_reminder_does_not_hold_up_the_event_loop(store):
    # The speaker synthesizes and plays the whole sentence. Called on the event
    # loop, it stalled wake-word listening for as long as the reminder took to
    # say. The fix offloads the callback to a thread with asyncio.to_thread.
    #
    # What this checks:
    #   1. speak() runs on a worker thread, never the loop thread.
    #   2. The loop is not blocked while speak sleeps: a coroutine scheduled
    #      concurrently can observe the speak thread working and tick at least
    #      once during the 0.3-second sleep, even under CI load.
    #
    # What it deliberately avoids:
    #   The old version counted absolute ticks in a 500-ms window and required
    #   > 20. Under a fully-loaded CI runner, the asyncio timer resolution can
    #   push 10-ms sleeps to 20+ ms, dropping the count below the threshold and
    #   making the test fail without the loop ever having been blocked. The fix
    #   uses an asyncio.Event set by a concurrent task: if the loop is blocked
    #   the event can never be set while speak runs, so the assertion is tight
    #   without depending on absolute timing.
    loop_thread = threading.get_ident()
    on_loop_thread: list[bool] = []
    speak_started = threading.Event()   # set by the speak thread when it starts
    loop_ticked = asyncio.Event()       # set by the event loop while speak runs

    def speak(text: str) -> Delivery:
        on_loop_thread.append(threading.get_ident() == loop_thread)
        speak_started.set()             # tell the watcher the thread is live
        time.sleep(0.3)
        return Delivery.DELIVERED

    async def watch() -> None:
        # Wait until speak has started on its thread, then tick the loop once.
        # If speak were on the loop thread, this coroutine would never get to
        # run during speak and loop_ticked would stay clear.
        await asyncio.to_thread(speak_started.wait, 2.0)
        loop_ticked.set()

    manager = ReminderManager(speak_callback=speak, store_path=store)
    watcher = asyncio.create_task(watch())
    await manager.set_reminder("stand up", seconds=0)

    # Wait up to 1 s for both speak and the loop tick to complete.
    await asyncio.wait_for(loop_ticked.wait(), timeout=1.0)
    await watcher

    assert on_loop_thread == [False]    # speak never ran on the loop thread  # nosec B101
    assert loop_ticked.is_set()         # the loop could schedule while speak ran  # nosec B101


async def test_without_a_store_nothing_is_written(tmp_path):
    manager = ReminderManager()
    await manager.set_reminder("x", seconds=60)
    assert list(tmp_path.iterdir()) == []  # nosec B101
    assert await manager.restore() == []  # nosec B101
    for task in manager._tasks.values():
        task.cancel()


async def test_the_assistant_restores_kept_reminders_when_it_starts(store, monkeypatch):
    from Agent_Guru.integration.gpu_pool import GPUResourcePool
    from Agent_Guru.integration.orchestrator import IntegrationOrchestrator

    class NoFiller:
        _initialized = True

    # Startup warms the Kokoro filler cache, which takes tens of seconds.
    monkeypatch.setattr("Agent_Guru.speech.filler_response.get_filler_cache", NoFiller)

    store.write_text(json.dumps([{"reminder_id": "r1", "message": "water the plants", "fire_at": time.time() - 3600,
                                  "created_at": 0.0}]), encoding="utf-8")
    said = []
    orch = IntegrationOrchestrator(
        speech_engine=None, vision_engine=None, llm_runtime=None, platform_controller=None,
        agent_orchestrator=None, memory=None, reasoning=None, security=None, policy=None,
        avatar=None, deployment=None, gpu_pool=GPUResourcePool(), reminder_store=store,
    )
    orch._reminders().set_speak_callback(_speaker(said))
    await orch.startup()
    [line] = said
    assert line.startswith("You had a reminder 1 hour") and line.endswith("ago: water the plants")  # nosec B101
