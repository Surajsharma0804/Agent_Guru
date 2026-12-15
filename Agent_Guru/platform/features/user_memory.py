"""Persistent user memory for Agent Guru.

Remembers facts about the user across sessions:
  - Name / nickname ("my name is Suraj", "call me Chotu")
  - Preferences ("I prefer dark mode", "I like jazz music")
  - Code-mixing preference (defaults to Hinglish-on)
  - Generic facts via "remember that X" / "yaad rakh ki X"
  - Frequently used apps

This is what makes the assistant feel personal rather than generic.
Alexa+ and Gemini both do this - they remember who you are.

Storage: JSON file in the user's app data directory.
No cloud, no sync - fully local and private.
File permissions: owner-only (0o600 on Unix, best-effort icacls ACL
restriction on Windows - see _restrict_file_permissions()).

Memory architecture:
  - PINNED keys (nickname, name, code_mixing, etc.) are never evicted.
  - CUSTOM FACT keys (custom_fact_N) are LRU-evicted at 100 max.
  "It forgot my name" is far worse than losing an old miscellaneous fact.

Each update locks a stable sidecar file, reads the current JSON object
and publishes the changed object atomically. The JSON file itself is
replaced on each save, so locking that file would not protect its successor.

Fixed (this revision):
    - get_user_memory()'s singleton creation had no lock at all (a real race
      if ever called from concurrent tasks - the same class of bug already
      fixed in reaction_rules.get_reaction_rules()). Added double-checked
      locking to match.
    - The module docstring claimed "ACL on Windows" for file permissions,
      but the code only ever called chmod() (a no-op on Windows), silently
      leaving personal data (name, location, family, hobbies) with default/
      inherited permissions on that platform. Added the same best-effort
      icacls-based restriction already used in reaction_rules.py.
    - The generic "I am X [and/,/.]" pattern used for `name` extraction ran
      third in the pattern list - BEFORE current_goal / current_project /
      interests / age patterns - and its capture group was `.+?` with no
      constraint on content. Any sentence shaped "I am <anything> and/,/."
      (e.g. "I am trying to lose weight and get fit", "I am so tired and
      need rest") matched THIS pattern first and got stored as the user's
      `name` - a PINNED, never-evicted identity key - instead of falling
      through to the more specific pattern that actually applied. Now
      requires the captured span to look like a proper noun (1-3
      capitalized words), which the more free-form patterns don't produce.
      Known limitation: this depends on STT preserving capitalization for
      names, which isn't guaranteed for every STT backend - if names aren't
      being picked up, "my name is X" (a separate, unconstrained pattern)
      still works regardless of case.
    - The generic occupation catch-all (last of the "I am ..." patterns)
      had an optional article - `(?:a |an )?` - so any otherwise-unmatched
      "I am <filler>" sentence ("I am fine", "I am good", "I am here") was
      stored as the user's occupation. Made the article required, since
      real occupation statements are almost always phrased with one
      ("I am a teacher") while conversational filler almost never is.
    - Added a guard in set() against literally persisting the "__forget__"
      sentinel key that extract_user_fact() returns for forget-commands -
      that value is meant for the caller to interpret and act on (find +
      delete a matching fact), not to be stored as a fact itself. Cheap
      defense against a caller passing it straight through.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

# DE-DUPLICATION: this module and speech/biometric/speaker_verifier.py each
# carried a byte-identical private copy of _restrict_file_permissions (their
# docstrings even cite one another). There is now one implementation, and
# secure_write_bytes additionally closes the window in which the file sat on
# disk under the process umask before the chmod landed.
from Agent_Guru.utils.secure_file import restrict_file_permissions, secure_write_bytes

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)
_INVALID_MEMORY = "Invalid saved memory"

#: Back-compat alias for the former module-private helper.
_restrict_file_permissions = restrict_file_permissions

# Where we store user facts
_MEMORY_PATH = Path.home() / ".cache" / "agent_guru" / "user_memory.json"


# Windows byte-range locks wait in one-second intervals. Serialize local callers first.
_memory_lock = threading.Lock()


class UserMemory:
    """Persistent key-value store for user facts.

    Two storage tiers:
      - PINNED facts (identity, preferences) - never evicted
      - CUSTOM facts (generic "remember that X") - LRU-evicted at 100 max

    Reads and updates use the latest committed file. Storage failures raise OSError.

    Example::

        mem = UserMemory()
        mem.set("name", "Suraj")
        mem.set("nickname", "Chotu")  # distinct from name
        mem.set("code_mixing", "hinglish")  # default for fresh installs

        name = mem.get("name")  # "Suraj"
        summary = mem.get_summary()  # "Address the user as Chotu. ..."
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or _MEMORY_PATH
        self._custom_facts_lru: OrderedDict[str, bool] = OrderedDict()

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (ValueError, RecursionError) as exc:
            raise OSError(_INVALID_MEMORY) from exc
        if not isinstance(data, dict):
            raise OSError(_INVALID_MEMORY)
        return data

    @contextmanager
    def _access(self, *, write: bool = False) -> Iterator[dict[str, Any]]:
        with _memory_lock:
            lock = self._path.with_name(self._path.name + ".lock")
            if write:
                self._path.parent.mkdir(parents=True, exist_ok=True)
            elif not lock.exists():
                # A legacy file or a fresh profile needs no side effects on first read.
                yield self._read()
                return

            # Closing this handle releases the lock even if saving raises.
            with lock.open("a+b") as handle:
                if sys.platform == "win32":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

                facts = self._read()
                if not write:
                    yield facts
                    return

                before = facts.copy()
                yield facts
                if facts == before:
                    return

                # Keep eviction order provisional until the new file has been published.
                order = self._custom_order(facts)
                changed = [key for key in order if before.get(key) != facts[key]]
                for key in changed:
                    order.move_to_end(key)
                while changed and len(order) > _MAX_CUSTOM_FACTS:
                    oldest, _ = order.popitem(last=False)
                    del facts[oldest]
                secure_write_bytes(self._path, json.dumps(facts, indent=2, ensure_ascii=False).encode("utf-8"))
                self._custom_facts_lru = order

    def _custom_order(self, facts: dict[str, Any]) -> OrderedDict[str, bool]:
        order = OrderedDict.fromkeys((key for key in self._custom_facts_lru if key in facts), True)
        for key in facts:
            if key not in _PINNED_KEYS:
                order[key] = True
        return order

    def set(self, key: str, value: Any) -> None:
        """Store or merge a fact, preserving other writers' changes."""
        if key == "__forget__":
            return
        with self._access(write=True) as facts:
            if key in _MERGEABLE_KEYS and key in facts:
                value = _merge_values(facts[key], value)
            if facts.get(key) != value:
                facts[key] = value

    def remember_custom(self, value: str) -> None:
        """Allocate the key and insert the fact in the same transaction."""
        with self._access(write=True) as facts:
            facts[_next_custom_fact_key(facts)] = value

    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve a stored fact. Touches LRU for custom facts."""
        with self._access() as facts:
            if key in facts and key not in _PINNED_KEYS:
                self._custom_facts_lru = self._custom_order(facts)
                self._custom_facts_lru.move_to_end(key)
            return facts.get(key, default)

    def delete(self, key: str) -> bool:
        """Return False only for an absent key. Failed publication raises OSError."""
        with self._access(write=True) as facts:
            if key not in facts:
                return False
            del facts[key]
            return True

    def forget_custom(self, text: str) -> bool:
        """Match and delete together so a reused key cannot delete a different fact."""
        with self._access(write=True) as facts:
            for key, value in facts.items():
                if key.startswith("custom_fact_") and text.lower() in str(value).lower():
                    del facts[key]
                    return True
            return False

    def get_all(self) -> dict[str, Any]:
        """Return a snapshot of the stored facts."""
        with self._access() as facts:
            return facts

    def add_learned_facts(self, facts: list[str], quarantined: list[str] = ()) -> int:  # type: ignore[assignment]
        """Keep facts the model picked out of conversation; returns how many were new.

        A fact already known, in either list or as any other stored value,
        is not added again (compared without case). Quarantined facts are
        kept apart and never reach a prompt.
        """
        with self._access(write=True) as current:
            known = {str(v).strip().lower() for v in current.values() if not isinstance(v, list)}
            learned = list(current.get("learned_facts", []))
            held = list(current.get("quarantined_facts", []))
            known |= {f.lower() for f in learned} | {f.lower() for f in held}
            added = 0
            for target, cap, new in ((learned, _MAX_LEARNED_FACTS, facts), (held, _MAX_QUARANTINED_FACTS, quarantined)):
                for fact in new:
                    text = fact.strip()
                    if text and text.lower() not in known:
                        target.append(text)
                        known.add(text.lower())
                        added += target is learned
                del target[:-cap]
            if learned == current.get("learned_facts", []) and held == current.get("quarantined_facts", []):
                return 0
            current["learned_facts"], current["quarantined_facts"] = learned, held
            return added

    def get_summary(self, max_chars: int = 500) -> str:
        """Return a natural language summary of known user facts.

        This gets injected into the LLM system prompt so the assistant
        can refer to the user by name and remember their preferences,
        goals, relationships, and frequently discussed topics.

        Nickname takes precedence over name for addressing.
        """
        facts = self.get_all()

        if not facts:
            return ""

        parts = []

        # Identity - nickname takes priority over name for addressing
        if "nickname" in facts:
            parts.append(
                f"ALWAYS address the user as {facts['nickname']}, "
                f"not by their full name."
            )
        if "name" in facts:
            parts.append(f"The user's name is {facts['name']}.")
        if "preferred_language" in facts:
            parts.append(f"They prefer to speak in {facts['preferred_language']}.")
        if "code_mixing" in facts:
            cm = facts["code_mixing"]
            if cm == "hinglish":
                parts.append("They prefer Hindi-English code-mixing (Hinglish).")
            elif cm == "english":
                parts.append("They prefer pure English - no Hindi mixing.")
        if "location" in facts:
            parts.append(f"They are located in {facts['location']}.")
        if "occupation" in facts:
            parts.append(f"They work as a {facts['occupation']}.")
        if "age" in facts:
            parts.append(f"They are {facts['age']} years old.")

        # Goals and projects
        if "current_goal" in facts:
            parts.append(f"Their current goal is: {facts['current_goal']}.")
        if "current_project" in facts:
            parts.append(f"They're currently working on: {facts['current_project']}.")

        # Personal context
        if "hobbies" in facts:
            parts.append(f"Their hobbies include: {facts['hobbies']}.")
        if "interests" in facts:
            parts.append(f"They're interested in: {facts['interests']}.")
        if "friends" in facts:
            parts.append(f"Friends/people they mention: {facts['friends']}.")
        if "family" in facts:
            parts.append(f"Family context: {facts['family']}.")

        # Preferences
        if "communication_style" in facts:
            parts.append(f"They prefer a {facts['communication_style']} communication style.")

        # Any other facts (custom facts, etc.)
        for k, v in facts.items():
            if k not in _SUMMARY_SKIP_KEYS:
                parts.append(f"They mentioned: {k} = {v}.")

        # Learned from conversation. Last, so the explicit facts above win
        # the max_chars budget; newest first within it.
        learned = facts.get("learned_facts") or []
        if learned:
            recent = list(reversed(learned[-_LEARNED_FACTS_IN_SUMMARY:]))
            parts.append("From earlier conversations: " + "; ".join(recent) + ".")

        summary = " ".join(parts)
        return summary[:max_chars]

# Module-level singleton - shared across the whole app
_user_memory: UserMemory | None = None
_user_memory_lock = threading.Lock()


def get_user_memory() -> UserMemory:
    """Return the global UserMemory instance (lazy init, thread-safe).

    FIX: previously a bare `if _user_memory is None: _user_memory = ...`
    with no lock at all - a real race if ever called from concurrent tasks
    (this module's own docstring anticipates "two tasks extracting facts at
    once"). Added double-checked locking, matching
    reaction_rules.get_reaction_rules()'s already-fixed pattern.
    """
    global _user_memory
    if _user_memory is None:
        with _user_memory_lock:
            if _user_memory is None:
                _user_memory = UserMemory()
    return _user_memory

# ── Module-level constants ────────────────────────────────────────────────

# PINNED KEYS - identity and preference keys that are NEVER LRU-evicted.
# "It forgot my name" is far worse than losing an old miscellaneous fact.
_PINNED_KEYS = frozenset({
    "nickname", "name", "preferred_language", "location", "occupation",
    "age", "current_goal", "current_project", "hobbies", "interests",
    "friends", "family", "communication_style", "code_mixing",
    "learned_facts", "quarantined_facts",
})

#: Facts the model picked out of conversation, newest last; the oldest go
#: first once there are this many. Quarantined ones (flagged by the injection
#: scanner) are kept for inspection only and never reach a prompt.
_MAX_LEARNED_FACTS = 50
_MAX_QUARANTINED_FACTS = 20
#: How many learned facts the prompt summary carries, newest first.
_LEARNED_FACTS_IN_SUMMARY = 8

# Maximum number of custom (non-pinned) facts before LRU eviction
_MAX_CUSTOM_FACTS = 100

# Keys handled explicitly by get_summary() - hoisted from per-call set creation
_SUMMARY_SKIP_KEYS = frozenset({
    "nickname", "name", "preferred_language", "code_mixing",
    "location", "occupation", "age",
    "current_goal", "current_project", "hobbies", "interests",
    "friends", "family", "communication_style",
    "learned_facts", "quarantined_facts",
    "__forget__",  # never actually stored (see set()'s guard) - belt & suspenders
})

# Keys where values should MERGE instead of overwrite.
# "I love hiking" + "I love photography" → "hiking, photography"
# This is what Alexa+ and ChatGPT do - accumulate, don't replace.
_MERGEABLE_KEYS = frozenset({"hobbies", "interests", "friends"})

# Separator pattern for splitting merged values
_SPLIT_RE = re.compile(r"\s*(?:,|\band\b)\s*", re.I)


def _merge_values(existing: str, new: str) -> str:
    """Merge two fact values, deduplicating entries.

    'hiking' + 'photography' → 'hiking, photography'
    'hiking, photography' + 'hiking' → 'hiking, photography' (no dupe)
    """
    old_parts = [p.strip().lower() for p in _SPLIT_RE.split(str(existing)) if p.strip()]
    # new values are split and deduplicated in the loop below
    # Preserve original case from existing, add new ones
    seen = set(old_parts)
    merged = [p.strip() for p in _SPLIT_RE.split(str(existing)) if p.strip()]
    for part in _SPLIT_RE.split(str(new)):
        part = part.strip()
        if part and part.lower() not in seen:
            merged.append(part)
            seen.add(part.lower())
    return ", ".join(merged)

# Verbs that ask for something in THIS turn rather than name an aim the user
# is working toward. "I want to learn Spanish" is a goal; "I want to know what
# time it is" is a question. Without this distinction `i want to (.+)` stored
# the question as the user's current_goal (a pinned key that is never
# evicted), and the orchestrator then spoke "Love that. I'll remember you're
# working toward know what time it is" INSTEAD of the answer it had just
# spent 45 seconds generating. Deliberately narrow: "learn", "understand",
# "speak", "see" and "play" stay goals, because "I want to learn Spanish",
# "I want to speak French" and "I want to see Japan" are exactly the aims
# this key exists for.
_REQUEST_VERBS = (
    r"know|ask|find\s+out|figure\s+out|check|confirm|verify|look\s+up|search|"
    r"google|hear|tell|say|talk|discuss"
)

# Objects that point at something in the conversation, not at a durable fact
# about the user. "I love you", "I like that", "I'm working on it" were each
# stored as a hobby or a project, and the pinned key kept the pronoun forever.
_DEICTIC_OBJECTS = r"you|it|that|this|them|him|her|those|these|how|what|when"

# Precompiled regex patterns for fact extraction.
# Previously: 22 raw strings compiled by re.search() on EVERY call.
# Now: compiled once at import time. re.compile() returns a cached Pattern
# object - subsequent .search() calls skip the compile step entirely.
#
# Every pattern now starts at a word boundary. Without it "i like" matched
# inside "Hi like the new song?" and "i want to" inside "Delhi want to...",
# because re.search() is happy to start a match mid-word.
_FACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Identity - nickname is DISTINCT from name
    (re.compile(r"\bmy name is (.+)", re.I), "name"),
    # "call me" is also how people ask for a callback. "call me back in ten
    # minutes" and "call me later" were stored as the user's nickname, and
    # every later reply opened with "Alright back in ten minutes!".
    (re.compile(
        r"\bcall me (?!(?:back|later|when|if|at|in|on|tomorrow|tonight|after|before|up|a|an|the)\b)(.+)",
        re.I,
    ), "nickname"),  # "call me" → nickname, not name
    # FIX: previously `i(?:'m| am) (.+?) (?:and|,|\.)` with an unconstrained
    # capture group - this ran BEFORE current_goal/current_project/
    # interests/age below, so ANY "I am <anything> and/,/." sentence
    # ("I am trying to lose weight and get fit", "I am so tired and need
    # rest") matched HERE first and got stored as the user's `name` (a
    # PINNED, never-evicted key) instead of falling through to the pattern
    # that actually applied. Now requires the captured span to look like a
    # proper noun (1-3 capitalized words) via a scoped case-sensitive group,
    # so free-form clauses (which are virtually never Title-Cased) no
    # longer qualify. Depends on STT preserving name capitalization; if it
    # doesn't, "my name is X" (unconstrained, above) still works.
    (re.compile(r"\b(?i:i(?:'m| am)) ([A-Z][a-zA-Z]*(?:\s[A-Z][a-zA-Z]*){0,2})(?:\s+and\b|,|\.)"), "name"),
    (re.compile(r"\bi live in (.+)", re.I), "location"),
    (re.compile(r"\bi(?:'m| am) from (.+)", re.I), "location"),
    (re.compile(r"\bi work as (?:a |an )?(.+)", re.I), "occupation"),
    # The number must be an age, not a quantity: "(years old)" or the end of
    # the clause. `(\d+)(?: years old)?` stored "I'm 25 minutes late" as age
    # 25, a pinned key the companion prompt then repeated back to the user.
    (re.compile(r"\bi(?:'m| am) (\d{1,3})(?:\s+years?\s+old\b|(?=\s*(?:[.,!?;]|$|and\b)))", re.I), "age"),
    # Code-mixing preference
    (re.compile(r"\btalk to me in (?:only )?english(?:\s+only)?", re.I), "code_mixing_english"),
    (re.compile(r"\b(?:talk|speak) (?:to me )?in hinglish", re.I), "code_mixing_hinglish"),
    (re.compile(r"\b(?:talk|speak) (?:to me )?in hindi", re.I), "code_mixing_hinglish"),
    # Hindi-phrased code-mixing preferences
    (re.compile(r"\bhinglish mein (?:baat|baat kar|bol)", re.I), "code_mixing_hinglish"),
    (re.compile(r"\bhindi mein (?:baat|baat kar|bol)", re.I), "code_mixing_hinglish"),
    (re.compile(r"\b(?:sirf |only )?english mein (?:baat|baat kar|bol)", re.I), "code_mixing_english"),
    (re.compile(r"\bsirf english", re.I), "code_mixing_english"),
    # Goals and projects - BEFORE the generic "I am a ..." occupation pattern.
    # The two open-ended goal patterns skip request verbs (see _REQUEST_VERBS).
    # re.search() then keeps scanning, so "I want to know the time and I want
    # to learn Spanish" still finds the real goal in the second clause.
    (re.compile(r"\bmy goal is (?:to )?(.+)", re.I), "current_goal"),
    (re.compile(rf"\bi(?:'m| am) trying to (?!(?:{_REQUEST_VERBS})\b)(.+)", re.I), "current_goal"),
    (re.compile(rf"\bi want to (?!(?:{_REQUEST_VERBS})\b)(.+)", re.I), "current_goal"),
    (re.compile(rf"\bi(?:'m| am) (?:currently )?working on (?!(?:{_DEICTIC_OBJECTS})\b)(.+)", re.I), "current_project"),
    (re.compile(r"\bmy (?:current )?project is (.+)", re.I), "current_project"),
    (re.compile(r"\bi(?:'m| am) building (.+)", re.I), "current_project"),
    # Hobbies, interests, and preferences - BEFORE the generic occupation
    # fallback, because "I am into X" and "I am interested in X" would
    # otherwise match the generic "I am ..." occupation pattern.
    (re.compile(rf"\bi (?:love|enjoy|like) (?!(?:{_DEICTIC_OBJECTS})\b)(.+)", re.I), "hobbies"),
    (re.compile(r"\bmy hobb(?:y|ies) (?:is|are|include) (.+)", re.I), "hobbies"),
    (re.compile(r"\bi(?:'m| am) (?:into|interested in) (.+)", re.I), "interests"),
    (re.compile(r"\bi prefer (?:a )?(.+?) (?:language|lang)", re.I), "preferred_language"),
    # "I speak to my mom every day" is not a language. Only "I speak <X>".
    (re.compile(r"\bi speak (?!(?:to|with|about|up)\b)(.+)", re.I), "preferred_language"),
    (re.compile(r"\bi prefer (?:a )?(.+?) (?:tone|style|approach)", re.I), "communication_style"),
    # Generic occupation - LAST of the "I am ..." patterns (catch-all).
    # FIX: the article `(?:a |an )?` was optional, so any otherwise-
    # unmatched "I am <filler>" ("I am fine", "I am good", "I am here")
    # was stored as occupation. Made the article required - real
    # occupation statements are almost always phrased with one ("I am a
    # teacher"), filler almost never is. "I'm a bit tired" and "I am a
    # little confused" still slipped through the article, so degree words
    # are excluded as well.
    (re.compile(r"\bi(?:'m| am) (?:a|an) (?!(?:bit|little|lot|tad)\b)(.+?)(?:\s+and|\s*$)", re.I), "occupation"),
    # Relationships. The value must be a name, for the same reason as the
    # "I am <Name>" pattern above: `my wife (?:is )?(.+)` stored "my wife is
    # angry with me" as family = "angry with me", and `my friend is (.+)`
    # stored "my friend is sick" as friends = "sick". Case-sensitive name
    # group, so this depends on STT capitalizing names.
    (re.compile(r"\b(?i:my (?:best )?friends? (?:is|are)) ([A-Z][a-zA-Z]*(?:(?:\s|,\s*|\s+and\s+)[A-Z][a-zA-Z]*)*)"), "friends"),
    (re.compile(r"\b(?i:my (?:wife|husband|partner|girlfriend|boyfriend) (?:is )?(?:named |called )?)([A-Z][a-zA-Z]*(?:\s[A-Z][a-zA-Z]*)?)"), "family"),
    (re.compile(r"\b(?i:my (?:mom|mother|dad|father|sister|brother) (?:is )?(?:named |called )?)([A-Z][a-zA-Z]*(?:\s[A-Z][a-zA-Z]*)?)"), "family"),
]

# Keys produced by a command ("talk to me in English"), not by the user
# describing themselves. A command phrased as a question ("can you talk to me
# in Hindi?") is still a command, so these skip the question check below.
_COMMAND_KEYS = frozenset({"code_mixing_english", "code_mixing_hinglish"})

# A clause that opens with a question word or an inverted auxiliary is asking,
# not telling. "Can I speak to Rahul?" was stored as preferred_language = "to
# Rahul" and "Do you think I like her?" as hobbies = "her".
_INTERROGATIVE_OPENER_RE = re.compile(
    r"^\s*(?:(?:and|but|so|also|then|okay|ok)\s+)*"
    r"(?:what|who|whom|whose|where|when|why|how|which|can|could|do|does|did|"
    r"should|shall|will|would|is|are|am|was|were|may|might|have|has)\b",
    re.I,
)
_CLAUSE_BREAK_RE = re.compile(r"[.?!,;]")

# Where a captured value stops. `(.+)` ran to the end of the transcript, so
# "I live in Mumbai, what is the weather there?" stored location = "Mumbai,
# what is the weather there" and "I want to learn Spanish. What's the
# weather?" stored the second sentence inside the goal. A value ends at the
# end of its sentence, at a following clause that asks a question, or at a
# following clause with its own "I" as the subject.
_VALUE_END_RE = re.compile(
    r"[.?!;](?=\s|$)"
    r"|,?\s+(?:and|but)\s+(?:also\s+)?i(?:'m|'d|'ll|'ve|\s)"
    r"|,\s*(?:(?:and|but|so)\s+)?(?:what|who|where|when|why|how|which|can|could|"
    r"do|does|did|should|will|would|is|are)\b",
    re.I,
)


def _in_question_clause(text: str, match_start: int) -> bool:
    """Return True if the clause holding *match_start* is a question."""
    clause_start = 0
    for brk in _CLAUSE_BREAK_RE.finditer(text, 0, match_start):
        clause_start = brk.end()
    return bool(_INTERROGATIVE_OPENER_RE.match(text[clause_start:match_start]))


def _bound_value(value: str) -> str:
    """Cut a captured value where its own clause ends."""
    end = _VALUE_END_RE.search(value)
    if end:
        value = value[:end.start()]
    return value.strip().rstrip(".,!?")


# Patterns for explicit "remember" / "forget" commands
_REMEMBER_RE = re.compile(
    r"(?:remember|yaad\s+rakh)\s+(?:that\s+|ki\s+)?(.+)", re.I
)
_FORGET_RE = re.compile(
    r"(?:forget|bhool\s+ja)\s+(?:that\s+|ki\s+)?(.+)", re.I
)

_CUSTOM_FACT_KEY_RE = re.compile(r"custom_fact_(\d+)$")


def _next_custom_fact_key(existing: dict[str, Any]) -> str:
    """Return the next unused key for this snapshot."""
    max_n = 0
    for k in existing:
        m = _CUSTOM_FACT_KEY_RE.match(k)
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"custom_fact_{max_n + 1}"


_LEARN_PROMPT = (
    "Read one exchange between a user and their voice assistant. List the lasting facts it "
    "reveals about the user: who they are, what they like or dislike, their plans, projects, "
    "habits, health, people in their life. Leave out small talk, one-off requests, questions, "
    "and anything about the assistant. Write each fact as a short phrase about the user "
    '("training for a marathon in December"). Answer with only a JSON array of strings, '
    "or [] when there is nothing lasting."
)
_MAX_FACTS_PER_TURN = 5
_MAX_FACT_CHARS = 150


def parse_learned_facts(reply: str) -> list[str]:
    """The facts in a model's answer to _LEARN_PROMPT, cleaned and capped.

    Small local models do not always answer with clean JSON: a JSON array
    found anywhere in the reply is used, else the lines written as a list
    ("- ...", "1. ..."). Prose is not taken: a reply like "Nothing lasting
    here." would otherwise be stored as a fact about the owner. Questions
    and lines too long to be a fact are dropped.
    """
    text = (reply or "").strip()
    items: list[str] = []
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            items = [str(x) for x in parsed] if isinstance(parsed, list) else []
        except ValueError:
            items = []
    if not match or (not items and match.group(0).strip() != "[]"):
        marker = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+")
        items = [marker.sub("", line) for line in text.splitlines() if marker.match(line)]
    facts: list[str] = []
    for item in items:
        fact = item.strip().strip("\"'").rstrip(".").strip()
        if (fact and len(fact) <= _MAX_FACT_CHARS and not fact.endswith("?")
                and fact.lower() not in {"[]", "none", "n/a", "null"} and fact not in facts):
            facts.append(fact)
    return facts[:_MAX_FACTS_PER_TURN]


async def learn_facts_from_exchange(complete: Any, model: str, said: str, reply: str) -> tuple[list[str], list[str]]:
    """Ask the model what lasting facts about the owner an exchange revealed; (kept, quarantined).

    complete is LLMRuntime.complete. A fact the injection scanner flags is
    quarantined: what the model read may have come from a web page or the
    clipboard, not from the owner. Never raises; a failed call learns nothing.
    """
    from Agent_Guru.llm.models import CompletionRequest, Message
    from Agent_Guru.llm.security import scan_for_injection

    request = CompletionRequest(
        model=model, temperature=0.0, max_tokens=120,
        messages=[
            Message(role="system", content=_LEARN_PROMPT),
            Message(role="user", content=f"User: {said}\nAssistant: {reply}"),
        ],
    )
    try:
        response = await complete(request)
    except Exception:
        logger.debug("Learning facts from this exchange failed", exc_info=True)
        return [], []
    facts = parse_learned_facts(getattr(response, "content", "") or "")
    kept = [f for f in facts if not scan_for_injection(f)]
    return kept, [f for f in facts if f not in kept]


def extract_user_fact(transcript: str) -> tuple[str, str] | None:
    """Try to extract a user fact from a transcript.

    Covers identity, goals, projects, relationships, hobbies, preferences,
    nickname, code-mixing preference, and generic "remember that X".

    Time:  O(P × T) where P = ~25 patterns (constant), T = transcript length.
           Short-circuits on first match, so average case is much faster.
    Space: O(1) beyond the return value.

    Examples:
        "my name is Suraj" → ("name", "Suraj")
        "call me Chotu" → ("nickname", "Chotu")
        "talk to me in English only" → ("code_mixing", "english")
        "I live in Mumbai" → ("location", "Mumbai")
        "remember that my exam is on Monday" → ("custom_fact_1", "my exam is on Monday")
        "yaad rakh ki meeting 3 baje hai" → ("custom_fact_2", "meeting 3 baje hai")
        "forget that my exam is on Monday" → returns ("__forget__", "my exam is on Monday")

    Returns:
        (key, value) tuple or None if no fact found.
        For "forget" commands: ("__forget__", fact_text) - caller should search
        existing facts for a match and delete. Never pass this straight to
        UserMemory.set() - see its guard against persisting this key.

    """
    t = transcript.strip()

    # Check structured patterns first
    for compiled_pattern, key in _FACT_PATTERNS:
        for m in compiled_pattern.finditer(t):
            # Special handling for code-mixing preference patterns
            if key == "code_mixing_english":
                return "code_mixing", "english"
            if key == "code_mixing_hinglish":
                return "code_mixing", "hinglish"

            if key not in _COMMAND_KEYS and _in_question_clause(t, m.start()):
                continue

            value = _bound_value(m.group(1))
            if 1 < len(value) < 150:
                return key, value

    # Check "forget" commands (before "remember" - "forget that X" is more specific)
    fm = _FORGET_RE.search(t)
    if fm:
        fact_text = fm.group(1).strip().rstrip(".,!?")
        if 2 < len(fact_text) < 300:
            return "__forget__", fact_text

    # Check "remember" / "yaad rakh" commands (generic fact storage)
    rm = _REMEMBER_RE.search(t)
    if rm:
        fact_text = rm.group(1).strip().rstrip(".,!?")
        if 2 < len(fact_text) < 300:
            return _next_custom_fact_key(get_user_memory().get_all()), fact_text

    return None
