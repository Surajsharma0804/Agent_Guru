"""Scheduler ownership and persistence across managers sharing one synthetic store."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from Agent_Guru.integration.orchestrator import IntegrationOrchestrator
from Agent_Guru.integration.task_tools import TaskTools
from Agent_Guru.platform.features.reminders import Delivery, ReminderManager
from Agent_Guru.utils import secure_file


@pytest.fixture
def store(tmp_path):
    return tmp_path / "reminders.json"


def _speaker(said):
    def speak(text):
        said.append(text)
        return Delivery.DELIVERED

    return speak


def messages(store):
    return [row["message"] for row in json.loads(store.read_bytes())]


async def test_close_after_history_cannot_replay_due_occurrence(store):
    calls = []

    async def run(*_):
        calls.append("effect")
        return SimpleNamespace(status="success")

    first = ReminderManager(store_path=store)
    first.set_tool_runner(run)
    first.set_audit(lambda *_: first.close())
    task = await action(first, -1)
    await asyncio.gather(first._tasks[task.reminder_id], return_exceptions=True)
    second = ReminderManager(store_path=store)
    second.set_tool_runner(run)
    try:
        await second.restore()
        await asyncio.gather(*second._tasks.values())
        assert calls == ["effect"]
        assert not second.list_reminders()
    finally:
        second.close()


async def test_missing_speaker_never_reports_delivery(store):
    store.write_text(json.dumps([{"reminder_id": "r", "message": "overdue", "fire_at": time.time() - 1}]))
    manager = ReminderManager(store_path=store)
    try:
        assert await manager.restore() == []
        assert messages(store) == ["overdue"]
    finally:
        manager.close()


async def action(manager, delay=3600):
    return await manager.add_action(
        "synthetic", server="fake", tool="counter", arguments={}, fire_at=time.time() + delay,
        approved_by="owner", approval_expires_at=time.time() + 7200,
    )


@pytest.mark.parametrize("kind", ["check", "action"])
async def test_overdue_work_sees_complete_registry(store, kind, monkeypatch):
    from Agent_Guru.platform.features.reminders import action_fingerprint

    now = time.time()
    work = {"reminder_id": "due", "kind": kind, "fire_at": now - 1, "message": "due",
            "server": "fake", "tool": "read", "arguments": {}}
    if kind == "check":
        work["every_s"] = 600
    else:
        work["approval"] = {"by": "owner", "fingerprint": action_fingerprint("fake", "read", {}),
                            "approved_at": now - 30, "expires_at": now + 600}
    store.write_text(json.dumps([work,
        {"reminder_id": "early", "message": "missed", "fire_at": now - 30},
        {"reminder_id": "later", "message": "future", "fire_at": now + 3600}]))
    snapshots, spoken, executions = [], [], []
    write = secure_file.secure_write_bytes
    entered = asyncio.Event()

    def capture(path, data, **kwargs):
        write(path, data, **kwargs)
        snapshots.append(messages(store))

    async def say(text):
        if "missed" in text:
            spoken.append([r.message for r in manager.list_reminders()])
            await asyncio.wait_for(entered.wait(), 5)
        return Delivery.DELIVERED

    async def run(*args):
        executions.append(messages(store))
        entered.set()
        return SimpleNamespace(status="success", output="ok")

    monkeypatch.setattr(secure_file, "secure_write_bytes", capture)
    manager = ReminderManager(say, store)
    manager.set_tool_runner(run)
    try:
        await manager.restore(now=now)
        assert all("future" in row for row in snapshots), snapshots
        assert executions == [["due", "missed", "future"]]
        assert spoken == [["due", "missed", "future"]]
        assert "future" in messages(store)
        assert "missed" not in messages(store)
    finally:
        manager.close()



def test_recovery_publication_checks_real_permissions_and_collision(store, monkeypatch):
    original_link = os.link
    collisions = []

    def collide(source, target):
        if not collisions:
            target.write_bytes(b"prior")
            collisions.append(target)
        original_link(source, target)

    monkeypatch.setattr(os, "link", collide)
    evidence = secure_file.preserve_recovery_bytes(store, b"actual", before_publish=lambda: None)
    assert collisions[0].read_bytes() == b"prior"
    assert evidence.read_bytes() == b"actual"
    assert not list(store.parent.glob("*.tmp"))
    if sys.platform == "win32":
        import win32api
        import win32con
        import win32security as sec

        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        user = sec.GetTokenInformation(token, sec.TokenUser)[0]
        sd = sec.GetFileSecurity(str(evidence), sec.DACL_SECURITY_INFORMATION | sec.OWNER_SECURITY_INFORMATION)
        assert sd.GetSecurityDescriptorOwner() == user
        assert sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED
        acl = sd.GetSecurityDescriptorDacl()
        assert acl.GetAceCount() == 1
        assert acl.GetAce(0)[0] == (sec.ACCESS_ALLOWED_ACE_TYPE, 0)
        assert acl.GetAce(0)[2] == user
    else:
        import stat

        assert evidence.stat().st_uid == os.geteuid()
        assert stat.S_IMODE(evidence.stat().st_mode) == 0o600



def kept_row(rid):
    return {"reminder_id": rid, "message": rid, "fire_at": time.time() + 3600}


async def wait_for_phase(manager, phase):
    async with asyncio.timeout(5):
        while manager._phase.name != phase:
            await asyncio.sleep(0)


async def test_restore_barrier_blocks_mutation_and_shares_one_attempt(store, monkeypatch):
    from Agent_Guru.platform.features.reminders import SchedulerError

    store.write_text(json.dumps([kept_row("first"), kept_row("second")]))
    m = ReminderManager(store_path=store)
    calls = []
    write = secure_file.secure_write_bytes

    def capture(path, data, **kwargs):
        calls.append(data)
        write(path, data, **kwargs)

    monkeypatch.setattr(secure_file, "secure_write_bytes", capture)
    try:
        leader = asyncio.create_task(m.restore())
        await wait_for_phase(m, "VALIDATING")
        with pytest.raises(SchedulerError):
            m.list_reminders()
        with pytest.raises(SchedulerError):
            m._save()
        with pytest.raises(SchedulerError):
            m.cancel_reminder("first")
        with pytest.raises(SchedulerError):
            m.set_enabled("first", False)
        assert "I'll remind" not in await m.set_reminder("bad", seconds=10)
        with pytest.raises(SchedulerError):
            await action(m)
        follower = asyncio.create_task(m.restore())
        cancelled = asyncio.create_task(m.restore())
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert await leader == []
        assert await follower == []
        timers = m._tasks.copy()
        assert await m.restore() == []
        assert m._tasks == timers
        assert len(timers) == 2
        assert len(calls) == 1
        assert messages(store) == ["first", "second"]
    finally:
        m.close()


@pytest.mark.parametrize("phase", ["VALIDATING", "ACTIVATING"])
async def test_cancelled_restore_retries_from_new_owner_and_snapshot(store, phase):
    from Agent_Guru.platform.features.reminders import SchedulerError

    said = []
    store.write_text(json.dumps([kept_row("original")]))
    m = ReminderManager(_speaker(said), store)
    other = ReminderManager(store_path=store)
    try:
        attempt = asyncio.create_task(m.restore())
        await wait_for_phase(m, phase)
        generation = m._owner
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt
        assert not generation.valid()
        assert not m._tasks
        with pytest.raises(SchedulerError):
            m.list_reminders()
        await other.restore()
        await other.set_reminder("other", seconds=3600)
        await m.restore()
        assert m.standby
        assert not m._tasks
        other.close()
        await m.restore()
        assert m._owner is not generation
        assert messages(store) == ["original", "other"]
        assert len(m._tasks) == 2
        assert not said
    finally:
        other.close()
        m.close()


async def test_activation_failure_fences_prepared_timers_and_retries(store, monkeypatch):
    store.write_text(json.dumps([kept_row("one"), kept_row("two")]))
    m = ReminderManager(store_path=store)
    schedule = m._schedule
    prepared = []

    def fail_second(*args):
        if prepared:
            fail()
        schedule(*args)
        prepared.extend(m._tasks.values())

    try:
        with monkeypatch.context() as guard:
            guard.setattr(m, "_schedule", fail_second)
            with pytest.raises(OSError, match="synthetic persistence failure"):
                await m.restore()
        await asyncio.sleep(0)
        assert prepared[0].cancelled()
        assert not m._tasks
        assert messages(store) == ["one", "two"]
        store.write_text(json.dumps([kept_row("replacement")]))
        await m.restore()
        assert list(m._tasks) == ["replacement"]
    finally:
        m.close()


@pytest.mark.parametrize("change", ["marker", "file", "close"])
async def test_restore_interruption_before_commit_never_overwrites_successor(store, change):
    from Agent_Guru.platform.features.reminders import SchedulerError

    original = json.dumps([kept_row("old")])
    store.write_text(original)
    manager = ReminderManager(store_path=store)
    try:
        attempt = asyncio.create_task(manager.restore())
        await wait_for_phase(manager, "VALIDATING")
        if change == "marker":
            store.with_suffix(".lock").write_text(str(os.getppid()))
        elif change == "file":
            store.write_text("[]")
        else:
            manager.close()
        with pytest.raises(SchedulerError):
            await attempt
        assert not manager._tasks
        assert store.read_text() == ("[]" if change == "file" else original)
    finally:
        manager.close()


async def test_inaccessible_store_is_not_corruption_and_can_be_retried(store, monkeypatch):
    from Agent_Guru.platform.features.reminders import SchedulerError

    raw = json.dumps([kept_row("private")])
    store.write_text(raw)
    m = ReminderManager(store_path=store)
    open_path = Path.open

    def deny(path, *args, **kwargs):
        if path == store:
            raise PermissionError
        return open_path(path, *args, **kwargs)

    try:
        with monkeypatch.context() as guard:
            guard.setattr(Path, "open", deny)
            with pytest.raises(SchedulerError):
                await m.restore()
        assert store.read_text() == raw
        assert not list(store.parent.glob("*.recovery.*"))
        assert "I'll remind" not in await m.set_reminder("bad", seconds=10)
        await m.restore()
        assert [r.message for r in m.list_reminders()] == ["private"]
    finally:
        m.close()


@pytest.mark.parametrize("point", ["create", "permission", "write", "flush", "fsync", "link", "verify", "commit"])
async def test_recovery_failure_preserves_exact_source_and_prevents_activity(store, point, monkeypatch):
    from Agent_Guru.platform.features.reminders import SchedulerError

    original = json.dumps([kept_row("ok"), None]).encode()
    store.write_bytes(original)
    said = []
    m = ReminderManager(_speaker(said), store)
    verify = secure_file._verify_private

    def check(path, info):
        if ".recovery." in path.name:
            fail()
        verify(path, info)

    try:
        with monkeypatch.context() as guard:
            if point in {"create", "permission", "commit"}:
                name = {"create": "_open_private", "permission": "_verify_private", "commit": "secure_write_bytes"}[point]
                guard.setattr(secure_file, name, fail)
            elif point == "verify":
                guard.setattr(secure_file, "_verify_private", check)
            elif point in {"write", "flush"}:
                open_fd = os.fdopen

                def faulty_open(fd, mode):
                    handle = open_fd(fd, mode)
                    setattr(handle, point, fail)
                    return handle

                guard.setattr(os, "fdopen", faulty_open)
            else:
                guard.setattr(os, point, fail)
            with pytest.raises(SchedulerError):
                await m.restore()
        assert store.read_bytes() == original
        assert not list(store.parent.glob("*.tmp"))
        assert not m._tasks
        assert not said
        assert not m._reminders
        assert "I'll remind" not in await m.set_reminder("unsafe", seconds=60)
        await m.restore()
        assert messages(store) == ["ok"]
        artifacts = list(store.parent.glob("*.recovery.*"))
        assert len(artifacts) == (2 if point in {"commit", "verify"} else 1)
        assert all(path.read_bytes() == original for path in artifacts)
    finally:
        m.close()


@pytest.mark.parametrize("during", ["evidence", "registry"])
async def test_cancellation_during_fsync_cannot_release_or_publish(store, monkeypatch, during):
    from Agent_Guru.platform.features.reminders import SchedulerError

    raw = json.dumps([kept_row("one"), None] if during == "evidence" else [kept_row("one")])
    store.write_text(raw)
    m = ReminderManager(store_path=store)
    contender = ReminderManager(store_path=store)
    sync = os.fsync
    checked = []

    def cancel(fd):
        sync(fd)
        asyncio.current_task().cancel()
        with pytest.raises(SchedulerError):
            m.close()
        assert not contender._take_lock()
        checked.append(m._owner.valid())

    try:
        with monkeypatch.context() as guard:
            guard.setattr(os, "fsync", cancel)
            with pytest.raises(asyncio.CancelledError):
                await m.restore()
        assert checked == [True]
        assert store.read_text() == raw
        assert not list(store.parent.glob("*.recovery.*"))
        await contender.restore()
        assert messages(store) == ["one"]
    finally:
        m.close()
        contender.close()



async def test_same_process_managers_have_one_owner(store):
    owner = ReminderManager(store_path=store)
    other = ReminderManager(store_path=store.parent / ".." / store.parent.name / store.name)
    try:
        await owner.set_reminder("one", seconds=3600)
        await other.restore()
        assert other.standby
        assert [r.message for r in other.list_reminders()] == ["one"]
        owner.close()
        await other.restore()
        assert not other.standby
        await other.set_reminder("two", seconds=7200)
        assert messages(store) == ["one", "two"]
        assert "closed" in (await owner.set_reminder("stale", seconds=60)).lower()
        assert messages(store) == ["one", "two"]
    finally:
        other.close()
        owner.close()


async def test_standby_listing_is_read_only_and_current(store, monkeypatch):
    owner = ReminderManager(store_path=store)
    said = []
    other = ReminderManager(_speaker(said), store)
    runner = AsyncMock()
    other.set_tool_runner(runner)
    try:
        await action(owner)
        await other.restore()
        assert other.standby
        other.list_reminders()[0].arguments["edit"] = True
        await owner.set_reminder("new", seconds=3600)
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in store.parent.iterdir() if p.suffix != ".lock"}
        tools = TaskTools()
        tools.bind(SimpleNamespace(_reminders=lambda: other))
        with monkeypatch.context() as guard:
            for method in ("restore", "_take_up", "_save", "_schedule", "_say", "_run", "_execute"):
                guard.setattr(other, method, fail)
            guard.setattr(secure_file, "secure_write_bytes", fail)
            reply, failed = await tools.call("list_tasks", {})
            assert not failed
            assert "synthetic" in reply
            assert "new" in reply
            assert "edit" not in reply
        assert before == {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in store.parent.iterdir() if p.suffix != ".lock"}
        assert not other._tasks
        assert not other._reminders
        assert not said
        runner.assert_not_called()
        assert owner.list_reminders()[0].arguments == {}
    finally:
        other.close()
        owner.close()


@pytest.mark.parametrize("content", [None, "{", "{}", "[{}]", '[{"reminder_id":"x","message":"a","fire_at":"bad"}]'])
async def test_standby_reports_unavailable_instead_of_empty(store, content):
    store.with_suffix(".lock").write_text(str(os.getppid()))
    if content is not None:
        store.write_text(content)
    m = ReminderManager(store_path=store)
    try:
        await m.restore()
        tools = TaskTools()
        tools.bind(SimpleNamespace(_reminders=lambda: m))
        reply, failed = await tools.call("list_tasks", {})
        assert failed
        assert "unavailable" in reply.lower()
        assert (store.read_text() if store.exists() else None) == content
        assert not m._tasks
        store.write_text("[]")
        assert m.list_reminders() == []
    finally:
        m.close()


async def test_registry_created_after_empty_acquisition_blocks_first_write(store):
    m = ReminderManager(store_path=store)
    try:
        await m.restore()
        store.write_text("[]")
        assert "I'll remind" not in await m.set_reminder("stale", seconds=30)
        assert store.read_text() == "[]"
        assert not m._tasks
    finally:
        m.close()


async def test_takeover_cannot_adopt_a_replacement_after_acquisition(store, monkeypatch):
    owner = ReminderManager(store_path=store)
    other = ReminderManager(store_path=store)
    acquire = other._take_lock

    def replace_after_lock():
        acquired = acquire()
        store.write_text("[]")
        return acquired

    try:
        await owner.set_reminder("old", seconds=3600)
        await other.restore()
        owner.close()
        monkeypatch.setattr(other, "_take_lock", replace_after_lock)
        with pytest.raises(ValueError, match="changed"):
            await other.restore()
        assert store.read_text() == "[]"
        assert not other._tasks
    finally:
        owner.close()
        other.close()


async def test_restore_rechecks_ownership_before_creating_timers(store):
    m = ReminderManager(store_path=store)
    try:
        await m.set_reminder("pending", seconds=3600)
        timers = m._tasks.copy()
        before = store.read_bytes()
        store.with_suffix(".lock").write_text(str(os.getppid()))
        with pytest.raises(ValueError, match="unavailable"):
            await m.restore()
        assert m._tasks == timers
        assert store.read_bytes() == before
    finally:
        m.close()


@pytest.mark.parametrize("when", ["first", "later", "identical"])
async def test_change_during_fsync_prevents_publication(store, monkeypatch, when):
    m = ReminderManager(store_path=store)
    real_fsync = os.fsync
    try:
        if when == "first":
            store.write_text("[]")
        else:
            await m.set_reminder("original", seconds=3600)
        external = store.read_bytes() if when == "identical" else b"[ ]"
        replacement = store.with_name("replacement.json")
        replacement.write_bytes(external)
        identity = replacement.stat()

        def change_during_sync(fd):
            real_fsync(fd)
            replacement.replace(store)

        monkeypatch.setattr(secure_file.os, "fsync", change_during_sync)
        if when == "first":
            with pytest.raises(ValueError, match="changed"):
                await m.restore()
        else:
            assert "I'll remind" not in await m.set_reminder("unsafe", seconds=60)
        assert os.path.samestat(identity, store.stat())
        assert store.read_bytes() == external
        assert not list(store.parent.glob("*.tmp"))
    finally:
        m.close()


async def test_standby_rejects_every_mutation(store):
    store.write_text(json.dumps([{"reminder_id": "kept", "message": "owner", "fire_at": time.time() + 3600}]))
    store.with_suffix(".lock").write_text(str(os.getppid()))
    before = store.read_bytes()
    said = []
    m = ReminderManager(_speaker(said), store)
    try:
        await m.restore()
        assert m.standby
        orch = SimpleNamespace(_reminders=lambda: m)
        reply = await IntegrationOrchestrator._handle_reminder(orch, "remind me in 2 minutes to stretch")
        assert "another" in reply.lower()
        assert "I'll remind" not in reply
        assert "another" in (await m.set_timer(0)).lower()
        with pytest.raises(ValueError, match="Another"):
            await action(m)
        with pytest.raises(ValueError, match="Another"):
            await m.add_check("check", server="fake", tool="read", arguments={}, every_s=300)
        with pytest.raises(ValueError, match="Another"):
            m.set_enabled("kept", False)
        tools = TaskTools()
        tools.bind(orch)
        reply, failed = await tools.call("cancel_task", {"task_id": "kept"})
        assert failed
        assert "another" in reply.lower()
        with pytest.raises(ValueError, match="Another"):
            m._save()
        assert not m._tasks
        assert not said
        assert store.read_bytes() == before
    finally:
        m.close()
    assert store.with_suffix(".lock").read_text() == str(os.getppid())


@pytest.mark.parametrize("marker", ["", "unknown", "0", "-1"])
async def test_ambiguous_legacy_marker_prevents_takeover(store, marker):
    lock = store.with_suffix(".lock")
    lock.write_text(marker)
    m = ReminderManager(store_path=store)
    try:
        await m.restore()
        assert m.standby
        assert lock.read_text() == marker
    finally:
        m.close()


async def test_current_pid_does_not_prove_ownership(store):
    store.with_suffix(".lock").write_text(str(os.getpid()))
    m = ReminderManager(store_path=store)
    try:
        await m.restore()
        assert m.standby
    finally:
        m.close()


async def test_kernel_lock_excludes_writer_without_pid_marker(store):
    m = ReminderManager(store_path=store)
    try:
        with store.with_suffix(".owner.lock").open("w+b") as held:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            await m.restore()
            assert m.standby
            assert "another" in (await m.set_reminder("blocked", seconds=60)).lower()
            assert not store.exists()
        await m.restore()
        await m.set_reminder("available", seconds=3600)
        assert messages(store) == ["available"]
    finally:
        m.close()


async def test_direct_creation_cannot_replace_an_existing_store(store):
    store.write_text(json.dumps([{"reminder_id": "r", "message": "kept", "fire_at": time.time() + 60}]))
    m = ReminderManager(store_path=store)
    try:
        assert "I'll remind" not in await m.set_reminder("premature", seconds=60)
        assert messages(store) == ["kept"]
        assert not m._tasks
        await m.restore()
        await m.set_reminder("ready", seconds=3600)
        assert messages(store) == ["kept", "ready"]
    finally:
        m.close()


async def test_unexpected_store_replacement_blocks_stale_save(store):
    m = ReminderManager(store_path=store)
    try:
        await m.set_reminder("old", seconds=3600)
        store.write_text(json.dumps([{"reminder_id": "new", "message": "external", "fire_at": time.time() + 90}]))
        reply = await m.set_reminder("stale", seconds=60)
        assert "I'll remind" not in reply
        assert messages(store) == ["external"]
    finally:
        m.close()


async def test_former_owner_cannot_overwrite_replacement(store):
    entered = asyncio.Event()
    old = ReminderManager(store_path=store)
    new = ReminderManager(lambda _: Delivery.DELIVERED, store)
    calls = []

    async def blocked(*_args):
        calls.append("started")
        entered.set()
        await asyncio.Event().wait()

    old.set_tool_runner(blocked)
    new.set_tool_runner(blocked)
    try:
        await old.restore()
        r = await action(old, -1)
        timer = old._tasks[r.reminder_id]
        await asyncio.wait_for(entered.wait(), 5)
        old.close()
        await old.shutdown()
        await new.restore()
        await new.set_reminder("replacement", seconds=3600)
        await asyncio.wait_for(timer, 5)
        assert messages(store) == ["replacement"]
        assert calls == ["started"]
        with pytest.raises(ValueError, match="closed"):
            old._save()
        assert messages(store) == ["replacement"]
    finally:
        old.close()
        new.close()


def fail(*args, **kwargs):
    msg = "synthetic persistence failure"
    raise OSError(msg)


@pytest.mark.parametrize("operation", ["create", "cancel", "disable", "action"])
async def test_failed_mutation_preserves_registry_and_timer(store, monkeypatch, operation):
    m = ReminderManager(store_path=store)
    try:
        await m.set_reminder("kept", seconds=3600)
        rid = m.list_reminders()[0].reminder_id
        timer = m._tasks[rid]
        before = store.read_bytes()
        tools = TaskTools()
        orch = SimpleNamespace(_reminders=lambda: m)
        tools.bind(orch)
        monkeypatch.setattr(secure_file, "secure_write_bytes", fail)
        if operation == "create":
            reply = await IntegrationOrchestrator._handle_reminder(orch, "remind me in 2 minutes to stretch")
            assert "couldn't" in reply
            assert "I'll remind" not in reply
        elif operation == "cancel":
            reply, failed, *_ = await tools.call("cancel_task", {"task_id": rid})
            assert failed
            assert "Cancelled" not in reply
        elif operation == "disable":
            with pytest.raises(ValueError, match="save"):
                m.set_enabled(rid, False)
        else:
            with pytest.raises(ValueError, match="save"):
                await action(m)
        assert store.read_bytes() == before
        assert [(r.message, r.enabled) for r in m.list_reminders()] == [("kept", True)]
        assert m._tasks == {rid: timer}
        assert not timer.cancelling()
    finally:
        m.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
async def test_blocked_cancellation_does_not_stop_another_reminder(store):
    said = []
    manager = ReminderManager(_speaker(said), store)
    try:
        await manager.set_reminder("cancel", seconds=3600)
        await manager.set_reminder("keep", seconds=0)
        cancel, keep = manager.list_reminders()
        before = store.read_bytes()
        with store.open("rb"), pytest.raises(ValueError, match="No change was made"):
            manager.cancel_reminder(cancel.reminder_id)
        assert store.read_bytes() == before
        await asyncio.wait_for(manager._tasks[keep.reminder_id], 5)
        assert said == ["keep"]
        assert messages(store) == ["cancel"]
        assert manager.cancel_reminder(cancel.reminder_id)
        assert messages(store) == []
    finally:
        await manager.shutdown()
    replacement = ReminderManager(_speaker(said), store)
    try:
        assert await replacement.restore() == []
        assert said == ["keep"]
    finally:
        await replacement.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
@pytest.mark.parametrize("release", ["normal", "changed", "lost_owner", "shutdown", "expired"])
async def test_reader_blocks_due_claim_until_revalidated(store, monkeypatch, release):
    manager = ReminderManager(store_path=store)
    calls = []

    async def run(*_):
        calls.append(json.loads(store.read_bytes())[0]["running"]["phase"])
        return SimpleNamespace(status="success")

    manager.set_tool_runner(run)
    blocked = asyncio.Event()
    replace = os.replace

    def observe(src, dst):
        try:
            replace(src, dst)
        except PermissionError:
            blocked.set()
            raise

    try:
        task = await action(manager, -1)
        timer = manager._tasks[task.reminder_id]
        original = store.read_bytes()
        monkeypatch.setattr(os, "replace", observe)
        with store.open("rb"):
            await asyncio.wait_for(blocked.wait(), 5)
            assert calls == []
            assert store.read_bytes() == original
        if release == "changed":
            store.write_text("[]")
        elif release == "lost_owner":
            store.with_suffix(".lock").unlink()
        elif release == "shutdown":
            await manager.shutdown()
            assert not store.with_suffix(".lock").exists()
            assert timer.cancelling() or timer.cancelled()
        elif release == "expired":
            monkeypatch.setattr(time, "time", lambda: task.approval["expires_at"] + 1)
        await asyncio.wait_for(timer, 5)
        assert calls == (["executing"] if release == "normal" else [])
        if release in ("normal", "expired"):
            row, = json.loads(store.read_bytes())
            assert row["runs"][-1]["status"] == ("success" if release == "normal" else "expired")
        else:
            with pytest.raises(ValueError, match="closed" if release == "shutdown" else "unavailable"):
                manager.cancel_reminder(task.reminder_id)
            assert store.read_bytes() == (b"[]" if release == "changed" else original)
    finally:
        await manager.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
async def test_persistent_reader_leaves_due_occurrence_unclaimed(store, monkeypatch):
    manager = ReminderManager(store_path=store)
    runner = AsyncMock(return_value=SimpleNamespace(status="success"))
    manager.set_tool_runner(runner)
    attempts = []
    replace = os.replace

    def observe(src, dst):
        attempts.append(dst)
        replace(src, dst)

    try:
        task = await action(manager, -1)
        original = store.read_bytes()
        monkeypatch.setattr(os, "replace", observe)
        with store.open("rb"):
            await asyncio.wait_for(manager._tasks[task.reminder_id], 5)
        assert attempts == [store] * 4
        runner.assert_not_called()
        assert store.read_bytes() == original
        assert manager.cancel_reminder(task.reminder_id)
    finally:
        await manager.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
@pytest.mark.parametrize("boundary", ["completion", "acknowledgement"])
async def test_reader_after_effect_does_not_replay_action_or_speech(store, boundary):
    calls = []
    readers = []

    async def run(*_):
        calls.append("action")
        if boundary == "completion":
            readers.append(store.open("rb"))
        return SimpleNamespace(status="success")

    async def say(_):
        calls.append("speech")
        if boundary == "acknowledgement":
            readers.append(store.open("rb"))
        return Delivery.DELIVERED

    manager = ReminderManager(say, store)
    manager.set_tool_runner(run)
    try:
        task = await action(manager, -1)
        await asyncio.wait_for(manager._tasks[task.reminder_id], 5)
        row, = json.loads(store.read_bytes())
        if boundary == "completion":
            assert row["running"]["phase"] == "executing"
            assert calls == ["action"]
        else:
            notice, = row["scheduler_lifecycle"]["notifications"].values()
            assert notice["state"] == "attempting"
            assert calls == ["action", "speech"]
    finally:
        for reader in readers:
            reader.close()
        await manager.shutdown()

    successor = ReminderManager(say, store)
    successor.set_tool_runner(run)
    try:
        await successor.restore()
        await asyncio.gather(*successor._tasks.values())
        assert calls == ["action", "speech"]
        if boundary == "acknowledgement":
            row, = json.loads(store.read_bytes())
            notice, = row["scheduler_lifecycle"]["notifications"].values()
            assert notice["state"] == "delivery_unknown"
    finally:
        await successor.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
@pytest.mark.parametrize("change", ["released", "replaced"])
async def test_reader_closes_before_replace_error_is_handled(store, monkeypatch, change):
    manager = ReminderManager(store_path=store)
    replace = os.replace
    attempts = []

    def briefly_locked(src, dst):
        attempts.append(dst)
        if len(attempts) == 1:
            try:
                with store.open("rb"):
                    replace(src, dst)
            finally:
                if change == "replaced":
                    other = store.with_name("other.json")
                    other.write_bytes(store.read_bytes())
                    replace(other, store)
        else:
            replace(src, dst)

    try:
        await manager.set_reminder("keep", seconds=3600)
        rid = manager.list_reminders()[0].reminder_id
        monkeypatch.setattr(os, "replace", briefly_locked)
        if change == "released":
            assert manager.cancel_reminder(rid)
            assert attempts == [store, store]
            assert messages(store) == []
        else:
            with pytest.raises(ValueError, match="changed outside"):
                manager.cancel_reminder(rid)
            assert attempts == [store]
            assert messages(store) == ["keep"]
    finally:
        await manager.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
@pytest.mark.parametrize("access", ["denied", "available"])
async def test_access_denied_without_sharing_violation_still_fences_owner(store, monkeypatch, access):
    import pywintypes
    import win32file

    manager = ReminderManager(store_path=store)
    try:
        await manager.set_reminder("keep", seconds=3600)
        before = store.read_bytes()
        rid = manager.list_reminders()[0].reminder_id

        attempts = []

        def denied(src, dst):
            attempts.append(dst)
            raise PermissionError(13, "denied", str(src), 5, str(dst))

        def denied_access(*_):
            raise pywintypes.error(5, "CreateFile", "denied")

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", denied)
            if access == "denied":
                patch.setattr(win32file, "CreateFile", denied_access)
            with pytest.raises(ValueError, match="No change was made"):
                manager.cancel_reminder(rid)
        assert attempts == [store] * (1 if access == "denied" else 2)
        with pytest.raises(ValueError, match="unavailable"):
            manager.cancel_reminder(rid)
        assert store.read_bytes() == before
    finally:
        await manager.shutdown()


@pytest.mark.parametrize("point", ["serialize", "mkstemp", "write", "flush", "fsync", "replace"])
async def test_claim_write_failure_prevents_runner_invocation(store, monkeypatch, point):
    m = ReminderManager(store_path=store)
    runner = AsyncMock(return_value=SimpleNamespace(status="success"))
    m.set_tool_runner(runner)
    try:
        task = await action(m, -1)
        before = store.read_bytes()
        timer = m._tasks[task.reminder_id]
        if point == "serialize":
            real_dumps = json.dumps

            def serialize(value, **kwargs):
                if isinstance(value, list):
                    msg = "synthetic serialization failure"
                    raise TypeError(msg)
                return real_dumps(value, **kwargs)

            monkeypatch.setattr(json, "dumps", serialize)
        elif point == "mkstemp":
            monkeypatch.setattr(secure_file.tempfile, point, fail)
        elif point in {"write", "flush"}:
            original = os.fdopen

            def open_for_failure(fd, mode):
                handle = original(fd, mode)
                setattr(handle, point, fail)
                return handle

            monkeypatch.setattr(secure_file.os, "fdopen", open_for_failure)
        else:
            monkeypatch.setattr(secure_file.os, point, fail)
        await asyncio.wait_for(timer, 5)
        runner.assert_not_called()
        assert store.read_bytes() == before
        assert m.list_reminders()[0].running is None
    finally:
        m.close()


async def test_concurrent_creations_preserve_both_tasks(store):
    m = ReminderManager(store_path=store)
    try:
        await asyncio.gather(*(m.set_reminder(name, seconds=3600) for name in ("first", "second")))
        assert sorted(messages(store)) == ["first", "second"]
    finally:
        m.close()


async def test_failure_after_replace_is_not_reported_as_confirmed(store, monkeypatch):
    m = ReminderManager(store_path=store)
    write = secure_file.secure_write_bytes

    def uncertain(path, data, **kwargs):
        write(path, data, **kwargs)
        fail()

    try:
        monkeypatch.setattr(secure_file, "secure_write_bytes", uncertain)
        reply = await m.set_reminder("uncertain", seconds=0)
        assert "couldn't confirm" in reply
        assert messages(store) == ["uncertain"]
        assert not m._tasks
    finally:
        m.close()


async def test_failed_scheduled_action_has_no_verification_receipt(store, monkeypatch):
    m = ReminderManager(store_path=store)
    target = SimpleNamespace(server="synthetic", name="counter", input_schema={"type": "object"})
    toolbox = SimpleNamespace(available_now=AsyncMock(return_value=[target]))
    tools = TaskTools()
    tools.bind(SimpleNamespace(_reminders=lambda: m, _toolbox=toolbox))
    try:
        monkeypatch.setattr(secure_file, "secure_write_bytes", fail)
        reply, failed, *evidence = await tools.call("schedule_action", {
            "description": "synthetic", "tool": "synthetic__counter", "arguments": {}, "in_minutes": 1,
        })
        assert failed
        assert "couldn't save" in reply
        assert not evidence
        assert not m.list_reminders()
    finally:
        m.close()


async def test_private_execution_cannot_bypass_the_running_record(store):
    m = ReminderManager(store_path=store)
    runner = AsyncMock(return_value=SimpleNamespace(status="success"))
    m.set_tool_runner(runner)
    try:
        task = await action(m)
        with pytest.raises(ValueError, match="unavailable"):
            await m._execute(task)
        runner.assert_not_called()
    finally:
        m.close()


async def test_reentrant_close_during_write_cannot_transfer_ownership(store, monkeypatch):
    m = ReminderManager(store_path=store)
    write = secure_file.secure_write_bytes

    def close_during_save(path, data, **kwargs):
        with pytest.raises(ValueError, match="unavailable"):
            m.close()
        write(path, data, **kwargs)

    try:
        monkeypatch.setattr(secure_file, "secure_write_bytes", close_during_save)
        await m.set_reminder("kept", seconds=3600)
        assert messages(store) == ["kept"]
    finally:
        m.close()


async def test_foreign_thread_cannot_mutate_or_release_active_store(store):
    m = ReminderManager(store_path=store)
    try:
        await m.set_reminder("kept", seconds=3600)
        rid = m.list_reminders()[0].reminder_id
        with pytest.raises(ValueError, match="unavailable"):
            await asyncio.to_thread(m.cancel_reminder, rid)
        with pytest.raises(ValueError, match="unavailable"):
            await asyncio.to_thread(m.close)
        await m.set_reminder("still active", seconds=7200)
        assert messages(store) == ["kept", "still active"]
    finally:
        m.close()


async def test_former_owner_does_not_remove_another_marker(store):
    m = ReminderManager(store_path=store)
    await m.set_reminder("kept", seconds=3600)
    marker = store.with_suffix(".lock")
    marker.write_text(str(os.getppid()))
    try:
        reply = await m.set_reminder("stale", seconds=3600)
        assert "I'll remind" not in reply
        assert messages(store) == ["kept"]
    finally:
        m.close()
    assert marker.read_text() == str(os.getppid())


async def test_failed_completion_preserves_last_durable_running_record(store, monkeypatch):
    m = ReminderManager(store_path=store)
    calls = []

    async def runner(*args):
        calls.append(json.loads(store.read_bytes())[0]["running"])
        monkeypatch.setattr(secure_file, "secure_write_bytes", fail)
        return SimpleNamespace(status="success")

    try:
        m.set_tool_runner(runner)
        task = await action(m, -1)
        await asyncio.wait_for(m._tasks[task.reminder_id], 5)
        assert len(calls) == 1
        assert calls[0]["run_id"]
        assert m.list_reminders()[0].running == calls[0]
        assert json.loads(store.read_bytes())[0]["running"] == calls[0]
    finally:
        m.close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Requires POSIX fork")
async def test_forked_child_cannot_release_parent_lock(store):
    import fcntl

    m = ReminderManager(store_path=store)
    try:
        await m.set_reminder("parent", seconds=3600)
        pid = os.fork()
        if pid == 0:
            try:
                m.close()
                m._save()
            except ValueError:
                os._exit(0)
            except BaseException:
                os._exit(2)
            os._exit(1)
        _, status = await asyncio.to_thread(os.waitpid, pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        with store.with_suffix(".owner.lock").open("r+b") as handle, pytest.raises(BlockingIOError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        await m.set_reminder("still owned", seconds=7200)
        assert messages(store) == ["parent", "still owned"]
    finally:
        m.close()


def _inject_storage_fault(patch, point):
    if point == "serialize":
        real = json.dumps

        def dump(value, **kwargs):
            if isinstance(value, list):
                raise TypeError
            return real(value, **kwargs)

        patch.setattr(json, "dumps", dump)
    elif point == "mkstemp":
        patch.setattr(secure_file.tempfile, point, fail)
    elif point in ("write", "flush"):
        original = os.fdopen

        def broken(fd, mode):
            handle = original(fd, mode)
            setattr(handle, point, fail)
            return handle

        patch.setattr(secure_file.os, "fdopen", broken)
    else:
        patch.setattr(secure_file.os, point, fail)


@pytest.mark.parametrize("point", ["serialize", "mkstemp", "write", "flush", "fsync", "validate", "replace", "after_replace"])
@pytest.mark.parametrize("boundary", [
    "claimed", "dispatch_intent", "executing", "pending", "attempt_reserved", "attempting",
    "ack", "retry_wait", "reconcile",
])
async def test_persistence_fault_at_lifecycle_boundary(store, monkeypatch, boundary, point):
    from Agent_Guru.platform.features.reminders import SchedulerError

    calls = []
    previous = []

    async def runner(*_):
        calls.append("action")
        return SimpleNamespace(status="success")

    async def say(_):
        calls.append("playback")
        return Delivery.RETRYABLE_FAILURE if boundary == "retry_wait" else Delivery.DELIVERED

    manager = ReminderManager(say, store)
    manager.set_tool_runner(runner)
    persist = manager._persist

    def inject(rows, metadata):
        row = next(iter(rows.values()), None)
        phase = "ack"
        if row:
            phase = (row.running or {}).get("phase") or next((n.state for n in row.notices.values()), "")
        if boundary in ("reconcile", phase):
            previous.append(store.read_bytes())
            with monkeypatch.context() as patch:
                if point == "validate":
                    patch.setattr(manager, "_validate_publication", fail)
                elif point == "after_replace":
                    write = secure_file.secure_write_bytes

                    def unconfirmed(*args, **kwargs):
                        write(*args, **kwargs)
                        fail()

                    patch.setattr(secure_file, "secure_write_bytes", unconfirmed)
                else:
                    _inject_storage_fault(patch, point)
                persist(rows, metadata)
        else:
            persist(rows, metadata)

    try:
        if boundary == "reconcile":
            store.write_text(json.dumps([{"reminder_id": "r", "message": "test", "fire_at": time.time() - 1}]))
            monkeypatch.setattr(manager, "_persist", inject)
            with pytest.raises(SchedulerError):
                await manager.restore()
        else:
            task = await action(manager, -1)
            monkeypatch.setattr(manager, "_persist", inject)
            await asyncio.wait_for(manager._tasks[task.reminder_id], 5)
        if point == "after_replace":
            original, = previous
            published = store.read_bytes()
            assert published != original
            with pytest.raises(SchedulerError):
                manager._save()
            assert store.read_bytes() == published
        else:
            assert previous == [store.read_bytes()]
        if boundary in ("claimed", "dispatch_intent", "executing", "reconcile"):
            assert calls == []
        elif boundary in ("ack", "retry_wait"):
            assert calls == ["action", "playback"]
        else:
            assert calls == ["action"]
    finally:
        await manager.shutdown()
    successor = ReminderManager(say, store)
    successor.set_tool_runner(runner)
    try:
        await successor.restore()
        await asyncio.gather(*successor._tasks.values())
        if point == "after_replace":
            assert calls.count("action") == (0 if boundary in ("dispatch_intent", "executing", "reconcile") else 1)
            assert calls.count("playback") == (0 if boundary == "attempting" else 1)
            if boundary in ("ack", "retry_wait", "attempting"):
                rows = json.loads(store.read_bytes())
                if boundary == "ack":
                    assert rows == []
                else:
                    notice, = rows[0]["scheduler_lifecycle"]["notifications"].values()
                    assert notice["state"] == ("retry_wait" if boundary == "retry_wait" else "delivery_unknown")
            return
        assert calls.count("action") == (0 if boundary in ("executing", "reconcile") else 1)
        assert calls.count("playback") == 1
        if boundary in ("ack", "retry_wait"):
            row, = json.loads(store.read_bytes())
            notice, = row["scheduler_lifecycle"]["notifications"].values()
            assert notice["state"] == "delivery_unknown"
    finally:
        await successor.shutdown()


# A fresh process must contend for the same store without inheriting a manager.
_ROOT = Path(__file__).resolve().parents[3]
_OCCURRENCE_PROCESS = """
import asyncio, json, os, sys, time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from Agent_Guru.platform.features.reminders import Delivery, ReminderManager

path = Path(sys.argv[2])
stage = sys.argv[3]
events = path.with_suffix(".events")

def record(event):
    with events.open("a") as log:
        print(event, file=log)
    if stage == event:
        os._exit(23)

class Probe(ReminderManager):
    def _persist(self, rows, metadata):
        super()._persist(rows, metadata)
        if stage == "restart":
            return
        for task in rows.values():
            phase = (task.running or {}).get("phase")
            if stage == phase or any(n.state == stage for n in task.notices.values()):
                os._exit(23)

async def run(*args):
    record("effect")
    return SimpleNamespace(status="success")

async def speak(text):
    record("speech")
    return Delivery.DELIVERED

async def main():
    manager = Probe(speak, path)
    manager.set_tool_runner(run)
    await manager.restore()
    if stage != "restart":
        task = await manager.add_action("synthetic", server="fake", tool="test", arguments={},
            approved_by="owner", approval_expires_at=time.time()+3600, fire_at=time.time()-1,
            every_s=600 if sys.argv[4]=="repeat" else None)
        await manager._tasks[task.reminder_id]
    else:
        for task in manager.list_reminders():
            if task.fire_at <= time.time():
                await manager._tasks[task.reminder_id]
    await manager.shutdown()

asyncio.run(main())
"""


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize(("stage", "effects", "outcome"), [
    ("claimed", 1, "success"), ("dispatch_intent", 0, "unverified"), ("executing", 0, "unverified"),
    ("effect", 1, "unverified"), ("pending", 1, "success"), ("attempt_reserved", 1, "success"),
    ("attempting", 1, "success"), ("speech", 1, "success"),
])
def test_fresh_process_occurrence_recovery(store, stage, effects, outcome, repeat):
    def start(point):
        cmd = [sys.executable, "-IB", "-c", _OCCURRENCE_PROCESS, str(_ROOT), str(store), point,
               "repeat" if repeat else "once", "AG_OWNERSHIP_PROBE"]
        return subprocess.run(cmd, cwd=store.parent, text=True, capture_output=True, timeout=20, check=False)

    stopped = start(stage)
    assert stopped.returncode == 23, stopped.stderr
    original, = json.loads(store.read_bytes())
    key, = original["scheduler_lifecycle"]["notifications"]
    for _ in range(2):
        resumed = start("restart")
        assert resumed.returncode == 0, resumed.stderr
        events = store.with_suffix(".events").read_text().splitlines()
        assert events.count("effect") == effects
        assert events.count("speech") == (0 if stage == "attempting" else 1)
        rows = json.loads(store.read_bytes())
        if repeat or stage in ("attempting", "speech"):
            row, = rows
            run, = row["runs"]
            assert run["status"] == outcome
            assert run["occurrence_id"] == key
            if repeat:
                assert row["fire_at"] == run["scheduled_for"] + 600
                assert row["scheduler_lifecycle"]["occurrence_id"] != key
            else:
                assert row["fired"]
                assert not row["enabled"]
            if stage in ("attempting", "speech"):
                remaining = row["scheduler_lifecycle"]["notifications"]
                assert list(remaining) == [key]
                assert remaining[key]["state"] == "delivery_unknown"
        else:
            assert not rows


_RESTORE_PROCESS = """
import asyncio, json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from Agent_Guru.platform.features.reminders import ReminderManager

class Probe(ReminderManager):
    def _preserve_registry(self, version):
        super()._preserve_registry(version)
        if sys.argv[3] == "evidence":
            os._exit(11)

    def _activate(self, plan, cutoff, now):
        if sys.argv[3] == "commit":
            os._exit(12)
        super()._activate(plan, cutoff, now)

async def main():
    manager = Probe(store_path=Path(sys.argv[2]))
    await manager.restore()
    assert not manager.standby
    print(json.dumps([r.message for r in manager.list_reminders()]))
    manager.close()

asyncio.run(main())
"""


@pytest.mark.parametrize(("checkpoint", "code"), [("evidence", 11), ("commit", 12)])
def test_fresh_process_restart_after_interrupted_restoration(store, checkpoint, code):
    raw = json.dumps([kept_row("kept"), None, kept_row("also kept")]).encode()
    store.write_bytes(raw)

    def start(stage):
        cmd = [sys.executable, "-IB", "-c", _RESTORE_PROCESS, str(_ROOT), str(store), stage, "AG_OWNERSHIP_PROBE"]
        return subprocess.run(cmd, cwd=store.parent, text=True, capture_output=True, timeout=20, check=False)

    stopped = start(checkpoint)
    assert stopped.returncode == code, stopped.stderr
    evidence, = store.parent.glob("*.recovery.*")
    assert evidence.read_bytes() == raw
    if checkpoint == "evidence":
        assert store.read_bytes() == raw
    else:
        assert messages(store) == ["kept", "also kept"]
    restarted = start("restart")
    assert restarted.returncode == 0, restarted.stderr
    assert json.loads(restarted.stdout) == ["kept", "also kept"]
    assert messages(store) == ["kept", "also kept"]
    assert evidence.read_bytes() == raw


async def test_uncertain_restore_commit_does_not_dispatch_and_can_be_retried(store, monkeypatch):
    from Agent_Guru.platform.features.reminders import SchedulerError

    store.write_text(json.dumps([kept_row("future"), {**kept_row("missed"), "fire_at": time.time() - 10}]))
    said = []
    write = secure_file.secure_write_bytes
    manager = ReminderManager(_speaker(said), store)

    def uncertain(path, data, **kwargs):
        write(path, data, **kwargs)
        fail()

    try:
        with monkeypatch.context() as guard:
            guard.setattr(secure_file, "secure_write_bytes", uncertain)
            with pytest.raises(SchedulerError, match="confirm"):
                await manager.restore()
        assert not said
        assert not manager._tasks
        assert messages(store) == ["future", "missed"]
        await manager.restore()
        assert len(said) == 1
        assert messages(store) == ["future"]
    finally:
        manager.close()


async def test_standby_cannot_migrate_or_preserve_invalid_registry(store):
    from Agent_Guru.platform.features.reminders import SchedulerError

    store.with_suffix(".lock").write_text(str(os.getppid()))
    raw = json.dumps([kept_row("ok"), None])
    store.write_text(raw)
    m = ReminderManager(store_path=store)
    try:
        await m.restore()
        assert m.standby
        with pytest.raises(SchedulerError):
            m.list_reminders()
        assert not list(store.parent.glob("*.recovery.*"))
        assert store.read_text() == raw
    finally:
        m.close()



_OWNER = """
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from Agent_Guru.platform.features.reminders import ReminderManager
async def main():
    m = ReminderManager(store_path=Path(sys.argv[2]))
    await m.restore()
    assert not m.standby
    await m.set_reminder('other process', seconds=3600)
    print('ready', flush=True)
    if sys.stdin.readline().strip() == 'exit':
        os._exit(7)
    m.close()
asyncio.run(main())
"""


@pytest.mark.parametrize("end", ["close", "exit"])
async def test_two_processes_contend_then_transfer_ownership(store, end):
    cmd = [sys.executable, "-IB", "-c", _OWNER, str(_ROOT), str(store), "AG_OWNERSHIP_PROBE"]
    m = ReminderManager(store_path=store)
    try:
        with subprocess.Popen(cmd, cwd=store.parent, stdout=subprocess.PIPE, stdin=subprocess.PIPE, text=True) as proc:
            try:
                assert await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), 20) == "ready\n"
                await m.restore()
                assert m.standby
                assert "I'll remind" not in await m.set_reminder("standby", seconds=90)
                assert messages(store) == ["other process"]
            finally:
                await asyncio.to_thread(proc.communicate, end + "\n", timeout=10)
            assert proc.returncode == (7 if end == "exit" else 0)
        await m.restore()
        assert not m.standby
        await m.set_reminder("new owner", seconds=7200)
        assert messages(store) == ["other process", "new owner"]
    finally:
        m.close()
