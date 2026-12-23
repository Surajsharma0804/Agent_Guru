"""Reminders, timers and scheduled tasks for Agent Guru.

Handles voice commands like:
  "remind me in 10 minutes to take my medicine"
  "set a timer for 5 minutes"
  "remind me at 3pm to call John"

Reminders fire by speaking the reminder text via TTS. Each one is an asyncio
task that sleeps and then speaks; given a store_path, the manager also keeps
the pending ones on disk. They used to live only in memory, so a reminder
was lost if the app stopped before it fired, without a word. A reminder that
came due while the app was off is said on the next start, with how late it
is: dropping it would lose it as silently as before.

The same manager runs two more kinds of scheduled task, kept in the same
store, so there is one scheduler and one file:

- check: calls a read-only tool (through the tool runner the orchestrator
  sets, MCPToolbox.call, so policy, schema and output checks apply) every
  every_s seconds, at least MIN_CHECK_INTERVAL_S apart, and says what it
  found: every time, when the result changed, or when it contains a text.
  What it finds is only spoken; it can never start an action.
- action: calls a tool that changes things, at a time or repeatedly. It
  runs only with an approval the owner gave for exactly that tool and those
  arguments (a fingerprint), from the owner's own turn, that has not
  expired; and the policy is asked again when it runs, so an approval does
  not outlive a change of policy.

Every run is written as running before it starts. A run the app stopped in
the middle of is found on the next start: a check simply runs at its next
time; an action is recorded as unverified and is not run again, since it
may have happened. Missed times never run in a burst: a check missed while
the app was off runs once, an action missed by more than ACTION_GRACE_S is
recorded as missed and not run late. A lock file next to the store keeps a
second copy of the assistant from running the same tasks.

An occurrence and its speech obligation share one registry publication.
Older writers discard this lifecycle and must not write a migrated registry.
"""

from __future__ import annotations

import asyncio
import datetime
import errno
import hashlib
import json
import logging
import math
import os
import re
import sys
import threading
import time
import uuid
import weakref
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields, replace
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

from Agent_Guru.utils.duration import (
    DURATION_PATTERN,
    describe_duration,
    normalize_duration_words,
    parse_duration,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import BinaryIO

logger = logging.getLogger(__name__)


SAY, CHECK, ACTION = "say", "check", "action"
#: Checks run no more often than this.
MIN_CHECK_INTERVAL_S = 300.0
#: Scheduled tasks kept at once, reminders included.
MAX_TASKS = 50
#: An action missed by more than this (the app was off) is not run late.
ACTION_GRACE_S = 600.0
#: Longest one run may take, the tool's own time limit included.
RUN_TIMEOUT_S = 90.0
#: Runs kept in a task's history.
RUNS_KEPT = 10


RETRY_DELAYS = (30, 120, 600)


class Delivery(Enum):
    """Only a positive adapter receipt confirms audio-system completion."""

    DELIVERED = "delivered"
    RETRYABLE_FAILURE = "retryable_failure"
    PERMANENT_FAILURE = "permanent_failure"
    UNKNOWN = "delivery_unknown"


def _occurrence_id(task_id: str, due: float) -> str:
    return hashlib.sha256(f"{task_id}:{float(due).hex()}".encode()).hexdigest()


@dataclass(frozen=True)
class _Notice:
    due: float
    state: str = "reserved"
    text: str = ""
    attempts: int = 0
    attempt_id: str = ""
    retry_at: float | None = None

    def valid(self) -> bool:
        if (not _number(self.due) or not isinstance(self.text, str)
                or type(self.attempts) is not int or not 0 <= self.attempts <= 1 + len(RETRY_DELAYS)):
            return False
        if self.state in ("pending", "reserved"):
            return (not self.attempts and self.attempt_id == "" and self.retry_at is None
                    and bool(self.text) == (self.state == "pending"))
        if not self.text or not self.attempts or not re.fullmatch("[0-9a-f]{32}", self.attempt_id):
            return False
        if self.state == "retry_wait":
            return _number(self.retry_at) and self.attempts <= len(RETRY_DELAYS)
        return self.retry_at is None and (
            self.state in ("attempt_reserved", "attempting", "delivery_unknown", "permanent_failure")
            or (self.state == "exhausted" and self.attempts == 1 + len(RETRY_DELAYS))
        )


@dataclass(frozen=True)
class _Lifecycle:
    occurrence_id: str
    notifications: dict[str, _Notice] = field(default_factory=dict)
    version: int = 1


@dataclass
class Reminder:
    """A single reminder, or a scheduled check or action (see the module docstring)."""

    reminder_id: str
    message: str
    fire_at: float  # Unix timestamp
    created_at: float = field(default_factory=time.time)
    fired: bool = False
    kind: str = SAY
    #: Seconds between runs, for a task that repeats.
    every_s: float | None = None
    server: str | None = None
    tool: str | None = None
    arguments: dict[str, Any] | None = None
    #: For a check: "always", "changed", or "contains:<text>".
    notify_when: str = "always"
    #: For an action: fingerprint, by, approved_at, expires_at.
    approval: dict[str, Any] | None = None
    enabled: bool = True
    #: The run in progress (run_id, started), written before it starts.
    running: dict[str, Any] | None = None
    runs: list[dict[str, Any]] = field(default_factory=list)
    #: Fingerprint of a check's last result, for notify_when="changed".
    last_result: str | None = None
    scheduler_lifecycle: _Lifecycle = field(init=False)

    def __post_init__(self) -> None:
        self.scheduler_lifecycle = _Lifecycle(_occurrence_id(self.reminder_id, self.fire_at))

    @property
    def occurrence(self) -> str:
        return self.scheduler_lifecycle.occurrence_id

    @property
    def notices(self) -> dict[str, _Notice]:
        return self.scheduler_lifecycle.notifications

    def updated(self, *, notices: dict[str, _Notice] | None = None, **changes: Any) -> Reminder:
        task = replace(self, **changes)
        task.scheduler_lifecycle = _Lifecycle(task.occurrence, self.notices if notices is None else notices)
        return task

    def with_notice(self, key: str, notice: _Notice | None) -> Reminder:
        notices = self.notices.copy()
        if notice is None:
            notices.pop(key, None)
        else:
            notices[key] = notice
        return self.updated(notices=notices)

    def load_lifecycle(self, data: dict[str, Any]) -> None:
        # One obligation per task occurrence. Its identity survives history truncation.
        if (not isinstance(data, dict) or set(data) != {"version", "occurrence_id", "notifications"}
                or type(data["version"]) is not int or data["version"] != 1
                or data["occurrence_id"] != self.occurrence or not isinstance(data["notifications"], dict)):
            raise ValueError
        for key, raw in data["notifications"].items():
            if not isinstance(raw, dict) or set(raw) != {f.name for f in fields(_Notice)}:
                raise ValueError
            notice = _Notice(**raw)
            if not notice.valid() or key != _occurrence_id(self.reminder_id, notice.due):
                raise ValueError
            if notice.state == "reserved":
                if not self.running or key != self.occurrence:
                    raise ValueError
            elif self.kind == SAY or self.fired:
                if notice.due > self.fire_at or (self.kind == SAY and key != self.occurrence):
                    raise ValueError
            elif notice.due >= self.fire_at:
                raise ValueError
            self.notices[key] = notice
        if self.fired and (self.enabled or self.running or not self.notices):
            raise ValueError
        if self.running is not None:
            run = self.running
            if (not self.enabled or run.get("occurrence_id") != self.occurrence
                    or run.get("phase") not in ("claimed", "dispatch_intent", "executing")
                    or not re.fullmatch("[0-9a-f]{32}", run["run_id"])
                    or self.occurrence not in self.notices
                    or self.notices[self.occurrence].state != "reserved"):
                raise ValueError
            if (("intent_at" in run) != (run["phase"] != "claimed")
                    or ("entered_at" in run) != (run["phase"] == "executing")
                    or "ended" in run or "status" in run):
                raise ValueError
            if run["phase"] != "claimed" and not _number(run.get("intent_at")):
                raise ValueError
            if run["phase"] == "executing" and not _number(run.get("entered_at")):
                raise ValueError
        if not self.fired and any(
            run.get("occurrence_id") == self.occurrence
            or ("scheduled_for" in run and (not _number(run["scheduled_for"]) or run["scheduled_for"] >= self.fire_at))
            for run in self.runs
        ):
            raise ValueError


def action_fingerprint(server: str | None, tool: str | None, arguments: dict[str, Any] | None) -> str:
    """What an approval is bound to: exactly this tool with exactly these arguments."""
    blob = json.dumps({"server": server, "tool": tool, "arguments": arguments or {}}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class SchedulerError(ValueError):
    """A scheduling request that could not be committed safely."""


class _RegistryBusy(SchedulerError):
    """A Windows reader blocked replacement of the unchanged registry."""


class _ReplaceAccess(Enum):
    BUSY = auto()
    AVAILABLE = auto()


def _replacement_access(exc: OSError, temporary: Path, store: Path) -> _ReplaceAccess | None:
    if sys.platform != "win32" or exc.filename != str(temporary) or exc.filename2 != str(store):
        return None
    if exc.winerror == 32:  # ERROR_SHARING_VIOLATION
        return _ReplaceAccess.BUSY
    if exc.winerror != 5:  # ERROR_ACCESS_DENIED
        return None

    # Access denied alone does not establish contention. Probe the right needed
    # to replace the destination without deleting it or changing its ACL.
    try:
        import pywintypes
        import win32con
        import win32file  # type: ignore[import-untyped]
    except ImportError:
        return None
    share = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE
    try:
        if win32file.GetFileAttributes(str(store)) & win32con.FILE_ATTRIBUTE_READONLY:
            return None
        handle = win32file.CreateFile(str(store), win32con.DELETE, share, None, win32con.OPEN_EXISTING, 0, None)
    except pywintypes.error as error:
        return _ReplaceAccess.BUSY if error.winerror == 32 else None
    handle.Close()
    return _ReplaceAccess.AVAILABLE


class _Phase(Enum):
    NEW = auto()
    STANDBY = auto()
    LOADING = auto()
    VALIDATING = auto()
    RECONCILING = auto()
    PRESERVING = auto()
    COMMITTING = auto()
    ACTIVATING = auto()
    READY = auto()
    FAILED = auto()
    CLOSED = auto()


@dataclass
class _Restoration:
    rows: dict[str, Reminder] = field(default_factory=dict)
    metadata: dict[str, dict[str, Any]] = field(default_factory=dict)
    rejected: int = 0
    accepted: int = 0
    preserve_legacy: bool = False
    audits: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def space_overdue_retries(self, now: float) -> None:
        # Persist the catch-up order so a second restart cannot replay the backlog at once.
        overdue = [(notice.retry_at, task, key) for task in self.rows.values()
                   for key, notice in task.notices.items()
                   if notice.retry_at is not None and notice.retry_at <= now]
        overdue.sort(key=lambda item: item[0])
        for index, (_, task, key) in enumerate(overdue[1:], start=1):
            task.notices[key] = replace(task.notices[key], retry_at=now + index * RETRY_DELAYS[0])


@dataclass
class _Dispatch:
    manager: ReminderManager
    task: Reminder
    owner: _StoreLock | None
    worker: asyncio.Task[Any]
    used: bool = False
    problem: str | None = None

    def __call__(self, server: str, tool: str, arguments: dict[str, Any], *, read_only: bool) -> bool:
        if self.used or self.worker.done() or self.worker.cancelling():
            raise SchedulerError(_UNAVAILABLE)
        self.used = True
        current = self.manager._current_run(self.task)
        # Other tasks may have committed while policy was pending. Bind to the
        # latest confirmed snapshot only if this exact intent is still present.
        if (self.manager._owner is not self.owner or not current.running
                or current.running["phase"] != "dispatch_intent" or current.running != self.task.running):
            raise SchedulerError(_UNAVAILABLE)
        if (server, tool) != (self.task.server, self.task.tool) or (
            action_fingerprint(server, tool, arguments) != action_fingerprint(server, tool, self.task.arguments)
        ):
            raise SchedulerError(_UNAVAILABLE)
        if current.kind == CHECK and not read_only:
            self.problem = "the tool is no longer read-only"
            return False
        if current.kind == ACTION:
            self.problem = self.manager._approval_problem(current)
            if self.problem:
                return False
        entered = current.updated(running={**current.running, "phase": "executing", "entered_at": time.time()})
        self.manager._commit_task(entered)
        # Even a synchronous fsync can cross the approval deadline.
        self.manager._current_run(self.task)
        if current.kind == ACTION:
            self.problem = self.manager._approval_problem(entered)
        if self.problem:
            return False
        # A local provider may delegate to a thread. Its task must survive
        # cancellation of the caller until the submitted operation finishes.
        provider = asyncio.current_task()
        if provider is not None and provider is not self.worker:
            self.manager._track(provider)
        return True


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # Ambiguous keys, especially inside an approval, cannot be resolved by order.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _number(value: object) -> bool:
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def _next_occurrence(due: float, interval: float, now: float) -> float:
    """Skip missed intervals without iterating across the entire outage."""
    steps = max(1, math.floor((now - due) / interval) + 1)
    future = due + steps * interval
    if future <= now:
        future += interval
    if not math.isfinite(future) or future <= max(now, due):
        raise ValueError
    return future


@dataclass(frozen=True)
class _RegistryVersion:
    """Keep file identity as well as bytes to detect a same-content replacement."""

    device: int
    inode: int
    modified_ns: int
    data: bytes = field(repr=False)

    @classmethod
    def from_stat(cls, info: os.stat_result, data: bytes) -> _RegistryVersion:
        return cls(info.st_dev, info.st_ino, info.st_mtime_ns, data)


_STANDBY = "Another Agent Guru instance may own this schedule. Please use the active instance."
_UNAVAILABLE = "The scheduler is unavailable. Check your scheduled tasks before trying again."
_owners: dict[Path, _StoreLock] = {}
_owners_guard = threading.RLock()


def _before_fork() -> None:
    _owners_guard.acquire()


def _after_fork_parent() -> None:
    _owners_guard.release()


def _after_fork() -> None:
    # The child has a reference to the parent's flock. LOCK_UN would release it for both.
    global _owners_guard
    _owners_guard = threading.RLock()
    for owner in _owners.values():
        owner.handle.close()
    _owners.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork,
        after_in_parent=_after_fork_parent,
        after_in_child=_after_fork,
    )


class _StoreLock:
    """One non-transferable ownership generation for a canonical reminder store."""

    def __init__(self, store: Path) -> None:
        self.path = store.with_suffix(".owner.lock")
        self.marker = store.with_suffix(".lock")
        self.pid = os.getpid()
        self.handle: BinaryIO
        self.marker_stat: os.stat_result

    def _lock_file(self) -> bool:
        # Never unlink this file. Replacing it lets two processes lock different files.
        try:
            if sys.platform == "win32":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise
        return True

    def _claim_marker(self) -> bool:
        import psutil

        # Older schedulers only understand a numeric PID. Even our own PID could
        # be a different manager or a reused PID, so reclaim only a proven dead one.
        try:
            previous = self.marker.read_bytes().strip()
        except FileNotFoundError:
            pass
        else:
            if not previous.isdigit() or len(previous) > 10:
                return False
            pid = int(previous)
            if not 0 < pid <= 0xFFFFFFFF or psutil.pid_exists(pid):
                return False
            self.marker.unlink()
        with self.marker.open("xb") as marker:
            marker.write(str(self.pid).encode("ascii"))
            marker.flush()
            self.marker_stat = os.fstat(marker.fileno())
        return True

    def acquire(self) -> bool:
        with _owners_guard:
            if self.path in _owners:
                return False
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.handle = self.path.open("a+b", buffering=0)
            try:
                if not self._lock_file() or not self._claim_marker():
                    return False
                _owners[self.path] = self
                return True
            finally:
                if _owners.get(self.path) is not self:
                    self.handle.close()

    def valid(self) -> bool:
        if self.pid != os.getpid() or _owners.get(self.path) is not self or self.handle.closed:
            return False
        return (
            os.path.samestat(self.path.stat(), os.fstat(self.handle.fileno()))
            and os.path.samestat(self.marker.stat(), self.marker_stat)
            and self.marker.read_bytes().strip() == str(self.pid).encode("ascii")
        )

    def close(self) -> None:
        if self.pid != os.getpid():
            return
        with _owners_guard:
            if _owners.get(self.path) is not self:
                return
            try:
                if self.valid():
                    self.marker.unlink()
            except OSError:
                logger.warning("Could not release the scheduler PID marker")
            finally:
                self.handle.close()
                del _owners[self.path]


class ReminderManager:
    """Manages voice-set reminders and timers.

    Usage:
        mgr = ReminderManager(speak_callback=speak_fn)
        await mgr.set_reminder("take medicine", minutes=10)
        await mgr.set_reminder("call John", at_time="3pm")
    """

    def __init__(self, speak_callback: Callable[[str], Any] | None = None, store_path: Path | None = None) -> None:
        self._reminders: dict[str, Reminder] = {}
        self._tasks: dict[str, asyncio.Task] = {}  # type: ignore[type-arg]
        self._speak = speak_callback
        self._store_path = store_path.resolve() if store_path is not None else None
        self._owner: _StoreLock | None = None
        self._pid = os.getpid()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.get_ident()
        self._closed = False
        self._faulted = False
        self._writing = False
        self._snapshot: _RegistryVersion | None = None
        self._phase = _Phase.NEW if store_path is not None else _Phase.READY
        self._restoration: asyncio.Task[list[str]] | None = None
        self._metadata: dict[str, dict[str, Any]] = {}
        self._tool_runner: Callable[..., Any] | None = None
        self._audit: Callable[[str, str, dict[str, Any]], None] | None = None
        self._running: set[str] = set()
        self._guarded_runner = False
        self._deliveries: dict[tuple[str, str], asyncio.Task[str | None]] = {}
        self._speech_lock = asyncio.Lock()
        self._workers: set[asyncio.Future[Any]] = set()
        #: Another copy of the assistant holds this store: run nothing.
        self.standby = False

    def set_tool_runner(self, runner: Callable[..., Any], *, guarded: bool = False) -> None:
        """How checks and actions call tools: async runner(server, tool, arguments) -> a ToolCallResult."""
        self._tool_runner = runner
        self._guarded_runner = guarded

    def set_audit(self, audit: Callable[[str, str, dict[str, Any]], None]) -> None:
        """Where each run is recorded: audit(task_id, status, details)."""
        self._audit = audit

    def _check_loop(self) -> None:
        if self._closed:
            msg = "This scheduler is closed."
            raise SchedulerError(msg)
        if self._pid != os.getpid() or self._faulted:
            raise SchedulerError(_UNAVAILABLE)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise SchedulerError(_UNAVAILABLE) from exc
        if self._loop is not None and self._loop is not loop:
            raise SchedulerError(_UNAVAILABLE)
        self._thread = threading.get_ident()
        self._loop = loop

    def _take_lock(self, *, creating: bool = False) -> bool:
        self._check_loop()
        if self._store_path is None or self._owner is not None:
            return True
        owner = _StoreLock(self._store_path)
        try:
            self.standby = not owner.acquire()
        except (OSError, OverflowError) as exc:
            self._faulted = True
            raise SchedulerError(_UNAVAILABLE) from exc
        if self.standby:
            return False
        try:
            snapshot = self._read_store()
            if creating and snapshot is not None:
                raise SchedulerError(_UNAVAILABLE)
        except SchedulerError:
            owner.close()
            raise
        self._snapshot = snapshot
        self._owner = owner
        weakref.finalize(self, owner.close)
        return True

    def _require_owner(self) -> None:
        self._check_loop()
        if self.standby:
            raise SchedulerError(_STANDBY)
        if self._store_path is None:
            return
        if self._owner is None:
            raise SchedulerError(_UNAVAILABLE)
        try:
            if self._owner.valid():
                return
        except OSError:
            pass
        self._faulted = True
        raise SchedulerError(_UNAVAILABLE)

    def _require_ready(self) -> None:
        self._require_owner()
        if self._phase != _Phase.READY:
            raise SchedulerError(_UNAVAILABLE)

    def _require_mutation(self) -> None:
        if self._phase == _Phase.NEW and self._restoration is None and not self.standby:
            # Only a confirmed absent registry can bypass explicit restoration.
            self._phase = _Phase.READY if self._take_lock(creating=True) else _Phase.STANDBY
        self._require_ready()

    def close(self) -> None:
        """Permanently fence callbacks before handing the store to another owner."""
        if self._closed or self._pid != os.getpid():
            return
        if self._loop is not None and self._loop.is_running() and threading.get_ident() != self._thread:
            raise SchedulerError(_UNAVAILABLE)
        if self._writing:
            raise SchedulerError(_UNAVAILABLE)
        self._closed = True
        self._phase = _Phase.CLOSED
        for task in self._tasks.values():
            task.cancel()
        self._tasks.clear()
        for delivery in self._deliveries.values():
            delivery.cancel()
        self._release_if_idle()

    def _release_if_idle(self) -> None:
        if self._closed and self._owner is not None and not self._workers:
            self._owner.close()

    def _track(self, worker: asyncio.Future[Any]) -> None:
        self._workers.add(worker)

        def done(future: asyncio.Future[Any]) -> None:
            self._workers.discard(future)
            if not future.cancelled():
                future.exception()
            self._release_if_idle()

        worker.add_done_callback(done)

    async def shutdown(self) -> None:
        """Close admission immediately. Cancellation of this waiter cannot release the lock."""
        self.close()
        while self._workers:
            await asyncio.wait(self._workers.copy())
        self._release_if_idle()

    def playback_allowed(self) -> bool:
        """Read-only worker check after synthesis and waiting for the audio lock."""
        if self._closed or self._faulted or self._phase != _Phase.READY or self._pid != os.getpid():
            return False
        if self._store_path is None:
            return True
        owner = self._owner
        try:
            with self._store_path.open("rb") as source:
                data = source.read()
                version = _RegistryVersion.from_stat(os.fstat(source.fileno()), data)
            return bool(owner and owner.valid() and version == self._snapshot and not self._closed)
        except OSError:
            return False

    def set_speak_callback(self, callback: Callable[[str], Any]) -> None:
        """Set the TTS callback used to speak reminders."""
        self._speak = callback

    async def set_reminder(
        self,
        message: str,
        minutes: float | None = None,
        seconds: float | None = None,
        at_time: str | None = None,
    ) -> str:
        """Set a reminder.

        Args:
            message: What to say when the reminder fires.
            minutes: Fire in this many minutes from now.
            seconds: Fire in this many seconds from now.
            at_time: Fire at a specific time string like "3pm", "15:30".

        Returns:
            Confirmation message for TTS.

        """
        # Unique across runs: a counter restarted at reminder_1 every start
        # and would clash with the reminders kept from the last one.
        rid = f"reminder_{uuid.uuid4().hex[:12]}"

        if seconds is not None:
            delay = seconds
        elif minutes is not None:
            delay = minutes * 60
        elif at_time is not None:
            delay = self._parse_time_to_delay(at_time)
            if delay is None:
                return f"Sorry, I couldn't understand the time '{at_time}'."
        else:
            return "Please specify when to remind you."

        if self._at_capacity():
            return f"Sorry, I can only keep {MAX_TASKS} reminders and tasks at once."
        fire_at = time.time() + delay
        reminder = Reminder(reminder_id=rid, message=message, fire_at=fire_at)
        try:
            self._add(reminder)
        except SchedulerError as exc:
            return str(exc)

        # Human-readable confirmation. A duration is said exactly ("1 minute
        # 30 seconds"); it used to be cut to whole minutes, so a 90-second
        # timer was confirmed as "1 minute".
        if at_time is None:
            time_str = describe_duration(delay)
        elif delay < 60:
            time_str = f"{int(delay)} seconds"
        elif delay < 3600:
            mins = int(delay / 60)
            time_str = f"{mins} minute{'s' if mins != 1 else ''}"
        else:
            hours = delay / 3600
            time_str = f"{hours:.1f} hours"

        logger.info("Reminder set: '%s' in %s (id=%s)", message, time_str, rid)
        return f"I'll remind you in {time_str}."

    async def set_timer(self, minutes: float) -> str:
        """Set a simple countdown timer."""
        return await self.set_reminder(
            f"Your {int(minutes)}-minute timer is done.",
            minutes=minutes,
        )

    def cancel_reminder(self, reminder_id: str) -> bool:
        """Cancel a pending reminder or scheduled task, also one between runs or switched off."""
        self._require_mutation()
        current = self._reminders.get(reminder_id)
        if current is None or current.fired or (current.kind == SAY and current.notices):
            return False
        retired = self._stop_occurrence(current, retire=True)
        self._commit_task(retired)
        self._queue_pending(retired)
        task = self._tasks.pop(reminder_id, None)
        if task and not task.done():
            task.cancel()
        self._record(reminder_id, "cancelled", {})
        return True

    def list_reminders(self) -> list[Reminder]:
        """Return all pending (not yet fired) reminders and scheduled tasks."""
        if self.standby:
            return self._standby_reminders()
        if self._phase != _Phase.READY and (self._phase != _Phase.NEW or self._restoration is not None):
            raise SchedulerError(_UNAVAILABLE)
        return [deepcopy(r) for r in self._reminders.values() if not r.fired]

    def _standby_reminders(self) -> list[Reminder]:
        """Read a detached view without loading tasks into the standby manager."""
        if self._store_path is None or self._closed or self._pid != os.getpid():
            raise SchedulerError(_UNAVAILABLE)
        try:
            plan = self._decode_registry(self._store_path.read_bytes(), time.time())
            if plan.rejected:
                raise SchedulerError(_UNAVAILABLE)
            return [r for r in plan.rows.values() if not r.fired]
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            raise SchedulerError(_UNAVAILABLE) from None

    @staticmethod
    def _valid_record(task: Reminder, now: float) -> bool:
        if not _number(task.fire_at) or not _number(task.created_at):
            return False
        datetime.datetime.fromtimestamp(task.fire_at)  # Same conversion as the task tool.
        if not (
            isinstance(task.reminder_id, str) and bool(task.reminder_id.strip())
            and isinstance(task.message, str)
            and task.kind in (SAY, ACTION, CHECK)
            and isinstance(task.enabled, bool) and isinstance(task.fired, bool)
            and (task.arguments is None or isinstance(task.arguments, dict))
            and all(value is None or isinstance(value, str) for value in (task.server, task.tool))
            and (task.last_result is None or isinstance(task.last_result, str))
            and isinstance(task.runs, list)
            and all(isinstance(run, dict) and isinstance(run.get("status"), str)
                    and all(key not in run or _number(run[key]) for key in ("started", "ended"))
                    for run in task.runs)
        ):
            return False
        if task.kind == SAY:
            return all(v is None for v in (task.server, task.tool, task.arguments, task.approval,
                                           task.running, task.every_s))
        if not task.server or not task.server.strip() or not task.tool or not task.tool.strip():
            return False
        if task.every_s is not None:
            if not _number(task.every_s) or task.every_s <= 0:
                return False
            datetime.datetime.fromtimestamp(_next_occurrence(task.fire_at, task.every_s, now))
            if max(task.fire_at, now) + task.every_s <= max(task.fire_at, now):
                return False
        if task.running is not None:
            run = task.running
            if not (isinstance(run, dict) and isinstance(run.get("run_id"), str)
                    and run["run_id"] and _number(run.get("started"))):
                return False
        if task.kind == CHECK:
            mode = task.notify_when
            return (task.every_s is not None and task.approval is None and isinstance(mode, str)
                    and (mode in {"always", "changed", "met"} or mode.startswith("contains:")))
        approval = task.approval
        return (isinstance(approval, dict) and isinstance(approval.get("by"), str)
                and isinstance(approval.get("fingerprint"), str)
                and _number(approval.get("expires_at"))
                and ("approved_at" not in approval or _number(approval["approved_at"])))

    @classmethod
    def _decode_registry(cls, data: bytes, now: float) -> _Restoration:
        rows = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(rows, list):
            raise ValueError
        ids = Counter(row["reminder_id"] for row in rows
                      if isinstance(row, dict) and isinstance(row.get("reminder_id"), str))
        known = {f.name for f in fields(Reminder)}
        plan = _Restoration()
        for row in rows:
            try:
                if not isinstance(row, dict) or ids[row["reminder_id"]] != 1:
                    raise ValueError
                json.dumps(row, allow_nan=False)
                values = {k: v for k, v in row.items() if k in known and k != "scheduler_lifecycle"}
                values.setdefault("created_at", values["fire_at"])
                task = Reminder(**values)
                if not cls._valid_record(task, now):
                    raise ValueError
                if "scheduler_lifecycle" in row:
                    task.load_lifecycle(row["scheduler_lifecycle"])
                elif task.running:
                    # Retain the source even if delivery later retires the only copy of the run.
                    if task.kind == ACTION:
                        plan.preserve_legacy = True
                    task.running = {"run_id": task.running["run_id"], "started": task.running["started"]}
                elif (task.kind == ACTION and task.runs and not task.fired
                      and any(not task.every_s or run.get("ended", math.inf) >= task.fire_at for run in task.runs)):
                    # Legacy history did not atomically advance the due time.
                    plan.preserve_legacy = True
                    task.running = {"run_id": uuid.uuid4().hex, "started": task.fire_at}
            except (KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError):
                plan.rejected += 1
                continue
            plan.accepted += 1
            if not task.fired or task.notices:
                plan.rows[task.reminder_id] = task
                # Extensions survive serialization but are never scheduler inputs.
                if extra := {k: v for k, v in row.items() if k not in known}:
                    plan.metadata[task.reminder_id] = extra
        return plan

    def set_enabled(self, task_id: str, enabled: bool) -> bool:
        """Switch a scheduled task off (it keeps its place, nothing runs) or back on."""
        self._require_mutation()
        task = self._reminders.get(task_id)
        if task is None or task.fired or (task.kind == SAY and task.notices):
            return False
        if enabled and task.kind == ACTION and task.every_s and self._approval_problem(task):
            return False
        if task.enabled == enabled:
            return True
        task = task.updated(enabled=True) if enabled else self._stop_occurrence(task, retire=False)
        self._commit_task(task)
        self._queue_pending(task)
        running = self._tasks.pop(task_id, None)
        if running is not None:
            running.cancel()
        if enabled:
            self._schedule(task, time.time())
        return True

    async def add_check(
        self, message: str, *, server: str, tool: str, arguments: dict[str, Any], every_s: float,
        notify_when: str = "always", first_in_s: float = 0.0,
    ) -> Reminder:
        """Schedule a check (see the module docstring); raises ValueError naming what is wrong."""
        if every_s < MIN_CHECK_INTERVAL_S:
            msg = f"a check runs at most every {int(MIN_CHECK_INTERVAL_S // 60)} minutes"
            raise ValueError(msg)
        if not (notify_when in {"always", "changed", "met"} or notify_when.startswith("contains:")):
            msg = "notify_when is always, changed, met, or contains:<text>"
            raise ValueError(msg)
        return self._add(Reminder(
            reminder_id=f"check_{uuid.uuid4().hex[:12]}", message=message, fire_at=time.time() + first_in_s,
            kind=CHECK, every_s=every_s, server=server, tool=tool, arguments=dict(arguments), notify_when=notify_when,
        ))

    async def add_action(
        self, message: str, *, server: str, tool: str, arguments: dict[str, Any], fire_at: float,
        approved_by: str, approval_expires_at: float, every_s: float | None = None,
    ) -> Reminder:
        """Schedule an action with the owner's approval of exactly it (see the module docstring)."""
        if approved_by != "owner":
            msg = "only the owner can approve a scheduled action"
            raise ValueError(msg)
        if every_s is not None and every_s < MIN_CHECK_INTERVAL_S:
            msg = f"an action repeats at most every {int(MIN_CHECK_INTERVAL_S // 60)} minutes"
            raise ValueError(msg)
        now = time.time()
        if every_s is not None and max(fire_at, now) >= approval_expires_at:
            msg = "The first run must be before approval expires. Choose an earlier start."
            raise ValueError(msg)
        return self._add(Reminder(
            reminder_id=f"action_{uuid.uuid4().hex[:12]}", message=message, fire_at=fire_at, kind=ACTION,
            every_s=every_s, server=server, tool=tool, arguments=dict(arguments),
            approval={"fingerprint": action_fingerprint(server, tool, arguments), "by": approved_by,
                      "approved_at": now, "expires_at": approval_expires_at},
        ))

    def _at_capacity(self) -> bool:
        return sum(not r.fired and not (r.kind == SAY and r.notices) for r in self._reminders.values()) >= MAX_TASKS

    def _add(self, task: Reminder) -> Reminder:
        self._require_mutation()
        if self._at_capacity():
            msg = f"at most {MAX_TASKS} reminders and tasks are kept at once"
            raise ValueError(msg)
        self._save({**self._reminders, task.reminder_id: task})
        self._schedule(task, time.time())
        return task

    def _schedule(self, task: Reminder, now: float, gate: asyncio.Event | None = None) -> None:
        if gate is not None:
            if self._phase != _Phase.ACTIVATING or asyncio.current_task() is not self._restoration:
                raise SchedulerError(_UNAVAILABLE)
            self._require_owner()
        else:
            self._require_ready()
        if task.fired or not task.enabled or (task.kind == SAY and task.notices) or self._reminders.get(task.reminder_id) is not task:
            return
        old = self._tasks.pop(task.reminder_id, None)
        if old is not None and not old.done() and old is not asyncio.current_task():
            old.cancel()
        timer = self._fire_after(task, max(0.0, task.fire_at - now), gate)
        try:
            self._tasks[task.reminder_id] = asyncio.create_task(timer)
        except BaseException:
            timer.close()
            raise

    async def _fire_after(self, reminder: Reminder, delay: float, gate: asyncio.Event | None = None) -> None:
        """Sleep then fire the reminder, or run the task."""
        try:
            if gate is not None:
                await gate.wait()
            for wait in (delay, 0.05, 0.2, 0.75):
                await asyncio.sleep(wait)
                self._require_ready()
                if self._tasks.get(reminder.reminder_id) is not asyncio.current_task():
                    return
                current = self._reminders.get(reminder.reminder_id)
                if not current or current.occurrence != reminder.occurrence or not current.enabled:
                    return
                try:
                    if current.kind != SAY:
                        await self._run(current)
                    elif not current.notices:
                        pending = current.with_notice(current.occurrence, _Notice(current.fire_at, "pending", current.message))
                        self._commit_task(pending)
                        await asyncio.shield(self._queue(pending, current.occurrence))
                    return
                except _RegistryBusy:
                    # A committed claim or notice replaces the row. Never restart
                    # execution or playback after that boundary.
                    if self._reminders.get(current.reminder_id) is not current:
                        raise
            logger.error("Scheduled task stopped: the registry is still in use")
        except SchedulerError as exc:
            logger.error("Scheduled task stopped: %s", exc)
        except asyncio.CancelledError:
            logger.debug("Reminder cancelled: %s", reminder.reminder_id)

    @staticmethod
    def _finish(task: Reminder, run: dict[str, Any], text: str | None, now: float,
                *, retire: bool = False) -> Reminder:
        # The terminal result, next due time and notice must share a single publication.
        key = task.occurrence
        run = {**run, "occurrence_id": key, "scheduled_for": task.fire_at, "ended": now}
        run.pop("phase", None)
        run["delivery"] = "pending" if text else "released"
        task = task.with_notice(key, _Notice(task.fire_at, "pending", text) if text else None)
        task = task.updated(running=None, runs=[*task.runs, run][-RUNS_KEPT:])
        if task.every_s and not retire:
            return task.updated(fire_at=_next_occurrence(task.fire_at, task.every_s, now),
                                enabled=task.enabled and run.get("status") != "expired")
        return task.updated(enabled=False, fired=True)

    def _commit_task(self, task: Reminder) -> None:
        rows = self._reminders.copy()
        if task.fired and not task.notices:
            del rows[task.reminder_id]
        else:
            rows[task.reminder_id] = task
        self._save(rows)

    def _stop_occurrence(self, task: Reminder, *, retire: bool) -> Reminder:
        if not task.running:
            return task.updated(enabled=False, fired=retire)
        submitted = task.running["phase"] != "claimed" and task.kind == ACTION
        status = "unverified" if submitted else "cancelled"
        text = f"Your scheduled task, {task.message}, may have run. I couldn't confirm it." if submitted else None
        finished = self._finish(task, {**task.running, "status": status}, text, time.time(), retire=retire)
        return finished.updated(enabled=False)

    def _current_run(self, expected: Reminder) -> Reminder:
        self._require_ready()
        self._check_snapshot()
        current = self._reminders.get(expected.reminder_id)
        worker = asyncio.current_task()
        if (not current or not current.enabled or current.fired or not current.running or not expected.running
                or current.running["run_id"] != expected.running["run_id"]
                or current.occurrence != expected.occurrence or current.approval != expected.approval
                or current.kind != expected.kind or current.server != expected.server or current.tool != expected.tool
                or current.arguments != expected.arguments or (worker and worker.cancelling())):
            raise SchedulerError(_UNAVAILABLE)
        return current

    async def _run(self, task: Reminder) -> str:
        self._require_ready()
        rid = task.reminder_id
        current = self._reminders.get(rid)
        if (not current or current.fired or not current.enabled or current.running or rid in self._running
                or current.kind == SAY or task != current):
            return "skipped"
        if self._store_path is None:
            raise SchedulerError(_UNAVAILABLE)
        run = {"run_id": uuid.uuid4().hex, "started": time.time(), "phase": "claimed",
               "occurrence_id": current.occurrence}
        claimed = deepcopy(current).with_notice(current.occurrence, _Notice(current.fire_at)).updated(running=run)
        self._commit_task(claimed)
        self._running.add(rid)
        cancelled = False
        try:
            worker = asyncio.create_task(self._execute(deepcopy(claimed)))
            self._track(worker)
            status, detail, text, digest = await asyncio.wait_for(worker, RUN_TIMEOUT_S)
        except SchedulerError:
            # A required write or validation failed. Leave the last durable phase intact.
            raise
        except (Exception, asyncio.CancelledError) as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            if self._closed or self._faulted:
                raise
            status = "unverified" if task.kind == ACTION else ("cancelled" if cancelled else "failed")
            detail = "cancelled while running" if cancelled else type(exc).__name__
            text = (f"Your scheduled task, {task.message}, may have run. I couldn't confirm it."
                    if task.kind == ACTION else None)
            digest = None
        finally:
            self._running.discard(rid)

        current = self._reminders.get(rid)
        if not current or not current.running or current.running["run_id"] != run["run_id"]:
            return "skipped"
        self._require_ready()
        history = {**current.running, "status": status, "detail": detail[:300]}
        now = time.time()
        if digest is not None:
            current = current.updated(last_result=digest)
        finished = self._finish(current, history, text, now)
        self._commit_task(finished)
        if not finished.fired:
            self._schedule(finished, now)
        else:
            timer = self._tasks.pop(rid, None)
            if timer and timer is not asyncio.current_task():
                timer.cancel()
        reported = "denied" if status == "expired" else status
        self._record(rid, reported, {"kind": current.kind, "run_id": run["run_id"], "tool": current.tool,
                                   "server": current.server, "detail": detail[:200]})
        if text and not self._closed:
            delivery = self._queue(finished, current.occurrence)
            if not cancelled:
                await asyncio.shield(delivery)
        if cancelled:
            raise asyncio.CancelledError
        return reported

    async def _execute(self, task: Reminder) -> tuple[str, str, str | None, str | None]:
        current = self._current_run(task)
        if not current.running or current.running["phase"] != "claimed" or task.reminder_id not in self._running:
            raise SchedulerError(_UNAVAILABLE)
        if task.kind == ACTION and (problem := self._approval_problem(task)):
            return self._denial(task, problem)
        if self._tool_runner is None:
            return "failed", "no tool runner", f"I couldn't run your scheduled task, {task.message}.", None
        intent = current.updated(running={**current.running, "phase": "dispatch_intent", "intent_at": time.time()})
        self._commit_task(intent)
        self._current_run(task)
        worker = asyncio.current_task()
        if worker is None:
            raise SchedulerError(_UNAVAILABLE)
        guard = _Dispatch(self, deepcopy(intent), self._owner, worker)
        arguments = deepcopy(task.arguments or {})
        if self._guarded_runner:
            result = await self._tool_runner(task.server, task.tool, arguments, dispatch=guard)
        else:
            # A plain runner is itself the final dispatch boundary.
            if not guard(task.server or "", task.tool or "", arguments, read_only=task.kind == CHECK):
                return self._denial(task, guard.problem or "not allowed")
            result = await self._tool_runner(task.server, task.tool, arguments)
        self._current_run(task)
        if guard.problem:
            return self._denial(task, guard.problem)
        value = getattr(result, "status", "unverified")
        status = str(getattr(value, "value", value))
        if status not in ("success", "denied", "failed", "unverified"):
            status = "unverified"
        if status == "success" and not guard.used:
            raise SchedulerError(_UNAVAILABLE)
        if task.kind == CHECK:
            if status != "success":
                return status, "check failed", f"Your check, {task.message}, didn't work this time.", None
            output = str(getattr(result, "output", "") or "")
            compared = output
            if task.notify_when == "changed" and (task.server, task.tool) == ("guru", "weather"):
                # The source number and observation clock change independently
                # of the conditions. Keep the complete report for delivery.
                compared = re.sub(r"^\[S\d+\] ", "", output)
                compared = re.sub(r"; updated [^)\n]+\)\nPlace:", ")\nPlace:", compared)
                compared = re.sub(r"(?m)^Now \([^)\n]+ local time\):", "Now:", compared)
            digest = hashlib.sha256(compared.encode("utf-8")).hexdigest()
            text = self._check_notice(task, output, digest != task.last_result)
            return status, "notification requested" if text else "nothing to report", text, digest

        if status == "failed" and guard.used and getattr(result, "category", None):
            # A protocol or provider error after submission cannot rule out side effects.
            status = "unverified"
        reply = {
            "success": f"Your scheduled task, {task.message}, is done.",
            "unverified": f"Your scheduled task, {task.message}, ran, but I couldn't confirm it worked.",
            "denied": f"I wasn't allowed to run your scheduled task, {task.message}.",
        }.get(status, f"Your scheduled task, {task.message}, didn't work.")
        return status, status, reply, None

    @staticmethod
    def _denial(task: Reminder, problem: str) -> tuple[str, str, str, None]:
        status = "expired" if problem == "your approval has expired" else "denied"
        return status, problem, f"I didn't run your scheduled task, {task.message}: {problem}.", None

    @staticmethod
    def _check_notice(task: Reminder, output: str, changed: bool) -> str | None:
        wanted = task.notify_when
        if wanted == "met":
            from Agent_Guru.platform.features.weather import MET

            first = output.lstrip().split("\n", 1)[0]
            if first.startswith(MET):
                return f"Your check, {task.message}: {first[len(MET):].strip()}"
        elif wanted == "always" or (wanted == "changed" and changed) or (
            wanted.startswith("contains:") and wanted.split(":", 1)[1].strip().lower() in output.lower()
        ):
            return f"Your check, {task.message}: {output[:240]}"
        return None

    def _approval_problem(self, task: Reminder) -> str:
        """Why an action may not run on its approval, or "" if it may."""
        approval = task.approval or {}
        if approval.get("by") != "owner":
            return "it was never approved by you"
        if approval.get("fingerprint") != action_fingerprint(task.server, task.tool, task.arguments):
            return "it changed after you approved it"
        if time.time() >= float(approval.get("expires_at", 0)):
            return "your approval has expired"
        return ""

    def _record(self, task_id: str, status: str, details: dict[str, Any]) -> None:
        if self._audit is not None:
            try:
                self._audit(task_id, status, details)
            except Exception:
                logger.exception("Scheduled task %s could not be audited", task_id)

    def _queue_pending(self, task: Reminder) -> None:
        for key, notice in task.notices.items():
            if notice.state in ("pending", "attempt_reserved", "retry_wait"):
                self._queue(task, key)

    def _queue(self, task: Reminder, key: str) -> asyncio.Task[str | None]:
        self._require_ready()
        identity = (task.reminder_id, key)
        existing = self._deliveries.get(identity)
        if existing and not existing.done():
            return existing
        worker = asyncio.create_task(self._deliver(*identity))
        self._deliveries[identity] = worker

        def done(future: asyncio.Task[str | None]) -> None:
            if self._deliveries.get(identity) is future:
                del self._deliveries[identity]
            if not future.cancelled() and future.exception():
                logger.error("Scheduled notification stopped before acknowledgement")

        worker.add_done_callback(done)
        return worker

    async def _deliver(self, rid: str, key: str) -> str | None:
        # Register the worker before it can start an attempt even on an eager loop.
        await asyncio.sleep(0)
        self._require_ready()
        task = self._reminders[rid]
        notice = task.notices[key]
        if notice.state == "retry_wait" and notice.retry_at is not None:
            while (delay := notice.retry_at - time.time()) > 0:
                await asyncio.sleep(delay)
            self._require_ready()
            task = self._reminders[rid]
            if task.notices.get(key) != notice:
                return None
        # Leave queued notifications safely pending until the speaker becomes free.
        async with self._speech_lock:
            self._require_ready()
            task = self._reminders[rid]
            if task.notices.get(key) != notice:
                return None
            return await self._attempt(task, key, notice)

    async def _attempt(self, task: Reminder, key: str, notice: _Notice) -> str | None:
        rid = task.reminder_id
        if notice.state in ("pending", "retry_wait"):
            notice = replace(notice, state="attempt_reserved", attempts=notice.attempts + 1,
                             attempt_id=uuid.uuid4().hex, retry_at=None)
            task = task.with_notice(key, notice)
            self._commit_task(task)
        if notice.state != "attempt_reserved":
            return None
        notice = replace(notice, state="attempting")
        self._commit_task(task.with_notice(key, notice))
        try:
            result = await self._say(rid, key, notice)
        except asyncio.CancelledError:
            if self._closed:
                raise
            result = Delivery.UNKNOWN
        self._require_ready()
        # An execution or another notice may have committed while the speaker was busy.
        task = self._reminders[rid]
        if task.notices.get(key) != notice:
            raise SchedulerError(_UNAVAILABLE)
        updated: _Notice | None
        if result is Delivery.DELIVERED:
            updated = None
        elif result is Delivery.RETRYABLE_FAILURE:
            if notice.attempts <= len(RETRY_DELAYS):
                updated = replace(notice, state="retry_wait",
                                  retry_at=time.time() + RETRY_DELAYS[notice.attempts - 1])
            else:
                updated = replace(notice, state="exhausted")
        else:
            updated = replace(notice, state=result.value)
        rows = [dict(run, delivery=result.value if updated is None else updated.state)
                if run.get("occurrence_id") == key else run for run in task.runs]
        finished = task.with_notice(key, updated).updated(runs=rows)
        if task.kind == SAY:
            finished = finished.updated(fired=True, enabled=False)
            self._tasks.pop(rid, None)
        self._commit_task(finished)
        if updated and updated.state == "retry_wait":
            self._deliveries.pop((rid, key), None)
            self._queue(finished, key)
        return notice.text if result is Delivery.DELIVERED else None

    async def _say(self, rid: str, key: str, notice: _Notice) -> Delivery:
        self._require_ready()
        self._check_snapshot()
        if (notice.state != "attempting" or self._reminders[rid].notices.get(key) != notice
                or self._deliveries.get((rid, key)) is not asyncio.current_task()):
            raise SchedulerError(_UNAVAILABLE)
        text = notice.text
        callback = self._speak
        if callback is None:
            return Delivery.RETRYABLE_FAILURE
        try:
            if asyncio.iscoroutinefunction(callback):
                result = callback(text)
            else:
                # Shield the actual executor future. Cancelling the awaiting task cannot
                # stop a running thread, which still owns its right to finish playback.
                future = asyncio.get_running_loop().run_in_executor(None, callback, text)
                self._track(future)
                result = await asyncio.shield(future)
            if asyncio.iscoroutine(result):
                worker = asyncio.create_task(result)
                self._track(worker)
                result = await asyncio.shield(worker)
        except Exception:
            logger.warning("Scheduled delivery outcome could not be confirmed")
            return Delivery.UNKNOWN
        return result if isinstance(result, Delivery) else Delivery.UNKNOWN

    async def restore(self, now: float | None = None) -> list[str]:
        """Restore once per owner. After a failed attempt, call restore explicitly to retry from disk."""
        if self._store_path is None:
            return []
        self._check_loop()
        if self._restoration is not None:
            if self._restoration is asyncio.current_task():
                raise SchedulerError(_UNAVAILABLE)
            return await asyncio.shield(self._restoration)
        if self._phase == _Phase.READY:
            self._require_ready()
            self._check_snapshot()
            return []

        self._restoration = asyncio.create_task(self._restore_once(now))
        try:
            return await self._restoration
        finally:
            self._restoration = None

    def _validate_publication(self) -> None:
        self._require_owner()
        if self._phase != _Phase.READY:
            task = asyncio.current_task()
            if task is None:
                raise SchedulerError(_UNAVAILABLE)
            if task is not self._restoration:
                raise SchedulerError(_UNAVAILABLE)
            if task.cancelling():
                raise asyncio.CancelledError
        self._check_snapshot()

    async def _restore_once(self, now: float | None) -> list[str]:
        # Let create_task return even when the loop uses eager task execution.
        await asyncio.sleep(0)
        self._check_loop()
        self._phase = _Phase.LOADING
        try:
            if not self._take_lock():
                self._phase = _Phase.STANDBY
                return []
            self._require_owner()
            version = self._check_snapshot()
            instant = time.time() if now is None else now
            plan = _Restoration()
            if version is not None:
                self._phase = _Phase.VALIDATING
                try:
                    plan = self._decode_registry(version.data, instant)
                except (ValueError, RecursionError):
                    # Only captured bytes qualify as damaged data. An I/O failure
                    # must never trigger preservation or an empty replacement.
                    plan = _Restoration(rejected=1)
                await asyncio.sleep(0)
                self._validate_publication()
                self._phase = _Phase.RECONCILING
                for task in list(plan.rows.values()):
                    self._take_up(plan, task, instant)
                plan.space_overdue_retries(instant)
                if plan.rejected or plan.preserve_legacy:
                    self._preserve_registry(version)
                    if not plan.accepted:
                        raise SchedulerError(_UNAVAILABLE)
                self._phase = _Phase.COMMITTING
                self._persist(plan.rows, plan.metadata)
            self._phase = _Phase.ACTIVATING
            await asyncio.sleep(0)
            self._validate_publication()
            self._activate(plan, instant, time.time() if now is None else now)
        except BaseException:
            self._abort_restoration()
            raise

        if plan.rejected:
            logger.warning("Original schedule preserved. Invalid records excluded: %d", plan.rejected)
        return await self._startup_effects(plan, instant)

    def _preserve_registry(self, version: _RegistryVersion) -> None:
        from Agent_Guru.utils.secure_file import preserve_recovery_bytes

        if self._store_path is None or self._writing:
            raise SchedulerError(_UNAVAILABLE)
        self._phase = _Phase.PRESERVING
        self._validate_publication()
        # Publication is synchronous on the owner's loop. No worker can outlive
        # this guard or publish after cancellation and ownership transfer.
        self._writing = True
        try:
            preserve_recovery_bytes(self._store_path, version.data, before_publish=self._validate_publication)
            self._validate_publication()
        except SchedulerError:
            raise
        except Exception:
            msg = "Could not preserve scheduler recovery data. The original schedule was not replaced."
            raise SchedulerError(msg) from None
        finally:
            self._writing = False

    def _abort_restoration(self) -> None:
        for timer in self._tasks.values():
            timer.cancel()
        self._tasks.clear()
        self._reminders = {}
        self._metadata = {}
        self._snapshot = None
        if self._owner is not None:
            self._owner.close()
            self._owner = None
        self.standby = False
        self._phase = _Phase.CLOSED if self._closed else _Phase.FAILED
        # Only explicit restore can leave FAILED, and must acquire a new lock.
        self._faulted = False

    def _activate(self, plan: _Restoration, cutoff: float, now: float) -> None:
        # A future reminder may become due while the registry is being written.
        # Keep its original classification, but compute its delay at activation.
        gate = asyncio.Event()
        for task in plan.rows.values():
            if task.kind != SAY or task.fire_at > cutoff:
                self._schedule(task, now, gate)
        self._validate_publication()
        self._phase = _Phase.READY
        gate.set()

    @staticmethod
    def _take_up(plan: _Restoration, task: Reminder, now: float) -> None:
        """Only mutate the detached plan. Activation owns all external effects."""
        rid = task.reminder_id
        for key, notice in task.notices.items():
            if notice.state == "attempting":
                runs = [dict(run, delivery="delivery_unknown") if run.get("occurrence_id") == key else run
                        for run in task.runs]
                task = task.with_notice(key, replace(notice, state="delivery_unknown")).updated(runs=runs)
                if task.kind == SAY:
                    task = task.updated(fired=True, enabled=False)
        plan.rows[rid] = task
        if task.fired:
            return
        if task.kind == SAY:
            if task.enabled and task.fire_at <= now and not task.notices:
                late = _how_late(now - task.fire_at)
                text = f"You had a reminder {late} ago: {task.message}" if late else f"Reminder: {task.message}"
                plan.rows[rid] = task.with_notice(task.occurrence, _Notice(task.fire_at, "pending", text))
            return
        if task.running:
            run = task.running
            if run.get("phase") != "claimed" and task.kind == ACTION:
                detail = "the app stopped during this run"
                text = f"Your scheduled task, {task.message}, was running when I stopped; I can't tell if it finished."
                plan.rows[rid] = ReminderManager._finish(task, {**run, "status": "unverified", "detail": detail}, text, now)
                plan.audits.append((rid, "unverified", {"kind": task.kind, "run_id": run["run_id"], "detail": detail}))
                return
            if task.kind == CHECK and run.get("phase") != "claimed":
                interrupted = {**run, "ended": now, "status": "interrupted", "detail": "the app stopped during this run"}
                interrupted.pop("occurrence_id", None)
                task = task.updated(runs=[*task.runs, interrupted][-RUNS_KEPT:])
                plan.audits.append((rid, "interrupted", {"kind": task.kind, "run_id": run["run_id"]}))
            task = task.with_notice(task.occurrence, None).updated(running=None)
            plan.rows[rid] = task
        if not task.enabled:
            return
        if task.kind == CHECK and task.every_s and task.fire_at + task.every_s <= now:
            future = _next_occurrence(task.fire_at, task.every_s, now)
            plan.rows[rid] = task.updated(fire_at=min(now, future - task.every_s))
        if task.kind == ACTION and now - task.fire_at > ACTION_GRACE_S:
            late = _how_late(now - task.fire_at) or "a while"
            run = {"run_id": uuid.uuid4().hex, "started": now, "status": "missed",
                   "detail": f"due {late} ago while the app was off; not run late"}
            text = f"Your scheduled task, {task.message}, was due {late} ago; I didn't run it late."
            plan.rows[rid] = ReminderManager._finish(task, run, text, now)
            plan.audits.append((rid, "missed", {"kind": task.kind, "run_id": run["run_id"], "detail": run["detail"]}))

    async def _startup_effects(self, plan: _Restoration, now: float) -> list[str]:
        for task_id, status, details in plan.audits:
            self._require_ready()
            self._record(task_id, status, details)
        immediate = []
        for task in sorted(plan.rows.values(), key=lambda row: row.fire_at):
            for key, notice in task.notices.items():
                if notice.state in ("pending", "attempt_reserved", "retry_wait"):
                    worker = self._queue(task, key)
                    if notice.retry_at is None or notice.retry_at <= now:
                        immediate.append(worker)
        return [text for worker in immediate if (text := await asyncio.shield(worker))]

    def _read_store(self) -> _RegistryVersion | None:
        if self._store_path is None:
            return None
        try:
            with self._store_path.open("rb") as handle:
                data = handle.read()
                return _RegistryVersion.from_stat(os.fstat(handle.fileno()), data)
        except FileNotFoundError:
            return None
        except OSError as exc:
            self._faulted = True
            raise SchedulerError(_UNAVAILABLE) from exc

    def _check_snapshot(self) -> _RegistryVersion | None:
        """Absence at acquisition is a version too. A new file belongs to another writer."""
        previous = self._read_store()
        if previous != self._snapshot:
            self._faulted = True
            msg = "The schedule changed outside this instance. No change was made."
            raise SchedulerError(msg)
        return previous

    def _save(self, candidate: dict[str, Reminder] | None = None) -> None:
        """Commit synchronously while this owner has exclusive write access."""
        self._require_ready()
        rows = self._reminders if candidate is None else candidate
        self._persist(rows, self._metadata)

    def _persist(self, rows: dict[str, Reminder], metadata: dict[str, dict[str, Any]]) -> None:
        self._require_owner()
        if self._phase != _Phase.READY and (
            self._phase != _Phase.COMMITTING or asyncio.current_task() is not self._restoration
        ):
            raise SchedulerError(_UNAVAILABLE)
        if self._writing:
            raise SchedulerError(_UNAVAILABLE)
        if self._store_path is None:
            self._reminders = rows
            return
        from Agent_Guru.utils.secure_file import secure_write_bytes

        previous = self._check_snapshot()
        temporary: Path | None = None
        self._writing = True
        try:
            records = [{**metadata.get(key, {}), **asdict(r)} for key, r in rows.items() if not r.fired or r.notices]
            payload = json.dumps(records, indent=1, allow_nan=False).encode("utf-8")
            prepared: _RegistryVersion | None = None

            def validate_publication(tmp: Path) -> None:
                nonlocal prepared, temporary
                prepared = _RegistryVersion.from_stat(tmp.stat(), payload)
                self._validate_publication()
                temporary = tmp

            try:
                secure_write_bytes(self._store_path, payload, before_replace=validate_publication)
            except OSError as exc:
                if previous is None or temporary is None:
                    raise
                access = _replacement_access(exc, temporary, self._store_path)
                if access is None:
                    raise
                self._validate_publication()
                if access is _ReplaceAccess.BUSY:
                    msg = "The schedule is in use. No change was made. Please try again."
                    raise _RegistryBusy(msg) from exc
                # A short-lived reader may already be gone. With access verified
                # and the original version intact, allow one fresh atomic write.
                secure_write_bytes(self._store_path, payload, before_replace=validate_publication)
            self._snapshot = prepared
            self._check_snapshot()
            self._metadata = {k: v for k, v in metadata.items() if k in rows}
            self._reminders = rows
        except SchedulerError:
            raise
        except (OSError, TypeError, ValueError, OverflowError) as exc:
            self._faulted = True
            msg = "I couldn't save the schedule. No change was made."
            if self._read_store() != previous:
                msg = "I couldn't confirm the change. Check your scheduled tasks."
            raise SchedulerError(msg) from exc
        finally:
            self._writing = False

    @staticmethod
    def _parse_time_to_delay(time_str: str) -> float | None:
        """Parse a time string like '3pm', '15:30', '3:30 pm' to seconds from now."""
        time_str = time_str.strip().lower()
        # The owner's clock, not UTC: "3pm" was read as 3 pm UTC, so in India
        # (UTC+5:30) "remind me at 11:59 pm" said at 22:32 was set for 05:29
        # the next morning.
        now = datetime.datetime.now()

        # Try "3pm", "3:30pm", "3:30 pm", "15:30"
        # fullmatch, not match+"$": Python's "$" also matches just before a
        # trailing newline, so "7:30 pm\n<anything-was-already-stripped>" and
        # similar near-misses parsed as valid times.
        patterns = [
            (r"(\d{1,2}):(\d{2})\s*(am|pm)", True),
            (r"(\d{1,2})\s*(am|pm)", False),
            (r"(\d{1,2}):(\d{2})", None),
        ]

        for pattern, has_minutes in patterns:
            m = re.fullmatch(pattern, time_str)
            if not m:
                continue
            groups = m.groups()
            if has_minutes is True:
                hour, minute, ampm = int(groups[0]), int(groups[1]), groups[2]
                if ampm == "pm" and hour != 12:
                    hour += 12
                elif ampm == "am" and hour == 12:
                    hour = 0
            elif has_minutes is False:
                hour, ampm = int(groups[0]), groups[1]
                minute = 0
                if ampm == "pm" and hour != 12:
                    hour += 12
                elif ampm == "am" and hour == 12:
                    hour = 0
            else:
                hour, minute = int(groups[0]), int(groups[1])

            if minute > 59 or hour > 23 or (has_minutes is not None and not 1 <= int(groups[0]) <= 12):
                return None
            # Compare instants. A clock change can give a local time two
            # valid occurrences or none on the requested day.
            instant = now.timestamp()
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            for _ in range(2):
                times = {target.replace(fold=fold).timestamp() for fold in (0, 1)}
                valid = sorted(t for t in times if datetime.datetime.fromtimestamp(t, now.tzinfo) == target)
                if not valid:
                    return None
                for candidate in valid:
                    if candidate > instant:
                        return candidate - instant
                target += datetime.timedelta(days=1)

        return None


def _how_late(seconds: float) -> str | None:
    """How late a missed reminder is, in words fit to say; None if under a minute."""
    if seconds < 60:
        return None
    if seconds < 2 * 86400:
        return describe_duration(round(seconds / 60) * 60)
    days = round(seconds / 86400)
    return f"{days} days"


def parse_reminder_from_transcript(transcript: str) -> dict | None:
    """Extract reminder parameters from a voice transcript.

    Handles many natural speech variations:
        "remind me in 10 minutes to take my medicine"
        "remind me to take medicine in 10 minutes"  ← reversed order
        "in 10 minutes remind me to call John"       ← time first
        "set a timer for 5 minutes"
        "remind me at 3pm to call John"
        "remind me in half an hour"
        "remind me in an hour"
        "don't let me forget to call John in 30 minutes"

    Returns:
        Dict with keys: message, minutes/seconds/at_time, or None if no match.

    """
    t = transcript.strip()

    # Spoken durations ("half an hour", "a minute") become number + unit,
    # through the project's one duration parser.
    t = normalize_duration_words(t)

    # Pattern 1: "remind me in X minutes to Y" or just "remind me in X minutes"
    m = re.search(
        rf"remind\s+me\s+in\s+({DURATION_PATTERN})(?:\s+(?:to\s+)?(.+))?",
        t,
        re.IGNORECASE,
    )
    if m:
        message = (m.group(2) or "reminder").strip().rstrip(".,!?")
        return {"message": message, "seconds": parse_duration(m.group(1))}

    # Pattern 2: "remind me to Y in X minutes" (reversed order)
    m = re.search(
        rf"remind\s+me\s+(?:to\s+)?(.+?)\s+in\s+({DURATION_PATTERN})",
        t,
        re.IGNORECASE,
    )
    if m:
        return {"message": m.group(1).strip().rstrip(".,!?"), "seconds": parse_duration(m.group(2))}

    # Pattern 3: "in X minutes remind me to Y" (time first)
    m = re.search(
        rf"in\s+({DURATION_PATTERN})\s+remind\s+me\s+(?:to\s+)?(.+)",
        t,
        re.IGNORECASE,
    )
    if m:
        return {"message": m.group(2).strip().rstrip(".,!?"), "seconds": parse_duration(m.group(1))}

    # Pattern 4: "set a timer for X minutes"
    m = re.search(
        rf"(?:set\s+a?\s*)?timer\s+(?:for\s+)?({DURATION_PATTERN})",
        t,
        re.IGNORECASE,
    )
    if m:
        seconds = parse_duration(m.group(1))
        return {"message": f"Your {_timer_label(seconds)} timer is done.", "seconds": seconds}

    # Pattern 5: "remind me at 3pm to Y"
    m = re.search(
        r"remind\s+me\s+at\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s+(?:to\s+)?(.+)",
        t,
        re.IGNORECASE,
    )
    if m:
        at_time, message = m.group(1).strip(), m.group(2).strip().rstrip(".,!?")
        return {"message": message, "at_time": at_time}

    # Pattern 6: "don't let me forget to Y in X minutes"
    m = re.search(
        rf"(?:don.t\s+let\s+me\s+forget|don.t\s+forget)\s+(?:to\s+)?(.+?)\s+in\s+({DURATION_PATTERN})",
        t,
        re.IGNORECASE,
    )
    if m:
        return {"message": m.group(1).strip().rstrip(".,!?"), "seconds": parse_duration(m.group(2))}

    return None


def _timer_label(seconds: int) -> str:
    """"5-minute", "1-hour", "90-second": the largest unit that divides exactly."""
    for name, size in (("hour", 3600), ("minute", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size}-{name}"
    return f"{seconds}-second"
