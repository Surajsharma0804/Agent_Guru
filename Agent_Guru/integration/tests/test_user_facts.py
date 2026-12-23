"""What the owner says about themselves is remembered, whatever the action policy allows.

Facts ("I live in Pune", "my name is Ravi", "remember that my exam is on
Monday") were extracted inside the action stage, from the intent string. Such
sentences are recognized as plain "conversation", which carries no text, so
the extractor read the word "conversation" and stored nothing; and the action
stage runs only when the policy allows the action, which the production policy
(messaging only) never does for a conversation. Found by scripts/turn_eval.py:
told "I live in Pune" in one session, the assistant answered "where do I live"
in the next with "I seriously have no clue where you live".
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import numpy as np
import pytest

from Agent_Guru.integration.orchestrator import ActionStatus, IntegrationOrchestrator, Personality, WakeWordEvent
from Agent_Guru.platform.features import user_memory as user_memory_module
from Agent_Guru.utils import commands


_STORAGE_FAILURE = "synthetic failure"


class Policy:
    def __init__(self, allow):
        self.allow = allow
        self.asked = []

    def evaluate(self, intent):
        self.asked.append(intent)
        return self.allow


@pytest.fixture
def facts(tmp_path, monkeypatch):
    store = user_memory_module.UserMemory(tmp_path / "user_memory.json")
    monkeypatch.setattr(user_memory_module, "_user_memory", store)
    return store


def test_deletion_survives_stale_writes_and_learned_facts(facts, tmp_path):
    path = tmp_path / "user_memory.json"
    facts.set("name", "Sample")
    facts.set("location", "North")
    other = user_memory_module.UserMemory(path)
    assert other.get("location") == "North"
    assert facts.delete("location")
    other.set("age", "30")
    facts.add_learned_facts(["plays piano"], ["private"])
    assert other.get_all() == user_memory_module.UserMemory(path).get_all() == {
        "name": "Sample", "age": "30", "learned_facts": ["plays piano"], "quarantined_facts": ["private"],
    }
    assert "North" not in other.get_summary()
    assert "private" not in other.get_summary()


def test_running_manager_sees_cli_deletion_without_restart(facts, tmp_path, capsys):
    facts.set("name", "Sample")
    running = user_memory_module.UserMemory(tmp_path / "user_memory.json")
    assert running.get("name") == "Sample"
    assert commands.memory(["forget", "name"]) == 0
    assert capsys.readouterr().out.strip() == "Forgotten."
    assert running.get("name") is None
    assert "Sample" not in running.get_summary()
    assert commands.memory(["forget", "name"]) == 0
    assert "Nothing is remembered" in capsys.readouterr().out


def test_concurrent_updates_preserve_all_facts(tmp_path):
    path = tmp_path / "user_memory.json"
    ready = Barrier(6, timeout=10)

    def writer(index):
        store = user_memory_module.UserMemory(path)
        ready.wait()
        store.set(f"item{index}", str(index))
        store.set("hobbies", f"sport{index}")

    with ThreadPoolExecutor(max_workers=6) as workers:
        list(workers.map(writer, range(6)))
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert set(stored.pop("hobbies").split(", ")) == {f"sport{i}" for i in range(6)}
    assert stored == {f"item{i}": str(i) for i in range(6)}


def test_stale_process_cannot_restore_deleted_fact(facts, tmp_path):
    facts.set("location", "North")
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from Agent_Guru.platform.features.user_memory import UserMemory
store = UserMemory(Path("user_memory.json"))
assert store.get("location") == "North"
print("ready", flush=True)
assert input() == "write"
store.set("age", "30")
"""
    root = Path(__file__).resolve().parents[3]
    with subprocess.Popen(
        [sys.executable, "-IB", "-c", script, str(root), "AG_FACT_PROBE"],
        cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            assert facts.delete("location")
            facts.set("name", "Sample")
            child.communicate("write\n", timeout=10)
            assert child.returncode == 0
        finally:
            if child.poll() is None:
                child.kill()
    stored = user_memory_module.UserMemory(tmp_path / "user_memory.json")
    assert stored.get_all() == {"name": "Sample", "age": "30"}


@pytest.mark.parametrize("failure", ["write", "fsync", "replace"])
def test_cli_does_not_confirm_failed_deletion(facts, tmp_path, capsys, monkeypatch, failure):
    facts.set("name", "Sample")
    path = tmp_path / "user_memory.json"
    before = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError(_STORAGE_FAILURE)

    with monkeypatch.context() as patch:
        if failure == "write":
            patch.setattr(user_memory_module, "secure_write_bytes", fail)
        else:
            patch.setattr(os, failure, fail)
        status = commands.memory(["forget", "name"])
    assert status != 0
    output = capsys.readouterr()
    assert "could not" in (output.out + output.err).lower()
    assert "Forgotten" not in output.out
    assert facts.get("name") == "Sample"
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("bad", [b"broken", b"[]", b"\\xff"])
def test_unreadable_facts_are_never_overwritten(facts, tmp_path, bad):
    path = tmp_path / "user_memory.json"
    path.write_bytes(bad)
    with pytest.raises(OSError, match="Invalid saved memory"):
        facts.set("age", "30")
    assert path.read_bytes() == bad


def test_failed_save_does_not_change_eviction_order(facts, monkeypatch):
    monkeypatch.setattr(user_memory_module, "_MAX_CUSTOM_FACTS", 2)
    facts.set("name", "Sample")
    facts.set("one", "first")
    facts.set("two", "second")
    assert facts.get("one") == "first"

    def fail(*args, **kwargs):
        raise OSError(_STORAGE_FAILURE)

    with monkeypatch.context() as patch:
        patch.setattr(user_memory_module, "secure_write_bytes", fail)
        with pytest.raises(OSError, match=_STORAGE_FAILURE):
            facts.set("three", "failed")
    facts.set("four", "fourth")
    assert facts.get_all() == {"name": "Sample", "one": "first", "four": "fourth"}


def test_unavailable_store_cannot_be_reported_as_empty(facts, monkeypatch, capsys):
    facts.set("name", "Sample")

    def unavailable(*args, **kwargs):
        raise PermissionError(_STORAGE_FAILURE)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", unavailable)
        assert commands.memory(["show"]) != 0
        assert commands.memory(["forget", "name"]) != 0
    output = capsys.readouterr()
    assert not output.out
    assert "Could not" in output.err
    assert facts.get("name") == "Sample"


def _orchestrator(allow=False):
    return IntegrationOrchestrator(
        speech_engine=None, vision_engine=None, llm_runtime=None, platform_controller=None,
        agent_orchestrator=None, memory=None, reasoning=None, security=None, policy=Policy(allow),
        avatar=None, deployment=None, gpu_pool=None,
    )


async def _turn(orch, said):
    spoken = []

    async def stt(*a, **k):
        return said, "en"

    async def tts(text, personality):
        spoken.append(text)

    async def silent(*a, **k):
        return None

    orch._stage_stt, orch._stage_tts, orch._play_filler = stt, tts, silent
    result = await orch.run_pipeline(WakeWordEvent(wake_word="Hey Guru", audio=np.zeros(16000, np.float32).tobytes()))
    return result, spoken[0] if spoken else None


async def test_where_the_owner_lives_is_remembered_under_the_production_policy(facts):
    result, spoken = await _turn(_orchestrator(allow=False), "I live in Pune")
    assert facts.get("location") == "Pune"  # nosec B101
    assert spoken == "Pune - cool, I'll keep that in mind."  # nosec B101
    assert result.action_status is ActionStatus.SUCCESS  # nosec B101


async def test_a_name_is_remembered_when_actions_are_allowed_too(facts):
    await _turn(_orchestrator(allow=True), "my name is Ravi")
    assert facts.get("name") == "Ravi"  # nosec B101


async def test_remember_and_forget_work(facts):
    orch = _orchestrator()
    _, spoken = await _turn(orch, "remember that my exam is on Monday")
    assert "my exam is on Monday" in facts.get_all().values()  # nosec B101
    assert spoken == "done, yaad rakh liya - my exam is on Monday"  # nosec B101
    _, spoken = await _turn(orch, "forget that my exam is on Monday")
    assert "my exam is on Monday" not in facts.get_all().values()  # nosec B101
    assert spoken == "done, bhool gaya!"  # nosec B101


async def test_failed_forget_is_spoken_as_a_failure(facts, monkeypatch):
    facts.set("custom_fact_1", "exam on Monday")

    def fail(*args, **kwargs):
        raise OSError(_STORAGE_FAILURE)

    monkeypatch.setattr(user_memory_module, "secure_write_bytes", fail)
    result, spoken = await _turn(_orchestrator(), "forget that exam on Monday")
    assert result.action_status is ActionStatus.FAILED
    assert spoken == "I couldn't update your saved memory. Please try again."
    assert facts.get("custom_fact_1") == "exam on Monday"


async def test_stale_custom_key_cannot_overwrite_another_turn(facts, monkeypatch):
    facts.set("custom_fact_1", "first event")
    monkeypatch.setattr(user_memory_module, "extract_user_fact", lambda _: ("custom_fact_1", "second event"))
    await _turn(_orchestrator(), "remember that second event")
    assert facts.get_all() == {"custom_fact_1": "first event", "custom_fact_2": "second event"}


async def test_a_question_carrying_a_fact_keeps_the_fact_and_is_still_answered(facts):
    # "My name is Suraj, what's the weather?" must not be answered with
    # "Nice to meet you, Suraj!" and nothing else.
    result, _ = await _turn(_orchestrator(allow=True), "my name is Suraj, what's the weather")
    assert facts.get("name") == "Suraj"  # nosec B101
    assert result.action_result != "Nice to meet you, Suraj! I'll remember that."  # nosec B101


async def test_an_unverified_speaker_cannot_change_what_is_remembered(facts):
    orch = _orchestrator()
    orch._verify_speaker = lambda *a, **k: "restricted"
    await _turn(orch, "my name is Mallory")
    assert facts.get_all() == {}  # nosec B101


async def test_a_remembered_fact_reaches_the_next_session(facts):
    await _turn(_orchestrator(), "I live in Pune")
    later = _orchestrator()

    async def no_web(transcript, intent):
        return ""

    later._fetch_web_context = no_web
    request, _ = await later._build_llm_request("where do I live", None, "en", Personality.GURU, "information:question")
    assert "Pune" in request.messages[0].content  # nosec B101


async def test_a_dictated_message_is_sent_not_taken_as_a_fact_about_the_owner(facts):
    sent = []

    class Messaging:
        def send_message(self, *args, **kwargs):
            sent.append(args)
            return type("R", (), {"success": True, "message": "ok", "error": None, "data": {"status": "sent"}})()

    orch = _orchestrator(allow=True)
    orch.platform_controller = Messaging()
    result, _ = await _turn(orch, "send a message to John saying my name is Ravi")
    assert result.intent.startswith("communication:send_message:John")  # nosec B101
    assert facts.get("name") is None  # nosec B101


async def test_fact_acknowledgement_needs_no_second_answer(facts):
    from unittest.mock import AsyncMock

    orch = _orchestrator()
    orch._stage_llm = AsyncMock(return_value="irrelevant answer")
    result, spoken = await _turn(orch, "I live in Pune")
    typed = await orch.run_text_turn("I live in Pune")
    assert result.reply == typed.reply == spoken == "Pune - cool, I'll keep that in mind."
    orch._stage_llm.assert_not_awaited()
