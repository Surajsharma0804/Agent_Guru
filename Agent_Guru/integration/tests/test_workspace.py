"""The everyday window: the orb follows real events, and a yes stays with the question that asked."""

from __future__ import annotations

import asyncio
import inspect
import threading
from types import SimpleNamespace

import pytest

from Agent_Guru.integration import workspace as ws
from Agent_Guru.integration.events import EventBus
from Agent_Guru.utils.settings import KNOWN_SETTINGS


def orb_after(*events, muted=False):
    orb = ws.Orb(muted)
    for topic, *data in events:
        orb.apply(topic, data[0] if data else {})
    return orb.state


def test_the_orb_moves_through_a_spoken_turn_on_events_alone():
    steps = [("listen.started", "listening"), ("listen.finished", "idle"), ("turn.started", "thinking"),
             ("speech.started", "speaking"), ("speech.finished", "thinking"), ("turn.ended", "idle")]
    seen = []
    orb = ws.Orb()
    for topic, want in steps:
        orb.apply(topic, {})
        seen.append(orb.state)
    assert seen == [want for _, want in steps]  # nosec B101


def test_muted_shows_when_nothing_is_running_and_a_running_turn_still_shows():
    assert orb_after(("mic", {"muted": True})) == "muted"  # nosec B101
    assert orb_after(("mic", {"muted": True}), ("turn.started",)) == "thinking"  # nosec B101
    assert orb_after(("mic", {"muted": True}), ("mic", {"muted": False})) == "idle"  # nosec B101


def test_the_orb_has_no_clock():
    source = inspect.getsource(ws.Orb)
    assert "time." not in source and "sleep" not in source and "Timer" not in source  # nosec B101


def test_every_studio_control_is_a_real_setting():
    assert [i["key"] for i in ws.STUDIO if i["key"] not in KNOWN_SETTINGS] == []  # nosec B101


class FakeOrch:
    def __init__(self):
        self.events = EventBus()
        self.microphone = None
        self.questions = []
        self.ran = []

    def pending_questions(self):
        return list(self.questions)

    async def run_text_turn(self, text, source="typed", *, personality, expected_question):
        self.expected_question = expected_question
        self.personality = personality.value
        self.ran.append((text, source))


@pytest.fixture
def workspace():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    orch = FakeOrch()
    w = ws.Workspace(orch, loop)
    yield w
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def post(w, path, body):
    return w.routes()[("POST", path)](body)


def settle(w):
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), w.loop).result(5)


def test_a_typed_turn_runs_as_this_windows_source(workspace):
    status, _ = post(workspace, "/api/turn", {"text": "hello"})
    settle(workspace)
    assert status == 202 and workspace.orch.ran == [("hello", ws.SOURCE)]  # nosec B101
    assert workspace.orch.expected_question == 0
    assert post(workspace, "/api/turn", {"text": "   "})[0] == 400  # nosec B101
    assert post(workspace, "/api/turn", {"text": "x" * (ws.MAX_TEXT + 1)})[0] == 400  # nosec B101


def test_a_question_asked_by_voice_cannot_be_answered_from_the_window(workspace):
    workspace.orch.questions = [{"source": "voice", "turn": 7, "question": "Delete the file?"}]
    status, body = post(workspace, "/api/answer", {"source": "voice", "turn": 7, "yes": True})
    assert status == 409 and "by voice" in body["error"] and workspace.orch.ran == []  # nosec B101


def test_an_answer_needs_the_exact_turn_that_asked(workspace):
    workspace.orch.questions = [{"source": ws.SOURCE, "turn": 7, "question": "Delete the file?"}]
    workspace.on_event(event("turn.started", source=ws.SOURCE, turn_id=7, personality="maya"))
    assert post(workspace, "/api/answer", {"source": ws.SOURCE, "turn": True, "yes": True})[0] == 400
    assert post(workspace, "/api/answer", {"source": ws.SOURCE, "turn": 6, "yes": True})[0] == 409  # nosec B101
    assert workspace.orch.ran == []  # nosec B101
    assert post(workspace, "/api/answer", {"source": ws.SOURCE, "turn": 7, "yes": False})[0] == 202  # nosec B101
    settle(workspace)
    assert workspace.orch.ran == [("no", ws.SOURCE)]  # nosec B101
    assert workspace.orch.expected_question == 7 and workspace.orch.personality == "maya"


def test_the_window_sees_which_question_is_waiting(workspace):
    workspace.orch.questions = [{"source": "voice", "turn": 3, "question": "Send it?"}]
    assert workspace.state({})[1]["questions"] == workspace.orch.questions  # nosec B101


async def test_queued_answer_cannot_cancel_a_replacement_question():
    orch = _real_orchestrator(None)
    window = ws.Workspace(orch, asyncio.get_running_loop())
    orch._turn_gate = asyncio.Lock()
    await orch._turn_gate.acquire()
    draft = {"app": "test", "contact": "Example", "message": "Hello", "expires": 1e12, "turn": 7}
    orch._message_draft[ws.SOURCE] = draft
    try:
        async with asyncio.timeout(5):
            assert post(window, "/api/answer", {"source": ws.SOURCE, "turn": 7, "yes": False})[0] == 202
            while not orch._turns_waiting:
                await asyncio.sleep(0)
            orch._message_draft[ws.SOURCE] = dict(draft, turn=8, message="A different draft")
            orch._turn_gate.release()
            while not window.turns or window.turns[-1]["status"] == "working":
                await asyncio.sleep(0)
            assert [q["turn"] for q in orch.pending_questions()] == [8]
            assert window.turns[-1]["status"] == "stale"
            assert window.waiting == 0
    finally:
        await orch.events.close()
        orch.close_scheduler()


async def test_a_followup_draft_question_has_its_own_turn():
    orch = _real_orchestrator(None)
    orch._message_draft[ws.SOURCE] = {
        "app": "test", "contact": "Example", "message": "", "turn": 7, "expires": 1e12,
    }
    try:
        result = await orch.run_text_turn("Hello", source=ws.SOURCE)
        assert "Hello" in result.reply
        assert orch.pending_questions()[0]["turn"] == result.turn_id
    finally:
        orch.close_scheduler()


async def test_missing_message_text_is_not_a_yes_no_question():
    orch = _real_orchestrator(None)
    window = ws.Workspace(orch, asyncio.get_running_loop())
    orch._message_draft[ws.SOURCE] = {
        "app": "test", "contact": "Example", "message": "", "turn": 7, "expires": 1e12,
    }
    try:
        assert post(window, "/api/answer", {"source": ws.SOURCE, "turn": 7, "yes": True})[0] == 409
        assert window.state({})[1]["questions"][0]["requires_text"]
    finally:
        await orch.events.close()
        orch.close_scheduler()


async def test_queued_text_cannot_answer_a_question_asked_later():
    orch = _real_orchestrator(None)
    window = ws.Workspace(orch, asyncio.get_running_loop())
    orch._turn_gate = asyncio.Lock()
    await orch._turn_gate.acquire()
    try:
        async with asyncio.timeout(5):
            assert post(window, "/api/turn", {"text": "no"})[0] == 202
            while not orch._turns_waiting:
                await asyncio.sleep(0)
            orch._message_draft[ws.SOURCE] = {
                "app": "test", "contact": "Example", "message": "Hello", "turn": 7, "expires": 1e12,
            }
            orch._turn_gate.release()
            while not window.turns or window.turns[-1]["status"] == "working":
                await asyncio.sleep(0)
            assert [q["turn"] for q in orch.pending_questions()] == [7]
            assert window.turns[-1]["status"] == "stale"
    finally:
        await orch.events.close()
        orch.close_scheduler()


async def test_cancelling_a_waiter_clears_the_queue_in_the_window():
    orch = _real_orchestrator(None)
    window = ws.Workspace(orch, asyncio.get_running_loop())
    orch._turn_gate = asyncio.Lock()
    await orch._turn_gate.acquire()
    waiter = asyncio.create_task(orch.run_text_turn("hello", source=ws.SOURCE))
    try:
        async with asyncio.timeout(5):
            while not window.waiting:
                await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            await asyncio.sleep(0)
            assert window.state({})[1]["waiting"] == 0
    finally:
        orch._turn_gate.release()
        await orch.events.close()
        orch.close_scheduler()


def test_turns_and_the_queue_come_from_events(workspace):
    on = workspace.on_event
    on(SimpleNamespace(topic="turn.started", data={"source": ws.SOURCE, "turn_id": 1}))
    on(SimpleNamespace(topic="turn.queued", data={"source": "voice", "waiting": 1}))
    state = workspace.state({})[1]
    assert state["orb"] == "thinking" and state["waiting"] == 1  # nosec B101
    on(SimpleNamespace(topic="turn.finished", data={"turn_id": 1, "heard": "hi", "said": "hello", "status": "ok",
                                                    "sources": ["https://example.test/a"]}))
    on(SimpleNamespace(topic="turn.ended", data={"turn_id": 1}))
    row = workspace.state({})[1]["turns"][0]
    assert (row["heard"], row["said"], row["sources"]) == ("hi", "hello", ["https://example.test/a"])  # nosec B101
    assert workspace.state({})[1]["orb"] == "idle"  # nosec B101


def test_unchanged_poll_omits_history_but_refreshes_pending_questions(workspace):
    workspace.on_event(event("turn.started", source=ws.SOURCE, turn_id=1, heard="hello"))
    full = workspace.state({})[1]
    cursor = {"since": str(full["seq"])}
    workspace.orch.questions = [{"source": ws.SOURCE, "turn": 1, "question": "Continue?"}]
    fresh = workspace.state(cursor)[1]
    assert "turns" not in fresh and fresh["questions"] == workspace.orch.questions
    workspace.on_event(event("turn.finished", source_turn=1, said="Hi"))
    assert workspace.state(cursor)[1]["turns"][0]["said"] == "Hi"
    assert workspace.state({})[1]["turns"][0]["heard"] == "hello"


PRIVACY_KEYS = ("AGENT_GURU_LEARN_FACTS", "AGENT_GURU_TRACES", "AGENT_GURU_RESEARCH")


@pytest.mark.parametrize("key", PRIVACY_KEYS)
@pytest.mark.parametrize("scenario", [
    (None, None, True), ("false", None, False), ("true", None, True),
    ("true", " OFF ", False), ("false", "Yes", True), (None, "0", False),
    ('"false"', None, True), ("0", None, True), ("false", "invalid", True), ("[", "no", False),
])
def test_workspace_reports_effective_privacy_flags(workspace, tmp_path, monkeypatch, key, scenario):
    saved, override, expected = scenario
    from Agent_Guru.utils import commands

    path = tmp_path / "settings.toml"
    monkeypatch.setattr(commands, "_settings_file", lambda: path)
    monkeypatch.delenv(key, raising=False)
    if saved is not None:
        path.write_text(f"{key} = {saved}\n", encoding="utf-8")
    if override is not None:
        monkeypatch.setenv(key, override)
    status, view = workspace.routes()[("GET", "/api/settings")]({})
    assert status == 200
    control = next(item for item in view["controls"] if item["key"] == key)
    assert control["value"] is expected
    assert control["from_environment"] is (override is not None)


def test_privacy_changes_only_take_effect_after_restart(workspace, tmp_path, monkeypatch):
    from Agent_Guru.utils import commands, settings

    path = tmp_path / "settings.toml"
    monkeypatch.setattr(commands, "_settings_file", lambda: path)
    for key in PRIVACY_KEYS:
        monkeypatch.delenv(key, raising=False)
    path.write_text("AGENT_GURU_TRACES = false\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_GURU_RESEARCH", "off")
    with monkeypatch.context() as startup:
        startup.setattr(settings.os, "environ", dict(settings.os.environ))
        report = settings.apply_settings_file(path)
        active = settings.privacy_flags(applied=report.applied)
        running = ws.Workspace(workspace.orch, workspace.loop, privacy=active)
        for key in PRIVACY_KEYS:
            status, _ = post(running, "/api/setting", {"key": key, "value": key != "AGENT_GURU_LEARN_FACTS"})
            assert status == 200
        controls = running.settings({})[1]["controls"]
        current = {c["key"]: (c["value"], c["from_environment"]) for c in controls if c["key"] in PRIVACY_KEYS}
        assert current == {
            "AGENT_GURU_LEARN_FACTS": (True, False),
            "AGENT_GURU_TRACES": (False, False),
            "AGENT_GURU_RESEARCH": (False, True),
        }
    controls = workspace.settings({})[1]["controls"]
    assert {c["key"]: c["value"] for c in controls if c["key"] in PRIVACY_KEYS} == {
        "AGENT_GURU_LEARN_FACTS": False, "AGENT_GURU_TRACES": True, "AGENT_GURU_RESEARCH": False,
    }


@pytest.mark.parametrize("item", ws.STUDIO, ids=lambda i: i["key"])
def test_each_studio_control_round_trips_through_settings_toml(workspace, tmp_path, monkeypatch, item):
    from Agent_Guru.utils import commands

    monkeypatch.setattr(commands, "_settings_file", lambda: tmp_path / "settings.toml")
    monkeypatch.delenv(item["key"], raising=False)
    value = {"flag": True, "number": 4096, "choice": "cpu"}.get(item["control"], "gemma4:latest")
    status, _ = post(workspace, "/api/setting", {"key": item["key"], "value": value})
    assert status == 200  # nosec B101
    control = next(c for c in workspace.settings({})[1]["controls"] if c["key"] == item["key"])
    assert control["value"] == value  # nosec B101


def test_a_setting_off_the_screen_is_refused(workspace):
    assert post(workspace, "/api/setting", {"key": "AGENT_GURU_MAX_RESTARTS", "value": "1"})[0] == 400  # nosec B101
    assert post(workspace, "/api/setting", {"key": "OLLAMA_MODEL", "value": "x", "path": "y"})[0] == 400  # nosec B101


def test_a_provider_key_goes_in_and_is_never_shown_back(workspace, monkeypatch):
    from Agent_Guru.security import vault

    stored = {}
    monkeypatch.setattr(vault, "put", stored.__setitem__)
    monkeypatch.setattr(vault, "names", lambda: sorted(stored))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    status, body = post(workspace, "/api/credential", {"name": "OPENAI_API_KEY", "value": "sk-private"})
    assert status == 200 and stored == {"OPENAI_API_KEY": "sk-private"} and "sk-private" not in str(body)  # nosec B101
    view = workspace.settings({})[1]
    assert view["credentials"]["OPENAI_API_KEY"] == "set" and "sk-private" not in str(view)  # nosec B101
    assert post(workspace, "/api/credential", {"name": "PATH", "value": "x"})[0] == 400  # nosec B101


def test_a_spoken_yes_does_not_confirm_a_typed_question():
    """On the real orchestrator: the pending call stays with the source that asked."""
    from Agent_Guru.integration.orchestrator import IntegrationOrchestrator
    from Agent_Guru.integration.tool_loop import PendingCall
    from Agent_Guru.policy import PolicyEngine
    from Agent_Guru.policy.defaults import install_default_policies

    class Model:
        async def complete(self, request):
            return SimpleNamespace(content="All right.", finish_reason="stop", tool_calls=[])

    async def main():
        engine = PolicyEngine()
        install_default_policies(engine)
        orch = IntegrationOrchestrator(speech_engine=None, vision_engine=None, llm_runtime=Model(), platform_controller=None,
                                       agent_orchestrator=None, memory=None, reasoning=None, security=None, policy=engine,
                                       avatar=None, deployment=None, gpu_pool=None)

        async def no_web(*a, **k):
            return ""

        orch._fetch_web_context = no_web
        called = []
        loop = SimpleNamespace(resume=lambda *a, **k: called.append(a))
        pending = PendingCall(name="files.delete", server="files", tool="delete", arguments={}, question="Delete notes.txt?")
        orch._tool_pending[ws.SOURCE] = {"pending": pending, "loop": loop, "messages": [], "request": None,
                                         "expires": 1e12, "turn": 1}
        assert orch.pending_questions() == [{"source": ws.SOURCE, "turn": 1, "question": "Delete notes.txt?"}]  # nosec B101
        await orch.run_text_turn("yes", source="voice")
        orch.close_scheduler()
        return orch, called

    orch, called = asyncio.run(main())
    assert ws.SOURCE in orch._tool_pending and called == []  # nosec B101


def test_the_pipeline_publishes_each_turns_start_and_end():
    from Agent_Guru.integration.orchestrator import IntegrationOrchestrator
    from Agent_Guru.policy import PolicyEngine
    from Agent_Guru.policy.defaults import install_default_policies

    # Held until the second turn has queued. Left to run, the first turn sometimes
    # finished before the second arrived, nothing queued, and this failed about
    # one run in six with no fault in the pipeline.
    second_is_waiting = None

    class Model:
        async def complete(self, request):
            await second_is_waiting.wait()
            return SimpleNamespace(content="Fine.", finish_reason="stop", tool_calls=[])

    async def main():
        nonlocal second_is_waiting
        second_is_waiting = asyncio.Event()
        engine = PolicyEngine()
        install_default_policies(engine)
        orch = IntegrationOrchestrator(speech_engine=None, vision_engine=None, llm_runtime=Model(), platform_controller=None,
                                       agent_orchestrator=None, memory=None, reasoning=None, security=None, policy=engine,
                                       avatar=None, deployment=None, gpu_pool=None)

        async def no_web(*a, **k):
            return ""

        orch._fetch_web_context = no_web
        seen = []
        orch.events.subscribe("*", lambda e: seen.append((e.topic, e.data.get("source"))))
        with orch._speaking(), orch._speaking():
            pass
        first = asyncio.create_task(orch.run_text_turn("first", source="a"))
        while orch._turn_gate is None or not orch._turn_gate.locked():
            await asyncio.sleep(0)
        second = asyncio.create_task(orch.run_text_turn("second", source="b"))
        while not orch._turns_waiting:
            await asyncio.sleep(0)
        second_is_waiting.set()
        await asyncio.gather(first, second)
        while [t for t, _ in seen].count("turn.ended") < 2:
            await asyncio.sleep(0)
        orch.close_scheduler()
        return seen

    seen = asyncio.run(main())
    topics = [t for t, _ in seen]
    assert topics[:2] == ["speech.started", "speech.finished"]  # nosec B101  once, however deep
    assert ("turn.queued", "b") in seen and topics.count("turn.started") == 2 and topics.count("turn.ended") == 2  # nosec B101


def event(topic, **data):
    return SimpleNamespace(topic=topic, data=data)


def test_a_turn_is_one_row_when_the_record_has_its_own_id(workspace):
    """In the real window each turn was two rows: one stuck on "Working on it", one with the answer."""
    workspace.on_event(event("turn.started", source=ws.SOURCE, turn_id=7, heard="how are you"))
    assert workspace.turns[0]["heard"] == "how are you" and workspace.turns[0]["status"] == "working"  # nosec B101
    workspace.on_event(event("turn.finished", turn_id="0813e60b", source_turn=7, heard="how are you", said="Fine.", status="success"))
    workspace.on_event(event("turn.ended", source=ws.SOURCE, turn_id=7))
    assert [(t["turn"], t["heard"], t["said"], t["status"]) for t in workspace.turns] == [(7, "how are you", "Fine.", "success")]  # nosec B101


def test_a_turn_that_ends_with_no_record_does_not_stay_working(workspace):
    workspace.on_event(event("turn.started", source=ws.SOURCE, turn_id=3))
    workspace.on_event(event("turn.ended", source=ws.SOURCE, turn_id=3))
    assert workspace.turns[0]["status"] == "no reply"  # nosec B101


@pytest.mark.parametrize(("status", "message"), [("busy", "One moment."), ("starting", "Still starting up.")])
def test_a_message_the_queue_turns_away_is_shown(workspace, status, message):
    """It starts no turn, so no event names it and the message just vanished."""

    async def full(text, source="typed", *, personality, expected_question):
        return SimpleNamespace(error=status, llm_response=message)

    workspace.orch.run_text_turn = full
    assert post(workspace, "/api/turn", {"text": "hello"})[0] == 202  # nosec B101
    for _ in range(200):
        if workspace.turns:
            break
        threading.Event().wait(0.01)
    assert [(t["heard"], t["said"], t["status"]) for t in workspace.turns] == [("hello", message, status)]  # nosec B101


def test_an_install_with_no_audio_library_has_no_microphone_to_mute(workspace):
    workspace.orch.microphone = SimpleNamespace(no_audio_library=True, muted=False, set_muted=lambda m: None)
    assert workspace.state({})[1]["microphone"] == "none"  # nosec B101
    assert post(workspace, "/api/mic", {"muted": True})[0] == 409  # nosec B101


def _real_orchestrator(model):
    from Agent_Guru.integration.orchestrator import IntegrationOrchestrator
    from Agent_Guru.policy import PolicyEngine
    from Agent_Guru.policy.defaults import install_default_policies

    engine = PolicyEngine()
    install_default_policies(engine)
    orch = IntegrationOrchestrator(speech_engine=None, vision_engine=None, llm_runtime=model, platform_controller=SimpleNamespace(),
                                   agent_orchestrator=None, memory=None, reasoning=None, security=None, policy=engine,
                                   avatar=None, deployment=None, gpu_pool=None)

    async def no_web(*a, **k):
        return ""

    orch._fetch_web_context = no_web
    return orch


def test_the_question_that_was_met_with_silence_is_answered_in_its_own_row():
    """The sentence from the real window, through the real pipeline to the row the page draws."""
    asked = []
    started = []

    class Model:
        async def complete(self, request):
            asked.append(request)
            return SimpleNamespace(content="Four.", finish_reason="stop", tool_calls=[])

    async def main():
        orch = _real_orchestrator(Model())
        window = ws.Workspace(orch, asyncio.get_running_loop())
        orch.events.subscribe("turn.started", lambda e: started.append(e.data.get("heard")))
        await orch.run_text_turn("What is two plus two? Answer in one short sentence.", source=ws.SOURCE)
        while not window.turns or window.turns[-1]["status"] == "working":
            await asyncio.sleep(0)
        orch.close_scheduler()
        return list(window.turns)

    rows = asyncio.run(main())
    assert len(asked) == 1  # nosec B101
    # On screen from the start, not only once the model has finished.
    assert started == ["What is two plus two? Answer in one short sentence."]  # nosec B101
    assert [(r["turn"], r["heard"], r["said"]) for r in rows] == [  # nosec B101
        (1, "What is two plus two? Answer in one short sentence.", "Four.")]


async def test_a_typed_question_about_guru_keeps_maya_as_the_speaker():
    from Agent_Guru.integration.orchestrator import Personality

    class Model:
        async def complete(self, request):
            return SimpleNamespace(content="A teacher.", finish_reason="stop", tool_calls=[])

    orch = _real_orchestrator(Model())
    window = ws.Workspace(orch, asyncio.get_running_loop())
    try:
        result = await orch.run_text_turn("What does guru mean?", personality=Personality.MAYA, source=ws.SOURCE)
        await asyncio.sleep(0)
        assert result.personality == Personality.MAYA  # nosec B101
        assert window.state({})[1]["turns"][-1]["personality"] == "maya"  # nosec B101
    finally:
        window.unsubscribe()
        orch.close_scheduler()


async def test_a_local_reply_does_not_inherit_the_last_emotion():
    class Model:
        async def complete(self, request):
            return SimpleNamespace(content="Congratulations!", finish_reason="stop", tool_calls=[])

    orch = _real_orchestrator(Model())
    window = ws.Workspace(orch, asyncio.get_running_loop())
    try:
        await orch.run_text_turn("I'm so happy today!", source=ws.SOURCE)
        await asyncio.sleep(0)
        first = window.state({})[1]
        result = await orch.run_text_turn("What time is it?", source=ws.SOURCE)
        await asyncio.sleep(0)
        assert result.reply.startswith("It's ")  # nosec B101
        assert [m["emotion"] for m in orch._chat_history if m["role"] == "user"] == ["happy", "neutral"]  # nosec B101
        assert first["expression"] == "warm" and window.state({})[1]["expression"] == "neutral"  # nosec B101
        assert "emotion" not in first["turns"][0]  # nosec B101
    finally:
        window.unsubscribe()
        orch.close_scheduler()


def test_workspace_persona_is_validated_and_forwarded(workspace):
    async def reply(text, personality, source, *, expected_question):
        assert expected_question == 0
        workspace.orch.ran.append((text, personality.value, source))

    workspace.orch.run_text_turn = reply
    assert post(workspace, "/api/turn", {"text": "hello", "personality": "other"})[0] == 400  # nosec B101
    assert post(workspace, "/api/turn", {"text": "hello", "personality": "maya"})[0] == 202  # nosec B101
    settle(workspace)
    assert workspace.orch.ran == [("hello", "maya", ws.SOURCE)]  # nosec B101


def test_the_meter_is_silent_outside_command_capture_and_while_muted(workspace):
    workspace.orch.microphone = SimpleNamespace(muted=False, command_level=5)
    level = workspace.routes()[("GET", "/api/level")]
    assert level({}) == (200, {"level": 0})  # nosec B101
    workspace.on_event(event("listen.started", personality="maya"))
    assert level({}) == (200, {"level": 5})  # nosec B101
    assert workspace.state({})[1]["personality"] == "maya"  # nosec B101
    workspace.orch.microphone.muted = True
    assert level({}) == (200, {"level": 0})  # nosec B101
    workspace.on_event(event("listen.finished"))
    workspace.orch.microphone.muted = False
    assert level({}) == (200, {"level": 0})  # nosec B101


def test_a_refused_typed_turn_shows_the_refusal_not_silence():
    """The refusal was worded only for speech, so a typed one recorded and displayed nothing."""

    async def main():
        orch = _real_orchestrator(SimpleNamespace())
        window = ws.Workspace(orch, asyncio.get_running_loop())

        async def nothing_allowed(*a, **k):
            return False

        async def a_command(*a, **k):
            return "system_control:shutdown"

        orch._stage_policy = nothing_allowed
        orch._stage_intent = a_command
        result = await orch.run_text_turn("shut down now", source=ws.SOURCE)
        while not window.turns or window.turns[-1]["status"] == "working":
            await asyncio.sleep(0)
        orch.close_scheduler()
        return result, list(window.turns)

    result, rows = asyncio.run(main())
    assert result.reply == "I can't do that - it isn't allowed in my current settings."  # nosec B101
    assert [r["said"] for r in rows] == [result.reply]  # nosec B101


def test_reminders_work_without_an_audio_library(monkeypatch):
    """An install without voice could not restore or list reminders at all."""
    import builtins

    real = builtins.__import__

    def no_sounddevice(name, *a, **k):
        if name == "sounddevice":
            raise ModuleNotFoundError("No module named 'sounddevice'")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_sounddevice)

    async def main():
        orch = _real_orchestrator(SimpleNamespace())
        orch.speech_engine = SimpleNamespace(tts_engine=object())
        rows = orch._reminders().list_reminders()
        orch.close_scheduler()
        return rows

    assert asyncio.run(main()) == []  # nosec B101


@pytest.fixture
def owner_memory(monkeypatch):
    store = {}
    monkeypatch.setattr("Agent_Guru.platform.features.user_memory.get_user_memory",
                        lambda: SimpleNamespace(get=lambda key, default=None: store.get(key, default), set=store.__setitem__))
    return store


def test_the_owners_name_round_trips(workspace, owner_memory):
    routes = workspace.routes()
    assert routes[("GET", "/api/owner")]({})[1] == {"name": ""}  # nosec B101
    assert post(workspace, "/api/owner", {"name": "  Suraj "})[0] == 200 and owner_memory["name"] == "Suraj"  # nosec B101
    assert routes[("GET", "/api/owner")]({})[1] == {"name": "Suraj"}  # nosec B101


@pytest.mark.parametrize("name", ["", "   ", "x" * 41])
def test_a_name_that_cannot_be_said_is_refused(workspace, owner_memory, name):
    assert post(workspace, "/api/owner", {"name": name})[0] == 400 and owner_memory == {}  # nosec B101


def test_quit_leaves_the_stop_request_the_assistant_watches_for(workspace, monkeypatch):
    from Agent_Guru.utils import service

    asked = []
    monkeypatch.setattr(service, "request_stop", lambda: asked.append(True))
    assert post(workspace, "/api/quit", {})[0] == 200 and asked == [True]  # nosec B101
