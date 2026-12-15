"""Everyday commands: ask, chat, config, model, memory, tasks, mic, logs, eval, bench.

Most of what the owner did with the assistant had no command: a typed
question needed the voice loop or a script, a setting meant editing
settings.toml by hand and hoping the name was right, and the evaluation
and latency runs were scripts to find. Each command here uses what the
assistant already has:

    ask "question"        one turn through the running assistant (local API)
    chat                  a typed conversation with it
    config [show|set K V|unset K]   settings.toml, checked like the file itself
    model [NAME]          the model in use, or switch it (settings.toml)
    memory [show|forget KEY]        what the assistant remembers about the owner
    tasks                 reminders, checks and actions it has scheduled (read only)
    mic [mute|unmute]     whether it is listening, or stop and start it listening
    logs [--limit N]      the last warnings and errors it logged, on one screen
    eval / bench          scripts/turn_eval.py: scoring, or stage latency

ask and chat talk to the assistant that is running, through its local
API (AGENT_GURU_API), so a typed turn has the same memory, policy and
confirmations as a spoken one.
"""

from __future__ import annotations

import json
import re
import subprocess  # nosec B404 - runs this interpreter on a script in the repository
import sys
from pathlib import Path


def _api(text: str) -> dict:
    import httpx

    from Agent_Guru.integration import local_api

    url = f"http://{local_api.HOST}:{local_api.port()}/v1/turn"
    try:
        response = httpx.post(url, json={"text": text}, headers={"X-API-Key": local_api.owner_key()}, timeout=180)
    except httpx.HTTPError as exc:
        msg = (f"The assistant is not answering on {url} ({type(exc).__name__}). Start it with "
               "AGENT_GURU_API = true in settings.toml.")
        raise SystemExit(msg) from exc
    if response.status_code != 200:
        msg = f"The assistant refused: HTTP {response.status_code} {response.text[:200]}"
        raise SystemExit(msg)
    return response.json()


def _show(answer: dict) -> None:
    # Piped or redirected on Windows, stdout is cp1252, and a reply with an
    # emoji in it (the model writes them) raised UnicodeEncodeError: the
    # owner got a traceback in place of the answer, and a "yes" that had
    # already been acted on looked as if it had failed. What the console
    # cannot show is replaced; the rest of the reply still prints.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="replace")
    print(answer.get("reply") or answer.get("error") or "(no reply)")  # noqa: T201  the command's output
    for source in answer.get("sources") or []:
        print(f"  [{source.get('id', '')}] {source.get('title', '')} {source.get('url', '')}".rstrip())  # noqa: T201
    if answer.get("awaiting_reply"):
        print("(It is waiting for your answer.)")  # noqa: T201


def mic(argv: list[str]) -> int:
    """Mute or unmute the running assistant's microphone, or say which it is.

    It could not be told to stop listening short of quitting, while the
    fallback wake detector started turns on room talk. Muting closes the
    input stream; it lasts until unmuted or until the assistant restarts.
    """
    import httpx

    from Agent_Guru.integration import local_api

    action = (argv[0] if argv else "status").lower()
    if action not in ("status", "mute", "unmute"):
        print("python -m Agent_Guru mic [status|mute|unmute]")  # noqa: T201
        return 2
    url = f"http://{local_api.HOST}:{local_api.port()}/v1/mic"
    headers = {"X-API-Key": local_api.owner_key()}
    try:
        if action == "status":
            response = httpx.get(url, headers=headers, timeout=10)
        else:
            response = httpx.post(url, json={"muted": action == "mute"}, headers=headers, timeout=10)
    except httpx.HTTPError as exc:
        msg = (f"The assistant is not answering on {url} ({type(exc).__name__}). Start it with "
               "AGENT_GURU_API = true in settings.toml.")
        raise SystemExit(msg) from exc
    state = response.json().get("microphone", "unknown")
    print({"muted": "Microphone muted: not listening.", "listening": "Microphone on: listening for the wake word.",
           "none": "Nothing is listening: the assistant runs without a microphone."}.get(state, state))  # noqa: T201
    return 0 if response.status_code == 200 else 1


def ask(argv: list[str]) -> int:
    text = " ".join(argv).strip()
    if not text:
        print('python -m Agent_Guru ask "what is on my calendar tomorrow"')  # noqa: T201
        return 2
    _show(_api(text))
    return 0


def chat(argv: list[str]) -> int:
    print("Typed chat with the assistant. An empty line or Ctrl+C ends it.")  # noqa: T201
    try:
        while True:
            text = input("you> ").strip()
            if not text:
                return 0
            _show(_api(text))
    except (EOFError, KeyboardInterrupt):
        return 0


def _settings_file() -> Path:
    from Agent_Guru.utils.path_utils import app_data_dir

    return app_data_dir("settings.toml")


def _write_setting(key: str, value: str | None) -> str:
    """Set *key* to *value* (TOML text) in settings.toml, or remove it when None; keeps every other line."""
    import shutil

    path = _settings_file()
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    first_table = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines))
    kept = [line for i, line in enumerate(lines) if not (i < first_table and pattern.match(line))]
    if value is not None:
        first_table = next((i for i, line in enumerate(kept) if line.lstrip().startswith("[")), len(kept))
        while first_table > 0 and not kept[first_table - 1].strip():
            first_table -= 1
        kept.insert(first_table, f"{key} = {value}")
    path.write_text("\n".join(kept).rstrip("\n") + "\n", encoding="utf-8")
    return str(path)


def set_setting(key: str, raw: str) -> str:
    """Check *raw* for *key* and write it to settings.toml; ValueError says what is wrong.

    The one way a setting is written: `config set` and the Configuration Studio both use it.
    """
    from Agent_Guru.utils.recipes import _toml_value
    from Agent_Guru.utils.settings import _SECRET, KNOWN_SETTINGS, _as_env_value

    if _SECRET.search(key):
        msg = f"{key} looks like a secret: set it in the environment or .env, not settings.toml."
        raise ValueError(msg)
    if key not in KNOWN_SETTINGS:
        msg = f"{key} is not a setting Agent Guru reads."
        raise ValueError(msg)
    kind = KNOWN_SETTINGS[key]
    value: object = raw
    if kind == "flag":
        value = raw.lower() in {"1", "true", "yes", "on"}
    elif kind in {"seconds", "count"}:
        try:
            value = float(raw) if kind == "seconds" else int(raw)
        except ValueError as exc:
            msg = f"{key} must be a number"
            raise ValueError(msg) from exc
    _as_env_value(key, value)
    return _write_setting(key, _toml_value(value))


def config(argv: list[str]) -> int:
    import os
    import tomllib

    from Agent_Guru.utils.settings import _SECRET, KNOWN_SETTINGS

    action = argv[0] if argv else "show"
    if action == "show":
        path = _settings_file()
        data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        print(f"{path}")  # noqa: T201
        for key in sorted(KNOWN_SETTINGS):
            if key in data or key in os.environ:
                where = "environment" if key in os.environ else "settings.toml"
                print(f"  {key} = {os.environ.get(key, data.get(key))!s}  ({where})")  # noqa: T201
        return 0
    if action in {"set", "unset"} and len(argv) >= 2:
        key = argv[1]
        if action == "unset" and key in KNOWN_SETTINGS:
            print(f"Removed {key} from {_write_setting(key, None)}")  # noqa: T201
            return 0
        try:
            where = set_setting(key, " ".join(argv[2:]))
        except ValueError as exc:
            if key not in KNOWN_SETTINGS and not _SECRET.search(key):
                import difflib

                close = difflib.get_close_matches(key.upper(), list(KNOWN_SETTINGS), n=3, cutoff=0.6)
                print(f"{exc}" + (f" Did you mean: {', '.join(close)}" if close else ""))  # noqa: T201
            else:
                print(exc)  # noqa: T201
            return 1
        print(f"Set {key} in {where}. Restart the assistant to use it.")  # noqa: T201
        return 0
    print("python -m Agent_Guru config [show | set KEY VALUE | unset KEY]")  # noqa: T201
    return 2


def model(argv: list[str]) -> int:
    import os

    if not argv:
        print(f"In use: {os.environ.get('OLLAMA_MODEL', 'gemma4')}")  # noqa: T201
        from Agent_Guru.llm.model_catalog import run as models

        return models([])
    from Agent_Guru.llm.model_catalog import find

    try:
        entry = find(argv[0])
    except OSError as exc:
        print(exc)  # noqa: T201
        return 1
    if entry is None and not argv[0].startswith("engine:"):
        print(f"{argv[0]} is not installed in Ollama. Pull it first: ollama pull {argv[0]}")  # noqa: T201
        return 1
    return config(["set", "OLLAMA_MODEL", argv[0]])


def init(argv: list[str]) -> int:
    """First start on a machine: what is here, which model to use, and what is switched on.

    Writes OLLAMA_MODEL to settings.toml only with --yes and only when no
    model is chosen yet (in settings.toml or the environment): an owner's
    choice, often a measured one, is never replaced by a rule of thumb.
    """
    import os
    import shutil

    from Agent_Guru.llm import model_catalog

    write = "--yes" in argv
    print(f"Settings file: {_settings_file()}")  # noqa: T201
    total, used = model_catalog._gpu_memory_mb()
    print(f"GPU: {total:.0f} MB, {total - used:.0f} MB free" if total else "GPU: no NVIDIA GPU found")  # noqa: T201
    try:
        import psutil

        memory_ = psutil.virtual_memory()
        print(f"RAM: {memory_.total / 2**30:.1f} GB, {memory_.available / 2**30:.1f} GB free")  # noqa: T201
    except ImportError:
        pass
    chosen = os.environ.get("OLLAMA_MODEL", "").strip()
    try:
        entries = model_catalog.installed()
    except OSError as exc:
        print(f"Ollama: not answering ({exc}). Start it, or install it from https://ollama.com")  # noqa: T201
        entries = None
    if entries is not None:
        print(f"Ollama: {len(entries)} models installed")  # noqa: T201
        best, why = model_catalog.recommend(entries)
        if best is None:
            print(f"Model: {why}")  # noqa: T201
        elif chosen:
            print(f"Model: {chosen} is chosen and kept. For this machine the rule of thumb would be {best.name}: {why}.")  # noqa: T201
        elif write:
            print(f"Model: {best.name}, {why}.")  # noqa: T201
            config(["set", "OLLAMA_MODEL", best.name])
        else:
            print(f"Model: {best.name} is recommended: {why}. Run again with --yes to save it.")  # noqa: T201
    print("Optional features:")  # noqa: T201
    if shutil.which("wsl.exe") or shutil.which("wsl"):
        from Agent_Guru.reasoning.tools.skills import wsl_sandbox

        problems = wsl_sandbox.check()
        state = "ready" if not problems else "not ready: " + "; ".join(problems)
        print(f"  code sandbox (AGENT_GURU_CODE_SANDBOX): {state}")  # noqa: T201
    else:
        print("  code sandbox (AGENT_GURU_CODE_SANDBOX): needs WSL")  # noqa: T201
    try:
        import playwright  # noqa: F401

        print("  browser tools (AGENT_GURU_BROWSER_TOOLS): Playwright installed")  # noqa: T201
    except ImportError:
        print("  browser tools (AGENT_GURU_BROWSER_TOOLS): need Playwright (pip install playwright)")  # noqa: T201
    from Agent_Guru.security import vault

    print(f"  credentials kept encrypted (vault): {len(vault.names())}")  # noqa: T201
    print("Next: python -m Agent_Guru doctor checks the microphone, the speaker and a spoken round trip.")  # noqa: T201
    return 0


def memory(argv: list[str]) -> int:
    from Agent_Guru.platform.features.user_memory import get_user_memory

    store = get_user_memory()
    try:
        if argv[:1] == ["forget"] and len(argv) == 2:
            print("Forgotten." if store.delete(argv[1]) else f"Nothing is remembered as {argv[1]}.")  # noqa: T201
            return 0
        facts = store.get_all()
    except OSError:
        print("Could not access or update saved memory. Please try again.", file=sys.stderr)  # noqa: T201
        return 1
    if not facts:
        print("Nothing is remembered about you yet.")  # noqa: T201
    for key, value in facts.items():
        print(f"  {key}: {json.dumps(value, ensure_ascii=False)[:200]}")  # noqa: T201
    return 0


def tasks(argv: list[str]) -> int:
    import datetime as dt

    from Agent_Guru.utils.path_utils import app_data_dir

    path = app_data_dir("reminders.json", create=False)
    items = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    if isinstance(items, dict):
        items = items.get("reminders") or list(items.values())
    items = [item for item in items if not item.get("fired")]
    if not items:
        print("Nothing is scheduled.")  # noqa: T201
        return 0
    for t in items:
        when = dt.datetime.fromtimestamp(float(t.get("fire_at", 0))).strftime("%a %d %b %H:%M") if t.get("fire_at") else "?"
        every = f" every {int(t['every_s']) // 60} min" if t.get("every_s") else ""
        state = "" if t.get("enabled", True) else " (disabled)"
        print(f"  {(t.get('reminder_id') or t.get('id') or '?')[:8]}  {t.get('kind', 'say'):6} {when}{every}{state}  {t.get('message') or t.get('tool', '')}")  # noqa: T201
    print("To cancel one, ask the assistant: \"cancel the task <id>\".")  # noqa: T201
    return 0


def _turn_eval(extra: list[str]) -> int:
    script = Path(__file__).resolve().parents[2] / "scripts" / "turn_eval.py"
    return subprocess.run([sys.executable, str(script), *extra], check=False).returncode  # noqa: S603  # nosec B603


def evaluate(argv: list[str]) -> int:
    return _turn_eval(argv)


def bench(argv: list[str]) -> int:
    return _turn_eval(["--latency", *argv])


#: A warning, error or critical line from the stdlib format ("09:30:01  WARNING   name - ...")
#: or from structlog's ("[warning  ] event ...").
_PROBLEM_LINE = re.compile(r"\b(WARNING|ERROR|CRITICAL)\b|\[(warning|error|critical)\s*\]")
#: How much of the end of each log is read: enough for weeks of warnings, without
#: reading a 100 MB log from the start.
_LOG_TAIL_BYTES = 2 * 1024 * 1024


def _log_files() -> list[Path]:
    from Agent_Guru.core.error_handler import _DEFAULT_LOG_PATH
    from Agent_Guru.utils.path_utils import app_data_dir

    return [app_data_dir("service.log", create=False), _DEFAULT_LOG_PATH]


def _problem_lines(path: Path) -> list[str]:
    with path.open("rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - _LOG_TAIL_BYTES))
        text = f.read().decode("utf-8", errors="replace")
    return [line.rstrip() for line in text.splitlines() if _PROBLEM_LINE.search(line)]


def logs(argv: list[str]) -> int:
    """Print the last warnings and errors from the assistant's logs, oldest first.

    Finding out what went wrong meant knowing that a background run writes
    service.log in the data folder and the error handler writes logs/errors.log,
    then searching them by hand. A run started with `python main.py` logs only
    to its console, which is said here rather than printing nothing.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="python -m Agent_Guru logs")
    parser.add_argument("--limit", type=int, default=20, help="how many lines (default 20)")
    args = parser.parse_args(argv)
    found = [p for p in _log_files() if p.is_file()]
    if not found:
        print("No log file yet. `python -m Agent_Guru service start` writes service.log in the data folder; "  # noqa: T201
              "a run started with `python main.py` logs only to its console.")
        return 0
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="replace")
    for path in found:
        lines = _problem_lines(path)[-max(1, args.limit):]
        print(f"{path} - last {len(lines)} warnings and errors:")  # noqa: T201
        for line in lines:
            print(f"  {line[:220]}")  # noqa: T201
        if not lines:
            print("  none")  # noqa: T201
    return 0
