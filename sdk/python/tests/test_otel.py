"""Tests for the optional OTel bridge and transport-neutral mapper."""

import json
from types import SimpleNamespace

import pytest

from wizardflow.otel import OTelBridge, OTelConfigurationError, create_otel_bridge
from wizardflow.otel_mapping import (
    map_graph_event,
    map_node_attributes,
    split_otel_attributes,
)


class Span:
    def __init__(self, name):
        self.name = name
        self.attributes = {}
        self.events = []
        self.end_time = None

    def set_attribute(self, name, value):
        self.attributes[name] = value

    def add_event(self, name, attributes=None):
        self.events.append((name, attributes))

    def end(self, end_time):
        self.end_time = end_time


class Tracer:
    def __init__(self):
        self.spans = []
        self.calls = []

    def start_span(self, name, **kwargs):
        span = Span(name)
        span.attributes.update(kwargs.get("attributes", {}))
        self.spans.append(span)
        self.calls.append((name, kwargs, span))
        return span


def test_missing_otel_package_has_direct_install_command(monkeypatch):
    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr("wizardflow.otel.import_module", missing)
    with pytest.raises(OTelConfigurationError, match=r'pip install "wizardflow\[otel\]"'):
        create_otel_bridge()


def test_existing_configuration_uses_global_tracer_without_sdk(monkeypatch):
    tracer = object()

    def load(name):
        assert name == "opentelemetry.trace"
        return SimpleNamespace(get_tracer=lambda instrument: tracer)

    monkeypatch.setattr("wizardflow.otel.import_module", load)
    bridge = create_otel_bridge()
    assert bridge._tracer is tracer
    assert bridge._provider is None


def test_endpoint_uses_private_provider_without_setting_global(monkeypatch):
    tracer = object()
    exporter = object()
    processor = object()

    class Provider:
        def __init__(self, *, resource=None):
            self.processors = []
            self.resource = resource

        def add_span_processor(self, value):
            self.processors.append(value)

        def get_tracer(self, name):
            return tracer

    global_trace = SimpleNamespace(
        set_tracer_provider=lambda provider: pytest.fail("global provider replaced")
    )
    modules = {
        "opentelemetry.trace": global_trace,
        "opentelemetry.sdk.trace": SimpleNamespace(TracerProvider=Provider),
        "opentelemetry.sdk.resources": SimpleNamespace(
            Resource=SimpleNamespace(create=lambda attributes: attributes)
        ),
        "opentelemetry.sdk.trace.export": SimpleNamespace(
            BatchSpanProcessor=lambda value: processor
        ),
        "opentelemetry.exporter.otlp.proto.http.trace_exporter": SimpleNamespace(
            OTLPSpanExporter=lambda endpoint: exporter
        ),
    }
    monkeypatch.setattr("wizardflow.otel.import_module", modules.__getitem__)
    bridge = create_otel_bridge(
        "http://collector:4318/v1/traces", project_name="consultant"
    )
    assert bridge._tracer is tracer
    assert bridge._provider.processors == [processor]
    assert bridge._provider.resource == {
        "openinference.project.name": "consultant"
    }


def test_mapper_uses_genai_only_for_known_kind_and_semantics():
    payloads = [
        {"label": "input", "value": {"prompt": "hi"}, "semanticType": "input"},
        {
            "label": "model_parameters",
            "value": {"model": "gpt-5", "temperature": 0.7},
            "semanticType": "model_parameters",
        },
        {
            "label": "usage",
            "value": {"inputTokens": 12, "outputTokens": 3},
            "semanticType": "usage",
        },
        {"label": "output", "value": "hello", "semanticType": "output"},
    ]
    attrs = map_node_attributes(
        message_id="m1",
        node_id="model",
        kind="llm",
        payloads=payloads,
        include_content=True,
    )
    assert attrs["gen_ai.request.model"] == "gpt-5"
    assert attrs["gen_ai.request.temperature"] == 0.7
    assert attrs["gen_ai.usage.input_tokens"] == 12
    assert json.loads(attrs["gen_ai.input.messages"])[0]["role"] == "user"
    assert json.loads(attrs["gen_ai.output.messages"])[0]["role"] == "assistant"
    assert "gen_ai.operation.name" not in attrs
    assert not any(name.startswith("input.value") for name in attrs)

    generic = map_node_attributes(
        message_id="m1",
        node_id="python",
        kind="generic",
        payloads=payloads,
        include_content=True,
    )
    assert "gen_ai.request.model" not in generic
    assert generic["wizardflow.model_parameter.model"] == "gpt-5"
    assert generic["wizardflow.usage.input_tokens"] == 12
    assert generic["wizardflow.input.encoding"] == "json"


@pytest.mark.parametrize(
    ("kind", "operation"),
    [
        ("agent", "invoke_agent"),
        ("tool", "execute_tool"),
        ("retriever", "retrieval"),
        ("embedding", "embeddings"),
    ],
)
def test_standard_operations_are_emitted_only_where_defined(kind, operation):
    attrs = map_node_attributes(
        message_id="m1", node_id="node", kind=kind, payloads=[]
    )
    assert attrs["gen_ai.operation.name"] == operation


@pytest.mark.parametrize("kind", ["generic", "llm", "reranker"])
def test_ambiguous_or_unsupported_kinds_do_not_invent_operations(kind):
    attrs = map_node_attributes(
        message_id="m1", node_id="node", kind=kind, payloads=[]
    )
    assert "gen_ai.operation.name" not in attrs


def test_generic_logs_preserve_scalars_duplicates_and_explicit_opt_out():
    attrs = map_node_attributes(
        message_id="m1",
        node_id="a",
        kind="generic",
        payloads=[
            {"label": "Confidence", "value": 0.91},
            {"label": "confidence", "value": 0.92},
            {"label": "nested", "value": {"x": 1}},
            {"label": "private", "value": True, "exportToOtel": False},
        ],
        include_content=False,
    )
    assert attrs["wizardflow.payload.confidence"] == 0.91
    assert attrs["wizardflow.payload.confidence.1"] == 0.92
    assert "wizardflow.payload.nested" not in attrs
    assert "wizardflow.payload.private" not in attrs
    assert "wizardflow.payload.count" not in attrs


def test_generic_log_can_use_an_exact_application_owned_attribute(caplog):
    attrs = map_node_attributes(
        message_id="m1",
        node_id="a",
        kind="generic",
        payloads=[
            {"label": "score", "value": 0.91, "otelAttribute": "app.main.score"},
            {
                "label": "old",
                "value": {"large": "value"},
                "otelAttribute": "app.replaced",
            },
            {"label": "new", "value": "final", "otelAttribute": "app.replaced"},
            {
                "label": "custom",
                "value": "allowed",
                "otelAttribute": "wizardflow.custom.value",
            },
        ],
        include_content=True,
    )
    assert attrs["app.main.score"] == 0.91
    assert attrs["app.replaced"] == "final"
    assert attrs["wizardflow.custom.value"] == "allowed"
    assert "app.replaced.encoding" not in attrs
    assert "last value wins" in caplog.text


def test_explicit_gen_ai_attribute_overrides_automatic_semantic_mapping():
    attrs = map_node_attributes(
        message_id="m1",
        node_id="model",
        kind="llm",
        payloads=[
            {
                "label": "model_parameters",
                "value": {"model": "automatic"},
                "semanticType": "model_parameters",
            },
            {
                "label": "provider_model",
                "value": "explicit",
                "otelAttribute": "gen_ai.request.model",
            },
        ],
    )
    assert attrs["gen_ai.request.model"] == "explicit"


def test_semantic_content_otel_attribute_is_additive():
    attrs = map_node_attributes(
        message_id="m1",
        node_id="model",
        kind="llm",
        payloads=[
            {"label": "input", "value": "question", "semanticType": "input",
             "otelAttribute": "input.value"},
            {"label": "output", "value": {"answer": 42}, "semanticType": "output",
             "otelAttribute": "output.value"},
        ],
        include_content=True,
    )
    # The automatic GenAI projection is kept...
    assert json.loads(attrs["gen_ai.input.messages"])[0]["parts"][0]["content"] == "question"
    assert "gen_ai.output.messages" in attrs
    # ...and the value is additionally exported under the exact key.
    assert attrs["input.value"] == "question"
    assert attrs["output.value"] == '{"answer":42}'
    assert attrs["output.value.encoding"] == "json"


def test_semantic_content_otel_attribute_follows_content_switch_and_bounds():
    payloads = [
        {"label": "input", "value": "a long question", "semanticType": "input",
         "otelAttribute": "input.value"},
    ]
    disabled = map_node_attributes(
        message_id="m1", node_id="model", kind="llm",
        payloads=payloads, include_content=False,
    )
    assert "input.value" not in disabled
    bounded = map_node_attributes(
        message_id="m1", node_id="model", kind="llm",
        payloads=payloads, include_content=True, content_max_bytes=6,
    )
    assert bounded["input.value"] == "a long"
    assert bounded["input.value.truncated"] is True


def test_semantic_content_otel_attribute_last_write_wins_and_rejects_protected(caplog):
    attrs = map_node_attributes(
        message_id="m1",
        node_id="a",
        kind="generic",
        payloads=[
            {"label": "output", "value": "first", "semanticType": "output",
             "otelAttribute": "app.answer"},
            {"label": "output", "value": "second", "semanticType": "output",
             "otelAttribute": "app.answer"},
            {"label": "input", "value": "x", "semanticType": "input",
             "otelAttribute": "wizardflow.node.id"},
            {"label": "input", "value": "hidden", "semanticType": "input",
             "otelAttribute": "app.hidden", "exportToOtel": False},
        ],
        include_content=True,
    )
    assert attrs["app.answer"] == "second"
    assert attrs["wizardflow.node.id"] == "a"
    assert "app.hidden" not in attrs
    assert "last value wins" in caplog.text
    assert "Ignoring invalid otelAttribute" in caplog.text


def test_custom_attribute_keeps_content_gating_and_rejects_reserved_file_input(caplog):
    attrs = map_node_attributes(
        message_id="m1",
        node_id="a",
        kind="generic",
        payloads=[
            {"label": "nested", "value": {"x": 1}, "otelAttribute": "app.nested"},
            {"label": "attack", "value": "x", "otelAttribute": "wizardflow.node.id"},
        ],
        include_content=False,
    )
    assert "app.nested" not in attrs
    assert attrs["wizardflow.node.id"] == "a"
    assert "Ignoring invalid otelAttribute" in caplog.text


def test_semantic_projection_is_last_write_wins():
    attrs = map_node_attributes(
        message_id="m1",
        node_id="model",
        kind="llm",
        payloads=[
            {"label": "input", "value": "old", "semanticType": "input"},
            {"label": "input", "value": "new", "semanticType": "input"},
            {
                "label": "model_parameters",
                "value": {"model": "old", "temperature": 0.1},
                "semanticType": "model_parameters",
            },
            {
                "label": "model_parameters",
                "value": {"model": "new"},
                "semanticType": "model_parameters",
            },
            {
                "label": "usage",
                "value": {"inputTokens": 1},
                "semanticType": "usage",
            },
            {
                "label": "usage",
                "value": {"inputTokens": 2},
                "semanticType": "usage",
            },
        ],
        include_content=True,
    )
    assert json.loads(attrs["gen_ai.input.messages"])[0]["parts"][0]["content"] == "new"
    assert attrs["gen_ai.request.model"] == "new"
    assert attrs["gen_ai.request.temperature"] == 0.1
    assert attrs["gen_ai.usage.input_tokens"] == 2


def test_content_is_deterministic_and_utf8_bounded():
    attrs = map_node_attributes(
        message_id="m1",
        node_id="a",
        kind="generic",
        payloads=[{"label": "data", "value": {"z": "🙂🙂", "a": 1}}],
        include_content=True,
        content_max_bytes=10,
    )
    value = attrs["wizardflow.payload.data"]
    assert len(value.encode("utf-8")) <= 10
    assert attrs["wizardflow.payload.data.truncated"] is True
    assert attrs["wizardflow.payload.data.encoding"] == "json"


def test_graph_event_is_canonical_and_oversize_is_summarized():
    graph = map_graph_event([{"id": "b"}, {"id": "a"}], [{"target": "b", "source": "a"}])
    assert json.loads(graph["wizardflow.graph.nodes"]) == [{"id": "b"}, {"id": "a"}]
    assert graph["wizardflow.graph.node_count"] == 2

    omitted = map_graph_event([{"id": "long-value"}], [], max_bytes=5)
    assert omitted["wizardflow.graph.omitted"] is True
    assert len(omitted["wizardflow.graph.content_hash"]) == 64
    assert "wizardflow.graph.nodes" not in omitted


def test_bridge_creates_root_parent_context_graph_event_and_resolved_times():
    tracer = Tracer()
    trace_api = SimpleNamespace(set_span_in_context=lambda span: ("parent", span))
    bridge = OTelBridge(tracer, trace_api=trace_api, export_graph=True)
    bridge.start_run(
        "2026-09-15T10:00:00.000Z", "run", [{"id": "a"}], []
    )
    bridge.start_node(
        "m1", "a", "agent", "2026-09-15T10:00:01.000Z", "run"
    )
    bridge.end_node(
        "m1",
        "a",
        "agent",
        "2026-09-15T10:00:02.000Z",
        [
            {"label": "confidence", "value": 1},
            {"label": "score", "value": 0.9, "otelAttribute": "app.score"},
        ],
        {"ok": True, "unsafe": {"x": 1}},
    )
    root, node = tracer.spans
    assert root.events[0][0] == "wizardflow.graph"
    assert tracer.calls[1][1]["context"] == ("parent", root)
    assert node.attributes["gen_ai.operation.name"] == "invoke_agent"
    assert node.attributes["wizardflow.payload.confidence"] == 1
    assert node.attributes["app.score"] == 0.9
    assert "wizardflow.message.meta.unsafe" not in node.attributes
    assert node.end_time > tracer.calls[1][1]["start_time"]


def test_workflow_scope_creates_independent_roots_for_overlapping_messages():
    tracer = Tracer()
    trace_api = SimpleNamespace(set_span_in_context=lambda span: ("parent", span))
    bridge = OTelBridge(tracer, trace_api=trace_api)
    bridge.start_run(
        "2026-09-15T10:00:00.000Z", "agent", [{"id": "a"}], []
    )

    bridge.start_node(
        "m1", "a", "agent", "2026-09-15T10:00:01.000Z", "agent"
    )
    bridge.start_node(
        "m2", "a", "agent", "2026-09-15T10:00:02.000Z", "agent"
    )
    root1, node1, root2, node2 = tracer.spans
    assert root1.name == root2.name == "invoke_workflow"
    assert root1.attributes["gen_ai.operation.name"] == "invoke_workflow"
    assert "gen_ai.workflow.name" not in root1.attributes
    assert tracer.calls[1][1]["context"] == ("parent", root1)
    assert tracer.calls[3][1]["context"] == ("parent", root2)

    bridge.end_node(
        "m2", "a", "agent", "2026-09-15T10:00:03.000Z", []
    )
    bridge.end_workflow(
        "m2",
        "2026-09-15T10:00:04.000Z",
        title="Second",
        meta={"outcome": "ok", "nested": {"kept": True}},
    )
    assert node2.end_time is not None
    assert root2.end_time is not None
    assert root2.attributes["wizardflow.message.title"] == "Second"
    assert json.loads(root2.attributes["wizardflow.message.metadata"]) == {
        "nested": {"kept": True},
        "outcome": "ok",
    }
    assert root1.end_time is None
    assert node1.end_time is None


@pytest.mark.parametrize("scope", ["workflow", "recording"])
def test_run_meta_goes_on_each_root_and_changes_on_reinit(scope):
    tracer = Tracer()
    bridge = OTelBridge(tracer, trace_scope=scope)
    at = "2026-09-15T10:00:00.000Z"

    bridge.start_run(at, "agent", [], [], {"description": "first"})
    bridge.start_workflow("m1", at)
    assert json.loads(tracer.spans[0].attributes["wizardflow.trace.metadata"]) == {
        "description": "first"
    }

    bridge.reinit_run(at, at, "agent", [], [], {"description": "second"})
    bridge.start_workflow("m2", at)
    assert json.loads(tracer.spans[-1].attributes["wizardflow.trace.metadata"]) == {
        "description": "second"
    }


def test_run_meta_key_is_protected_on_workflow_roots():
    valid, errors = split_otel_attributes({"wizardflow.trace.metadata": "x", "team": "a"})
    assert valid == {"team": "a"}
    assert len(errors) == 1 and "protected" in errors[0]


def test_close_flushes_private_provider_only_and_is_idempotent():
    calls = []
    provider = SimpleNamespace(
        force_flush=lambda: calls.append("flush"),
        shutdown=lambda: calls.append("shutdown"),
    )
    tracer = Tracer()
    bridge = OTelBridge(tracer, provider=provider, trace_scope="recording")
    bridge.start_run("2026-09-15T10:00:00.000Z", None, [], [])
    bridge.close("2026-09-15T10:00:01.000Z")
    bridge.close("2026-09-15T10:00:02.000Z")
    assert calls == ["flush", "shutdown"]
    assert tracer.spans[0].end_time is not None

    global_tracer = Tracer()
    global_bridge = OTelBridge(global_tracer)
    global_bridge.start_run("2026-09-15T10:00:00.000Z", None, [], [])
    global_bridge.close("2026-09-15T10:00:01.000Z")


def test_close_reports_private_provider_flush_failure(caplog):
    provider = SimpleNamespace(force_flush=lambda: False, shutdown=lambda: None)
    bridge = OTelBridge(Tracer(), provider=provider)
    bridge.start_run("2026-09-15T10:00:00.000Z", None, [], [])
    with caplog.at_level("WARNING", logger="wizardflow"):
        assert bridge.close("2026-09-15T10:00:01.000Z") is False
    assert "did not flush" in caplog.text


def _llm_messages(value, semantic="input", max_bytes=None):
    extra = {} if max_bytes is None else {"content_max_bytes": max_bytes}
    attrs = map_node_attributes(
        message_id="m1",
        node_id="model",
        kind="llm",
        payloads=[{"label": semantic, "value": value, "semanticType": semantic}],
        include_content=True,
        **extra,
    )
    name = f"gen_ai.{semantic}.messages"
    return [
        (m["role"], m["parts"][0]["content"]) for m in json.loads(attrs[name])
    ], attrs


def test_chat_message_list_keeps_one_message_per_entry():
    messages, _ = _llm_messages([
        {"role": "system", "content": "Answer from the sources."},
        {"role": "user", "content": "Which databases support hybrid search?"},
    ])
    assert messages == [
        ("system", "Answer from the sources."),
        ("user", "Which databases support hybrid search?"),
    ]


def test_single_chat_message_keeps_its_role():
    messages, _ = _llm_messages({"role": "assistant", "content": "Several do."}, "output")
    assert messages == [("assistant", "Several do.")]


def test_chat_message_content_that_is_not_a_string():
    messages, _ = _llm_messages([
        {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]},
        {"role": "user", "content": {"temp": 19}},
    ])
    assert messages == [("user", "a\nb"), ("user", '{"temp":19}')]


def _raw_messages(value, semantic="input"):
    attrs = map_node_attributes(
        message_id="m1",
        node_id="model",
        kind="llm",
        payloads=[{"label": semantic, "value": value, "semanticType": semantic}],
        include_content=True,
    )
    return json.loads(attrs[f"gen_ai.{semantic}.messages"])


def test_tool_calls_and_tool_results_become_genai_parts():
    messages = _raw_messages([
        {"role": "user", "content": "What is 2+2?"},
        {
            "role": "assistant",
            "content": "Let me compute",
            "tool_calls": [{
                "id": "c1",
                "type": "function",
                "function": {"name": "calc", "arguments": '{"expr": "2+2"}'},
            }],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "4"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "name": "log", "input": {"x": 1}}]},
    ])
    assert messages[1] == {
        "role": "assistant",
        "parts": [
            {"type": "text", "content": "Let me compute"},
            {"type": "tool_call", "id": "c1", "name": "calc", "arguments": {"expr": "2+2"}},
        ],
    }
    assert messages[2] == {
        "role": "tool",
        "parts": [{"type": "tool_call_response", "id": "c1", "response": "4"}],
    }
    assert messages[3]["parts"] == [{"type": "tool_call", "id": "c2", "name": "log", "arguments": {"x": 1}}]


def test_unknown_chat_message_keys_are_kept_as_json_text():
    messages = _raw_messages([
        {"role": "user", "name": "ana", "content": "hi", "cache_control": {"type": "ephemeral"}},
        {"role": "tool", "content": "orphan", "tool_calls": "not-a-list"},
    ])
    assert messages[0] == {
        "role": "user",
        "name": "ana",
        "parts": [
            {"type": "text", "content": "hi"},
            {"type": "text", "content": '{"cache_control":{"type":"ephemeral"}}'},
        ],
    }
    assert messages[1]["parts"] == [
        {"type": "text", "content": "orphan"},
        {"type": "text", "content": '{"tool_calls":"not-a-list"}'},
    ]


def test_values_not_shaped_like_messages_are_wrapped_as_before():
    assert _llm_messages("hello")[0] == [("user", "hello")]
    assert _llm_messages({"route": "web"})[0] == [("user", '{"route":"web"}')]
    assert _llm_messages([])[0] == [("user", "[]")]
    assert _llm_messages([{"role": "user"}])[0] == [("user", '[{"role":"user"}]')]


def test_truncated_chat_messages_keep_earlier_messages_whole():
    value = [
        {"role": "system", "content": "short"},
        {"role": "user", "content": "x" * 200},
        {"role": "user", "content": "dropped"},
    ]
    messages, attrs = _llm_messages(value, max_bytes=150)
    assert attrs["gen_ai.input.messages.truncated"] is True
    assert len(attrs["gen_ai.input.messages"].encode("utf-8")) <= 150
    assert messages[0] == ("system", "short")
    assert [role for role, _ in messages] == ["system", "user"]
    assert 0 < len(messages[1][1]) < 200


def test_truncation_cuts_a_long_tool_result_and_keeps_valid_json():
    value = [
        {"role": "user", "content": "q"},
        {"role": "tool", "tool_call_id": "c1", "content": "r" * 300},
    ]
    attrs = map_node_attributes(
        message_id="m1",
        node_id="model",
        kind="llm",
        payloads=[{"label": "input", "value": value, "semanticType": "input"}],
        include_content=True,
        content_max_bytes=150,
    )
    rendered = json.loads(attrs["gen_ai.input.messages"])
    assert attrs["gen_ai.input.messages.truncated"] is True
    assert len(attrs["gen_ai.input.messages"].encode("utf-8")) <= 150
    assert rendered[0]["parts"] == [{"type": "text", "content": "q"}]
    part = rendered[1]["parts"][0]
    assert part["type"] == "tool_call_response" and 0 < len(part["response"]) < 300
