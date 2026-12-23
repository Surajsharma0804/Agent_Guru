"""UTF-8 JSON helpers for the reasoning engine."""

import datetime
import json
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import Any

# Older callers can still inspect this flag. Backend selection is no longer configurable.
HAS_ORJSON = False

# Keep the numeric option values used by existing callers without importing a native codec.
_INDENT_2 = 1
_NAIVE_UTC = 2
_OMIT_MICROSECONDS = 8
_SORT_KEYS = 32
_STRICT_INTEGER = 64
_UTC_Z = 128
_APPEND_NEWLINE = 1024
_SUPPORTED = (
    _INDENT_2
    | _NAIVE_UTC
    | _OMIT_MICROSECONDS
    | _SORT_KEYS
    | _STRICT_INTEGER
    | _UTC_Z
    | _APPEND_NEWLINE
)


def _format_temporal(value: datetime.date | datetime.time, option: int) -> str:
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None and option & _NAIVE_UTC:
            value = value.replace(tzinfo=datetime.UTC)
    elif isinstance(value, datetime.time):
        if value.tzinfo is not None:
            raise TypeError("datetime.time must not have tzinfo set")
    else:
        return value.isoformat()

    text = value.isoformat(timespec="seconds" if option & _OMIT_MICROSECONDS else "auto")
    if option & _UTC_Z and text.endswith("+00:00"):
        return text[:-6] + "Z"
    return text


def _default_serializer(obj: Any) -> Any:
    if hasattr(obj, "__dict__"):
        return obj.__dict__
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def dumps(obj: Any, *, default: Callable[[Any], Any] | None = None, option: int = 0) -> bytes:
    """Encode compact UTF-8 JSON. Non-finite floats become null.

    Flags can be combined for indentation (1), naive UTC (2), omitting
    microseconds (8), sorted keys (32), 53-bit integers (64), UTC Z (128)
    and a trailing newline (1024). Unsupported options raise TypeError.
    """
    if type(option) is not int or option & ~_SUPPORTED:
        raise TypeError("Unsupported JSON serialization option")

    convert = _default_serializer if default is None else default
    active: set[int] = set()

    # json's default callback never sees built-in numbers or dictionary keys.
    # Check those values before the encoder can coerce keys or emit invalid JSON.
    def prepare(value: Any) -> Any:
        if value is None or isinstance(value, (str, bool)):
            return value
        if isinstance(value, int):
            if not -(2**63) <= value < 2**64:
                raise TypeError("Integer exceeds 64-bit range")
            if option & _STRICT_INTEGER and abs(value) >= 2**53:
                raise TypeError("Integer exceeds 53-bit range")
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, (datetime.date, datetime.time)):
            return _format_temporal(value, option)
        if isinstance(value, uuid.UUID):
            return str(value)

        identity = id(value)
        if identity in active:
            raise TypeError("Circular reference in JSON data")
        active.add(identity)
        try:
            if isinstance(value, dict):
                if any(not isinstance(key, str) for key in value):
                    raise TypeError("JSON object keys must be strings")
                return {key: prepare(item) for key, item in value.items()}
            if isinstance(value, (tuple, list)):
                return [prepare(item) for item in value]
            if isinstance(value, Enum):
                return prepare(value.value)
            if is_dataclass(value) and not isinstance(value, type):
                return {
                    field.name: prepare(getattr(value, field.name))
                    for field in fields(value)
                    if not field.name.startswith("_")
                }
            return prepare(convert(value))
        finally:
            active.remove(identity)

    indent = 2 if option & _INDENT_2 else None
    text = json.dumps(
        prepare(obj),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=bool(option & _SORT_KEYS),
        indent=indent,
        separators=(",", ": " if indent else ":"),
    )
    if option & _APPEND_NEWLINE:
        text += "\n"
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise TypeError("JSON strings must be valid UTF-8") from exc


def dumps_str(obj: Any, *, default: Callable[[Any], Any] | None = None, option: int = 0) -> str:
    """Return the same JSON as dumps, decoded to text."""
    return dumps(obj, default=default, option=option).decode("utf-8")


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise json.JSONDecodeError("Expected a finite JSON number", token, 0)
    return value


def _check_unicode(value: Any) -> None:
    # The standard decoder accepts escaped lone surrogates that cannot round-trip as UTF-8.
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _check_unicode(item)


def _checked_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # Validate before duplicate keys discard earlier values. Nested objects
    # have already passed through this hook, so only arrays need recursion.
    for key, item in pairs:
        key.encode("utf-8")
        _check_unicode(item)
    return dict(pairs)


def loads(data: bytes | str) -> Any:
    """Read UTF-8 JSON, rejecting invalid Unicode and non-finite numbers."""
    try:
        if isinstance(data, bytes):
            data = data.decode("utf-8")
        elif isinstance(data, str):
            data.encode("utf-8")
        else:
            raise TypeError("Expected UTF-8 bytes or a string")
        escaped = "\\u" in data
        value = json.loads(
            data,
            parse_constant=_finite_float,
            parse_float=_finite_float,
            object_pairs_hook=_checked_object if escaped else None,
        )
        if escaped:
            _check_unicode(value)
        return value
    except UnicodeError as exc:
        raise json.JSONDecodeError("Invalid UTF-8 in JSON", "", 0) from exc


def pretty_dumps(obj: Any, *, default: Callable[[Any], Any] | None = None) -> str:
    """Return JSON indented by two spaces."""
    return dumps_str(obj, default=default, option=_INDENT_2)


dump = dumps
load = loads


def benchmark_serialization(obj: Any, iterations: int = 1000) -> dict[str, int | float]:
    """Measure total seconds and mean milliseconds for the active serializer."""
    start = time.perf_counter()
    for _ in range(iterations):
        dumps(obj)
    elapsed = time.perf_counter() - start
    return {"iterations": iterations, "json_time": elapsed, "json_avg": elapsed / iterations * 1000}


if __name__ == "__main__":
    data = {
        "name": "Agent Guru",
        "version": "1.0.0",
        "timestamp": datetime.datetime.now(tz=datetime.UTC),
        "uuid": uuid.uuid4(),
        "nested": {"values": list(range(100)), "metadata": {"key": "value"}},
    }
    restored = loads(dumps(data))
    results = benchmark_serialization(data)
