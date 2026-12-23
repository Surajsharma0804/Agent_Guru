"""Public JSON behavior for reasoning utilities."""

import builtins
import json
import runpy
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import Enum
from uuid import UUID

import pytest

from Agent_Guru.reasoning.utils import serialization as codec


def test_import_and_round_trip_do_not_require_a_native_backend(monkeypatch):
    original_import = builtins.__import__

    def check_import(name, *args, **kwargs):
        if name == "orjson":
            pytest.fail("The serializer still attempts to import the native backend")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", check_import)
    module = runpy.run_path(codec.__file__)
    assert module["loads"](module["dumps"]({"count": 3})) == {"count": 3}


def test_compact_utf8_output_and_aliases():
    value = {"text": "नमस्ते 🌍", "items": [1, {"ok": True, "value": None}]}
    text = '{"text":"नमस्ते 🌍","items":[1,{"ok":true,"value":null}]}'
    assert codec.dump is codec.dumps
    assert codec.load is codec.loads
    assert codec.dump(value) == text.encode()
    assert isinstance(codec.dumps(value), bytes)
    assert codec.dumps_str(value) == text
    assert codec.loads(text) == codec.load(text.encode()) == value


def test_indentation_sorting_and_final_newline():
    value = {"z": [1], "a": "café"}
    expected = '{\n  "z": [\n    1\n  ],\n  "a": "café"\n}'
    assert codec.pretty_dumps(value) == expected
    assert codec.dumps(value, option=1) == expected.encode()
    assert codec.dumps_str(value, option=32 | 1024) == '{"a":"café","z":[1]}\n'
    assert (
        codec.dumps_str(value, option=1 | 32 | 1024)
        == json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )


@pytest.mark.parametrize("option", [-1, 4, 16, 1 | 256, 512, 2048, 4096, True, 1.0, "1"])
def test_unsupported_options_are_rejected(option):
    with pytest.raises(TypeError):
        codec.dumps_str({"item": 1}, option=option)


def test_dates_times_and_offset_preservation():
    naive = datetime.fromisoformat("2025-03-04T05:06:07.000008")
    offset = timezone(timedelta(hours=5, minutes=30))
    assert codec.loads(
        codec.dumps([naive, naive.replace(tzinfo=UTC), naive.replace(tzinfo=offset)])
    ) == [
        "2025-03-04T05:06:07.000008",
        "2025-03-04T05:06:07.000008+00:00",
        "2025-03-04T05:06:07.000008+05:30",
    ]
    assert codec.dumps_str(naive, option=2 | 8 | 128) == '"2025-03-04T05:06:07Z"'
    assert (
        codec.dumps_str(naive.replace(tzinfo=offset), option=8 | 128)
        == '"2025-03-04T05:06:07+05:30"'
    )
    assert codec.dumps_str(date(2025, 3, 4)) == '"2025-03-04"'
    assert codec.dumps_str(time(1, 2, 3, 4)) == '"01:02:03.000004"'
    with pytest.raises(TypeError):
        codec.dumps(time(1, tzinfo=UTC))


def test_dataclass_fields_and_uuid_take_precedence_over_custom_default():
    class State(Enum):
        READY = "ready"

    @dataclass(slots=True)
    class Entry:
        identifier: UUID
        state: State
        _internal: str

    value = Entry(UUID(int=1), State.READY, "omit")
    assert codec.dumps_str(value, default=lambda _: "other") == (
        '{"identifier":"00000000-0000-0000-0000-000000000001","state":"ready"}'
    )


def test_custom_objects_and_nested_callback_results():
    class Record:
        def __init__(self):
            self.count = 2

    record = Record()
    assert codec.dumps(record) == b'{"count":2}'
    assert (
        codec.dumps(record, default=lambda obj: {"items": [obj.count, float("inf")]})
        == b'{"items":[2,null]}'
    )
    assert codec.pretty_dumps(record, default=lambda obj: obj.count) == "2"


def test_conversion_error_propagates():
    def broken(_):
        raise ValueError("conversion failed")

    with pytest.raises(ValueError, match="conversion failed"):
        codec.dumps(object(), default=broken)


def test_integer_boundaries():
    for number in (-(2**63), 2**64 - 1):
        assert codec.loads(codec.dumps(number)) == number
    for number in (-(2**63) - 1, 2**64):
        with pytest.raises(TypeError):
            codec.dumps({"n": number})
    assert codec.dumps(2**53 - 1, option=64) == b"9007199254740991"
    with pytest.raises(TypeError):
        codec.dumps([2**53], option=64)
    assert codec.loads("18446744073709551617") == 2**64 + 1


def test_nonfinite_numbers_become_null_even_when_nested():
    assert (
        codec.dumps([float("nan"), {"values": (float("inf"), -float("inf"))}])
        == b'[null,{"values":[null,null]}]'
    )


@pytest.mark.parametrize(
    "text",
    [
        b'"\xff"',
        b"\xff\xfe1\x00",
        "{",
        "[1,]",
        "NaN",
        "Infinity",
        "-Infinity",
        "1e999",
        r'{"key":["\ud800"]}',
        r'{"\udfff":0}',
        '"\ud800"',
    ],
)
def test_invalid_documents_are_rejected(text):
    with pytest.raises(json.JSONDecodeError):
        codec.loads(text)


def test_unicode_escape_round_trip():
    assert codec.loads(r'"\ud83c\udf0d"') == "🌍"
    assert codec.loads(r'"\\ud800"') == r"\ud800"
    with pytest.raises(TypeError):
        codec.dumps("\ud800")


def test_overwritten_values_still_have_to_be_valid_unicode():
    assert codec.loads('{"name":"old","name":"new"}') == {"name": "new"}
    with pytest.raises(json.JSONDecodeError):
        codec.loads(r'{"name":"\ud800","name":"new"}')


@pytest.mark.parametrize("value", [object(), b"abc", {1: "value"}, {"a", "b"}])
def test_unsupported_values_raise_type_error(value):
    with pytest.raises(TypeError):
        codec.dumps(value)


def test_circular_inputs_fail_but_shared_values_are_allowed():
    child = {"count": 1}
    assert codec.loads(codec.dumps([child, child])) == [child, child]
    cycle: list[object] = []
    cycle.append(cycle)
    with pytest.raises(TypeError):
        codec.dumps(cycle)


def test_deeply_nested_round_trip():
    value: object = "leaf"
    for _ in range(128):
        value = [value]
    assert codec.loads(codec.dumps(value)) == value


def test_benchmark_reports_only_the_active_backend():
    result = codec.benchmark_serialization({"value": 42}, iterations=2)
    assert set(result) == {"iterations", "json_time", "json_avg"}
    assert result["iterations"] == 2
    assert result["json_avg"] == result["json_time"] / 2 * 1000
