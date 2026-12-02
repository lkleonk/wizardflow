"""Failed nodes and messages are visible in the trace."""

import pytest

from wizardflow import WizardFlowError
from wizardflow.errors import MESSAGE_MAX_CHARS
from wizardflow.html import render_html
from wizardflow.markdown import render_markdown
from wizardflow.reader import load_trace_file
from helpers import _FakeOTelBridge, _new, _read_part


class ToolError(RuntimeError):
    pass


TOOL_ERROR = {"type": f"{__name__}.ToolError", "message": "timed out"}

# What langgraph.errors looks like, without importing it.
GraphBubbleUp = type("GraphBubbleUp", (Exception,), {"__module__": "langgraph.errors"})
GraphInterrupt = type("GraphInterrupt", (GraphBubbleUp,), {"__module__": "langgraph.errors"})


def _message(client):
    return _read_part(client.current_path)[1][-1]


def test_escaping_error_marks_step_and_message(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    with pytest.raises(ToolError):
        with client.workflow() as run:
            with run.node("a"):
                raise ToolError("timed out")
    message = _message(client)
    assert message["steps"][0]["error"] == TOOL_ERROR
    assert message["error"] == TOOL_ERROR


def test_retried_node_marks_only_the_failed_step(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    with client.workflow() as run:
        with pytest.raises(ToolError):
            with run.node("a"):
                raise ToolError("timed out")
        with run.node("a") as node:
            node.log_output("ok")
    message = _message(client)
    assert [s.get("error") for s in message["steps"]] == [TOOL_ERROR, None]
    assert "error" not in message


def test_success_writes_no_error_key(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    with client.workflow() as run:
        with run.node("a"):
            pass
    message = _message(client)
    assert "error" not in message and "error" not in message["steps"][0]


def test_error_outside_any_node_marks_the_message(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    with pytest.raises(ToolError):
        with client.workflow():
            raise ToolError("timed out")
    assert _message(client)["error"] == TOOL_ERROR


def test_log_error_marks_a_handled_failure(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    with client.workflow() as run:
        with run.node("a") as node:
            node.log_error(ToolError("timed out"))
            node.log_output("fallback")
    message = _message(client)
    assert message["steps"][0]["error"] == TOOL_ERROR
    assert len(message["steps"][0]["payloads"]) == 1
    assert "error" not in message


def test_log_error_in_the_flat_style(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    client.log_input("m", "a", "x")
    client.log_error("m", "a", "just text")
    client.log_error("fresh", "a", ToolError("timed out"))
    client.end_message("m")
    message = _message(client)
    assert len(message["steps"]) == 1
    assert message["steps"][0]["error"] == {"type": "error", "message": "just text"}
    client.end_message("fresh")
    assert _message(client)["steps"][0]["error"] == TOOL_ERROR


def test_log_error_misuse_follows_on_error(tmp_path):
    client = _new(tmp_path, nodes=["a"], on_error="raise")
    with pytest.raises(WizardFlowError, match="Unknown node"):
        client.log_error("m", "typo", "x")
    client.log("m", "a")
    client.end_message("m")
    with pytest.raises(WizardFlowError, match="already ended"):
        client.log_error("m", "a", "x")
    _new(tmp_path, nodes=["a"], enabled=False).log_error("m", "a", "x")


def test_end_message_error(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    client.log("m", "a")
    client.end_message("m", error=ToolError("timed out"))
    assert _message(client)["error"] == TOOL_ERROR


def test_langgraph_control_flow_is_not_a_failure(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    client._otel = bridge = _FakeOTelBridge()
    seen = []
    original = bridge.end_node
    bridge.end_node = lambda *a, error=None, **k: (seen.append(error), original(*a, **k))
    with pytest.raises(GraphInterrupt):
        with client.workflow() as run:
            with run.node("a"):
                raise GraphInterrupt("approve?")
    message = _message(client)
    assert "error" not in message and "error" not in message["steps"][0]
    assert seen == [None]
    assert [c[-1] for c in bridge.calls if c[0] == "end_workflow"] == [None]


def test_lookalike_outside_langgraph_is_a_failure(tmp_path):
    lookalike = type("GraphBubbleUp", (Exception,), {"__module__": "my_app"})
    client = _new(tmp_path, nodes=["a"])
    with pytest.raises(lookalike):
        with client.workflow():
            raise lookalike("x")
    assert _message(client)["error"]["type"] == "my_app.GraphBubbleUp"


def test_long_and_unprintable_messages(tmp_path):
    class Unprintable(Exception):
        def __str__(self):
            raise RuntimeError("no")

    client = _new(tmp_path, nodes=["a"])
    client.log("m", "a")
    client.end_message("m", error="x" * 10_000)
    assert len(_message(client)["error"]["message"]) == MESSAGE_MAX_CHARS
    client.log("n", "a")
    client.end_message("n", error=Unprintable())
    assert _message(client)["error"]["message"] == ""


def test_md_and_html_show_errors(tmp_path):
    client = _new(tmp_path, nodes=["a"])
    with pytest.raises(ToolError):
        with client.workflow() as run:
            with run.node("a"):
                raise ToolError("<timed out>")
    trace = load_trace_file(client.current_path)
    assert render_markdown(trace).count("ToolError: <timed out>") == 2
    html = render_html(trace)
    assert html.count("ToolError: &lt;timed out&gt;") == 2
    trace["messages"][0]["error"] = "not an object"
    render_markdown(trace), render_html(trace)
