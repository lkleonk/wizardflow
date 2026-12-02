"""Values JSON can't hold must neither break the app nor lose the message."""

import datetime
import json
import logging

import pytest

from wizardflow import WizardFlowError
from wizardflow.otel_mapping import canonical_json
from helpers import _new, _read_part


class Message:
    def __str__(self):
        return "hello"


class Unprintable:
    def __str__(self):
        raise RuntimeError("no")


def _payload(client, value):
    with client.workflow() as run:
        with run.node("a") as node:
            node.log_input(value)
    _, messages, _ = _read_part(client.current_path)
    return messages[-1]["steps"][0]["payloads"][0]["value"]


def _cycle():
    value = {"x": 1}
    value["self"] = value
    return value


def _deep():
    value = []
    for _ in range(5000):
        value = [value]
    return value


@pytest.mark.parametrize(
    "value, expected",
    [
        (Message(), "hello"),
        ({"messages": [Message(), "hi", 1]}, {"messages": ["hello", "hi", 1]}),
        (datetime.date(2026, 1, 2), "2026-01-02"),
        ({1}, "{1}"),
        ({(1, 2): "v"}, {"(1, 2)": "v"}),
        (Unprintable(), "<unprintable Unprintable>"),
        (_cycle(), {"x": 1, "self": "<circular reference>"}),
        ("bad " + chr(0xD800), "bad " + chr(92) + "ud800"),
    ],
)
def test_value_is_stored_as_text(tmp_path, value, expected):
    assert _payload(_new(tmp_path, nodes=["a"]), value) == expected


def test_deep_nesting_is_written(tmp_path):
    text = json.dumps(_payload(_new(tmp_path, nodes=["a"]), _deep()))
    # Python 3.14's encoder can hold this depth, so it may be kept whole.
    assert "<nested too deeply>" in text or text == "[" * 5001 + "]" * 5001


def test_shared_value_is_not_a_cycle(tmp_path):
    shared = {"k": 1}
    got = _payload(_new(tmp_path, nodes=["a"]), [shared, shared, Message()])
    assert got == [{"k": 1}, {"k": 1}, "hello"]


def test_app_error_is_not_replaced(tmp_path):
    for mode in ("warn", "raise"):
        client = _new(tmp_path / mode, nodes=["a"], on_error=mode)
        with pytest.raises(ValueError, match="app error"):
            with client.workflow() as run:
                with run.node("a") as node:
                    node.log_input(Message())
                    raise ValueError("app error")
        assert len(_read_part(client.current_path)[1]) == 1


def test_raise_mode_reports_after_writing(tmp_path):
    client = _new(tmp_path, nodes=["a"], on_error="raise")
    client.log_input("m", "a", Message())
    with pytest.raises(WizardFlowError, match="Message"):
        client.end_message("m")
    assert len(_read_part(client.current_path)[1]) == 1


def test_warns_once_per_type(tmp_path, caplog):
    client = _new(tmp_path, nodes=["a"])
    with caplog.at_level(logging.WARNING, logger="wizardflow"):
        for _ in range(3):
            _payload(client, Message())
    assert [r.getMessage() for r in caplog.records] == [
        "Recorded values are not JSON-compatible: ['Message']; stored as text"
    ]


def test_header_meta_and_to_json(tmp_path):
    client = _new(tmp_path, nodes=["a"], meta={"started": datetime.date(2026, 1, 2)})
    _payload(client, "plain")
    header, messages, _ = _read_part(client.current_path)
    assert header["meta"]["started"] == "2026-01-02"
    assert len(messages) == 1
    assert json.loads(client.to_json())["meta"]["started"] == "2026-01-02"


def test_otel_content_accepts_other_values():
    assert canonical_json({"b": Message(), "a": 1}) == '{"a":1,"b":"hello"}'
