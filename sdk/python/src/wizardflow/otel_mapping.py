"""Pure WizardFlow-record to OpenTelemetry attribute mapping.

This module deliberately imports no OpenTelemetry packages.  Both live export
and a future JSONL exporter can feed the same transport-neutral records into
these functions.

Convention sources (re-check when updating this table):
https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-spans.md
https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-agent-spans.md
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from .json_safe import dumps_safe


DEFAULT_CONTENT_MAX_BYTES = 16_384
DEFAULT_GRAPH_MAX_BYTES = 65_536

NODE_KINDS = frozenset(
    {"generic", "agent", "llm", "tool", "retriever", "embedding", "reranker"}
)

_MODEL_ATTRIBUTES = {
    "model": "gen_ai.request.model",
    "temperature": "gen_ai.request.temperature",
    "maxTokens": "gen_ai.request.max_tokens",
    "topP": "gen_ai.request.top_p",
    "topK": "gen_ai.request.top_k",
    "seed": "gen_ai.request.seed",
    "frequencyPenalty": "gen_ai.request.frequency_penalty",
    "presencePenalty": "gen_ai.request.presence_penalty",
    "stopSequences": "gen_ai.request.stop_sequences",
}
_MODEL_KEY_ALIASES = {
    "max_tokens": "maxTokens",
    "top_p": "topP",
    "top_k": "topK",
    "frequency_penalty": "frequencyPenalty",
    "presence_penalty": "presencePenalty",
    "stop_sequences": "stopSequences",
}
_MODEL_KEYS_BY_KIND = {
    "llm": frozenset(_MODEL_ATTRIBUTES),
    "agent": frozenset(
        {
            "model",
            "temperature",
            "maxTokens",
            "topP",
            "frequencyPenalty",
            "presencePenalty",
            "stopSequences",
        }
    ),
    "embedding": frozenset({"model"}),
}
_SCALAR_TYPES = (str, bool, int, float)
_PROTECTED_ATTRIBUTE_KEYS = frozenset(
    {
        "wizardflow.message.id",
        "wizardflow.node.id",
        "wizardflow.node.kind",
        "wizardflow.trace.name",
    }
)
# Keys WizardFlow owns on a workflow root span. Application ``otel_attributes``
# may not overwrite them, or the root would contradict its recorded execution.
_ROOT_PROTECTED_ATTRIBUTE_KEYS = _PROTECTED_ATTRIBUTE_KEYS | frozenset(
    {
        "gen_ai.operation.name",
        "gen_ai.workflow.name",
        "wizardflow.message.title",
        "wizardflow.message.metadata",
        "wizardflow.trace.metadata",
    }
)
WORKFLOW_OPERATION = "invoke_workflow"

logger = logging.getLogger(__name__)


def _is_otel_sequence(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or not value:
        return False
    first_type = type(value[0])
    return first_type in _SCALAR_TYPES and all(
        type(item) is first_type for item in value
    )


def canonical_model_key(key: str) -> str:
    """Return WizardFlow's stable JSONL spelling for a model parameter."""
    return _MODEL_KEY_ALIASES.get(key, key)


def canonical_json(value: Any) -> str:
    return dumps_safe(value, sort_keys=True, separators=(",", ":"))[0]


def normalize_attribute_component(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    return normalized or "unnamed"


def custom_otel_attribute_error(
    value: Any,
    *,
    name: str = "otel_attribute",
    protected: frozenset = _PROTECTED_ATTRIBUTE_KEYS,
) -> Optional[str]:
    """Return why an explicit application-owned OTel key is invalid, if at all."""
    if not isinstance(value, str):
        return f"{name} must be a string"
    if not value:
        return f"{name} must not be empty"
    if value != value.strip():
        return f"{name} must not have leading or trailing whitespace"
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return f"{name} must not contain control characters"
    if value.lower() in protected:
        return f"{name} must not overwrite a protected WizardFlow identity attribute"
    return None


def split_otel_attributes(attributes: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Validate application ``otel_attributes`` for a workflow root span.

    Returns the valid entries (sequences normalized to tuples) and one error
    message per rejected entry, so callers can apply their silent/raise policy
    per entry instead of dropping the whole mapping.
    """
    if not isinstance(attributes, Mapping):
        return {}, ["otel_attributes must be a mapping of attribute key to value"]
    valid: Dict[str, Any] = {}
    errors: List[str] = []
    for key, value in attributes.items():
        error = custom_otel_attribute_error(
            key, name=f"otel_attributes key {key!r}", protected=_ROOT_PROTECTED_ATTRIBUTE_KEYS
        )
        if error is not None:
            errors.append(error)
        elif isinstance(value, _SCALAR_TYPES):
            valid[key] = value
        elif _is_otel_sequence(value):
            valid[key] = tuple(value)
        else:
            errors.append(
                f"otel_attributes value for {key!r} must be a str, bool, int, "
                "float, or a non-empty list of one of those types"
            )
    return valid, errors


def workflow_span_name(workflow_name: Optional[str]) -> str:
    """``invoke_workflow {gen_ai.workflow.name}``, or the bare operation."""
    return f"{WORKFLOW_OPERATION} {workflow_name}" if workflow_name else WORKFLOW_OPERATION


def map_workflow_attributes(
    *,
    message_id: str,
    workflow_name: Optional[str],
    trace_name: Optional[str],
) -> Dict[str, Any]:
    """Identity attributes a workflow root carries from the moment it starts."""
    attributes: Dict[str, Any] = {
        "gen_ai.operation.name": WORKFLOW_OPERATION,
        "wizardflow.message.id": message_id,
    }
    if workflow_name:
        attributes["gen_ai.workflow.name"] = workflow_name
    if trace_name is not None:
        attributes["wizardflow.trace.name"] = trace_name
    return attributes


def map_run_attributes(
    *,
    meta: Optional[Mapping[str, Any]],
    include_content: bool = True,
    content_max_bytes: int = DEFAULT_CONTENT_MAX_BYTES,
) -> Dict[str, Any]:
    """The run's own ``meta`` (with its description), for every root span.

    One bounded JSON value that follows the content switch, like an
    execution's ``meta``.
    """
    attributes: Dict[str, Any] = {}
    if meta and include_content:
        _put_content(attributes, "wizardflow.trace.metadata", dict(meta), content_max_bytes)
    return attributes


def map_workflow_result_attributes(
    *,
    title: Optional[str],
    meta: Optional[Mapping[str, Any]],
    include_content: bool = True,
    content_max_bytes: int = DEFAULT_CONTENT_MAX_BYTES,
) -> Dict[str, Any]:
    """Execution details applied to a workflow root just before it ends.

    The title is a scalar string and exports like a scalar generic log; the
    ``meta`` mapping is structured content and follows the content switch.
    """
    attributes: Dict[str, Any] = {}
    if title is not None:
        _put_content(attributes, "wizardflow.message.title", str(title), content_max_bytes)
    if meta and include_content:
        _put_content(attributes, "wizardflow.message.metadata", dict(meta), content_max_bytes)
    return attributes


def _bounded_text(value: Any, max_bytes: int) -> Tuple[str, bool, int, bool]:
    is_json = not isinstance(value, str)
    rendered = value if isinstance(value, str) else canonical_json(value)
    encoded = rendered.encode("utf-8")
    original_size = len(encoded)
    if original_size <= max_bytes:
        return rendered, False, original_size, is_json
    prefix = encoded[:max_bytes]
    while True:
        try:
            return prefix.decode("utf-8"), True, original_size, is_json
        except UnicodeDecodeError:
            prefix = prefix[:-1]


def _put_content(
    attributes: Dict[str, Any], name: str, value: Any, max_bytes: int
) -> None:
    rendered, truncated, original_size, is_json = _bounded_text(value, max_bytes)
    attributes[name] = rendered
    if is_json:
        attributes[f"{name}.encoding"] = "json"
    if truncated:
        attributes[f"{name}.truncated"] = True
        attributes[f"{name}.original_size"] = original_size


def _content_text(content: Any) -> str:
    """One chat message's content as text.

    A string stays as is; a list of ``{"type": "text", "text": ...}`` parts
    (the OpenAI shape) is joined; anything else is its JSON.
    """
    if isinstance(content, str):
        return content
    if (
        isinstance(content, list)
        and content
        and all(
            isinstance(part, Mapping)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            for part in content
        )
    ):
        return "\n".join(part["text"] for part in content)
    return canonical_json(content)


# One GenAI message part: its fixed fields, and the one text field (if any)
# that truncation may cut, with that text.
_Part = Tuple[Dict[str, Any], Optional[str], str]
_Message = Tuple[Dict[str, Any], List[_Part]]

# The chat message keys turned into GenAI fields; any other key is kept as a
# JSON text part, so nothing logged is lost.
_CHAT_KEYS = frozenset({"role", "content", "tool_calls", "tool_call_id", "name"})


def _chat_messages(value: Any, role: str) -> List[_Message]:
    """GenAI messages for one logged value.

    A value already shaped like chat messages (a ``{"role", "content"}`` dict,
    or a non-empty list of them) keeps one message per entry and its own
    roles, tool calls and tool results. Anything else is one message with
    ``role`` and the value as text.
    """
    items = [value] if isinstance(value, Mapping) else value
    if (
        isinstance(items, list)
        and items
        and all(
            isinstance(item, Mapping)
            and isinstance(item.get("role"), str)
            and item["role"]
            and "content" in item
            for item in items
        )
    ):
        return [_chat_message(item) for item in items]
    text = value if isinstance(value, str) else canonical_json(value)
    return [({"role": role}, [({"type": "text"}, "content", text)])]


def _chat_message(item: Mapping[str, Any]) -> _Message:
    header: Dict[str, Any] = {"role": item["role"]}
    if isinstance(item.get("name"), str):
        header["name"] = item["name"]
    parts: List[_Part] = []
    content = item.get("content")
    extra = {key: val for key, val in item.items() if key not in _CHAT_KEYS}
    if item["role"] == "tool" and item.get("tool_call_id") is not None:
        response = content if isinstance(content, str) else canonical_json(content)
        parts.append(
            ({"type": "tool_call_response", "id": str(item["tool_call_id"])}, "response", response)
        )
    else:
        if item.get("tool_call_id") is not None:
            extra["tool_call_id"] = item["tool_call_id"]
        if content is not None and content != "":
            parts.append(({"type": "text"}, "content", _content_text(content)))
    calls = item.get("tool_calls")
    if isinstance(calls, list) and all(isinstance(call, Mapping) for call in calls):
        parts.extend(({"type": "tool_call", **_tool_call(call)}, None, "") for call in calls)
    elif calls is not None:
        extra["tool_calls"] = calls
    if item.get("name") is not None and "name" not in header:
        extra["name"] = item["name"]
    if extra:
        parts.append(({"type": "text"}, "content", canonical_json(extra)))
    if not parts:
        parts.append(({"type": "text"}, "content", ""))
    return header, parts


def _tool_call(call: Mapping[str, Any]) -> Dict[str, Any]:
    """An OpenAI ``{id, function: {name, arguments}}`` or a flat
    ``{id, name, arguments | input}`` call as a GenAI tool call part."""
    function = call.get("function")
    source = function if isinstance(function, Mapping) else call
    part: Dict[str, Any] = {}
    if call.get("id") is not None:
        part["id"] = str(call["id"])
    if isinstance(source.get("name"), str):
        part["name"] = source["name"]
    arguments = source.get("arguments", source.get("input"))
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            pass
    if arguments is not None:
        part["arguments"] = arguments
    return part


def _render_messages(messages: List[_Message], budget: Optional[int]) -> str:
    """GenAI messages JSON, with at most ``budget`` bytes of cuttable text.

    Earlier parts are kept whole; the first one over budget is cut and the
    rest are left out. ``None`` keeps everything.
    """
    out: List[Dict[str, Any]] = []
    for header, parts in messages:
        rendered: List[Dict[str, Any]] = []
        stop = False
        for fixed, key, text in parts:
            if key is None:
                rendered.append(dict(fixed))
                continue
            if budget is not None:
                encoded = text.encode("utf-8")
                if len(encoded) > budget:
                    text = encoded[:budget].decode("utf-8", errors="ignore")
                    stop = True
                else:
                    budget -= len(encoded)
            if stop and not text and (rendered or out):
                break
            rendered.append({**fixed, key: text})
            if stop:
                break
        if rendered or not out:
            out.append({**header, "parts": rendered})
        if stop:
            break
    return canonical_json(out)


def _put_messages(
    attributes: Dict[str, Any], name: str, value: Any, role: str, max_bytes: int
) -> None:
    """Bound GenAI messages by trimming their text while keeping valid JSON."""
    messages = _chat_messages(value, role)
    rendered = _render_messages(messages, None)
    original_size = len(rendered.encode("utf-8"))
    if original_size <= max_bytes:
        attributes[name] = rendered
        attributes[f"{name}.encoding"] = "json"
        return

    low = 0
    high = sum(len(text.encode("utf-8")) for _, parts in messages for _, key, text in parts if key)
    best = ""
    while low <= high:
        middle = (low + high) // 2
        candidate = _render_messages(messages, middle)
        if len(candidate.encode("utf-8")) <= max_bytes:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    # Extremely small custom bounds may not fit even an empty message. Keep a
    # valid JSON value and make the omission explicit rather than malformed.
    attributes[name] = best or "[]"
    attributes[f"{name}.encoding"] = "json"
    attributes[f"{name}.truncated"] = True
    attributes[f"{name}.original_size"] = original_size


def _export_enabled(payload: Mapping[str, Any]) -> bool:
    return payload.get("_exportToOtel", payload.get("exportToOtel", True)) is not False


def map_node_attributes(
    *,
    message_id: str,
    node_id: str,
    kind: str,
    payloads: Iterable[Mapping[str, Any]],
    message_meta: Optional[Mapping[str, Any]] = None,
    include_content: bool = True,
    content_max_bytes: int = DEFAULT_CONTENT_MAX_BYTES,
) -> Dict[str, Any]:
    """Project one resolved node execution into span attributes."""
    attributes: Dict[str, Any] = {
        "wizardflow.message.id": message_id,
        "wizardflow.node.id": node_id,
        "wizardflow.node.kind": kind,
    }
    if kind == "agent":
        attributes["gen_ai.operation.name"] = "invoke_agent"
        attributes["gen_ai.agent.name"] = node_id
    elif kind == "tool":
        attributes["gen_ai.operation.name"] = "execute_tool"
        attributes["gen_ai.tool.name"] = node_id
    elif kind == "retriever":
        attributes["gen_ai.operation.name"] = "retrieval"
    elif kind == "embedding":
        attributes["gen_ai.operation.name"] = "embeddings"

    semantic: Dict[str, Mapping[str, Any]] = {}
    parameters: Dict[str, Any] = {}
    generic_counts: Dict[str, int] = defaultdict(int)
    explicit_keys: Set[str] = set()
    explicit_attributes: Dict[str, Any] = {}

    def claim_explicit(name: Any) -> Optional[str]:
        """Validate an exact key and clear any earlier value for it."""
        error = custom_otel_attribute_error(name)
        if error is not None:
            logger.warning("Ignoring invalid otelAttribute %r: %s", name, error)
            return None
        if name in explicit_keys:
            logger.warning(
                "Duplicate explicit OTel attribute %r; the last value wins", name
            )
        explicit_keys.add(name)
        # Remove bounded-content companions left by an earlier value for the
        # same exact key before applying last-write-wins semantics.
        for suffix in ("", ".encoding", ".truncated", ".original_size"):
            explicit_attributes.pop(name + suffix, None)
        return name

    for payload in payloads:
        if not _export_enabled(payload):
            continue
        semantic_type = payload.get("semanticType")
        if semantic_type == "model_parameters" and isinstance(payload.get("value"), dict):
            parameters.update(payload["value"])
        elif semantic_type in {"input", "output", "usage"}:
            semantic[str(semantic_type)] = payload
            # An exact key on an input/output is exported *in addition to* the
            # automatic projection below, never instead of it. It is content,
            # so it follows the content switch even for plain strings.
            explicit_name = payload.get("otelAttribute")
            if explicit_name is not None and semantic_type in {"input", "output"}:
                name = claim_explicit(explicit_name)
                if name is not None and include_content:
                    _put_content(
                        explicit_attributes, name, payload.get("value"), content_max_bytes
                    )
        elif semantic_type is None:
            explicit_name = payload.get("otelAttribute")
            if explicit_name is not None:
                name = claim_explicit(explicit_name)
                if name is None:
                    continue
            else:
                label = normalize_attribute_component(str(payload.get("label", "")))
                index = generic_counts[label]
                generic_counts[label] += 1
                name = f"wizardflow.payload.{label}" + (f".{index}" if index else "")
            value = payload.get("value")
            target = explicit_attributes if explicit_name is not None else attributes
            if isinstance(value, _SCALAR_TYPES):
                if isinstance(value, str):
                    _put_content(target, name, value, content_max_bytes)
                else:
                    target[name] = value
            elif include_content:
                _put_content(target, name, value, content_max_bytes)

    if parameters:
        for raw_key, value in parameters.items():
            key = canonical_model_key(str(raw_key))
            standard = (
                _MODEL_ATTRIBUTES.get(key)
                if key in _MODEL_KEYS_BY_KIND.get(kind, ())
                else None
            )
            supported_value = isinstance(value, _SCALAR_TYPES) or _is_otel_sequence(value)
            name = (standard if supported_value else None) or (
                "wizardflow.model_parameter."
                + normalize_attribute_component(str(raw_key))
            )
            if isinstance(value, (bool, int, float)):
                attributes[name] = value
            elif isinstance(value, str):
                _put_content(attributes, name, value, content_max_bytes)
            elif _is_otel_sequence(value):
                attributes[name] = tuple(value)
            else:
                _put_content(attributes, name, value, content_max_bytes)

    usage = semantic.get("usage", {}).get("value")
    if isinstance(usage, dict):
        if "inputTokens" in usage:
            prefix = (
                "gen_ai.usage"
                if kind in {"llm", "agent", "embedding"}
                else "wizardflow.usage"
            )
            attributes[f"{prefix}.input_tokens"] = usage["inputTokens"]
        if "outputTokens" in usage:
            prefix = (
                "gen_ai.usage"
                if kind in {"llm", "agent"}
                else "wizardflow.usage"
            )
            attributes[f"{prefix}.output_tokens"] = usage["outputTokens"]

    if include_content:
        for semantic_type, role in (("input", "user"), ("output", "assistant")):
            record = semantic.get(semantic_type)
            if record is None:
                continue
            value = record.get("value")
            if kind in {"llm", "agent"}:
                _put_messages(
                    attributes,
                    f"gen_ai.{semantic_type}.messages",
                    value,
                    role,
                    content_max_bytes,
                )
            elif kind == "tool" and isinstance(value, dict):
                name = (
                    "gen_ai.tool.call.arguments"
                    if semantic_type == "input"
                    else "gen_ai.tool.call.result"
                )
                _put_content(attributes, name, value, content_max_bytes)
            elif kind == "retriever" and semantic_type == "input" and isinstance(value, str):
                _put_content(attributes, "gen_ai.retrieval.query.text", value, content_max_bytes)
            elif (
                kind == "retriever"
                and semantic_type == "output"
                and isinstance(value, list)
                and all(isinstance(document, dict) for document in value)
            ):
                _put_content(attributes, "gen_ai.retrieval.documents", value, content_max_bytes)
            else:
                _put_content(attributes, f"wizardflow.{semantic_type}", value, content_max_bytes)

    for name, value in (message_meta or {}).items():
        if isinstance(value, _SCALAR_TYPES):
            attributes[
                "wizardflow.message.meta." + normalize_attribute_component(str(name))
            ] = value
    # Explicit application attributes are applied last so choosing an exact key
    # can intentionally override an automatic semantic projection.
    attributes.update(explicit_attributes)
    return attributes


def map_graph_event(
    nodes: Iterable[Mapping[str, Any]],
    edges: Iterable[Mapping[str, Any]],
    *,
    max_bytes: int = DEFAULT_GRAPH_MAX_BYTES,
) -> Dict[str, Any]:
    """Create bounded attributes for the ``wizardflow.graph`` span event."""
    node_list = list(nodes)
    edge_list = list(edges)
    nodes_json = canonical_json(node_list)
    edges_json = canonical_json(edge_list)
    complete = canonical_json({"edges": edge_list, "nodes": node_list})
    size = len(complete.encode("utf-8"))
    attributes: Dict[str, Any] = {
        "wizardflow.graph.node_count": len(node_list),
        "wizardflow.graph.edge_count": len(edge_list),
        "wizardflow.graph.encoding": "json",
    }
    if size <= max_bytes:
        attributes["wizardflow.graph.nodes"] = nodes_json
        attributes["wizardflow.graph.edges"] = edges_json
    else:
        attributes["wizardflow.graph.content_hash"] = hashlib.sha256(
            complete.encode("utf-8")
        ).hexdigest()
        attributes["wizardflow.graph.omitted"] = True
        attributes["wizardflow.graph.original_size"] = size
    return attributes


__all__ = [
    "DEFAULT_CONTENT_MAX_BYTES",
    "DEFAULT_GRAPH_MAX_BYTES",
    "NODE_KINDS",
    "WORKFLOW_OPERATION",
    "canonical_json",
    "canonical_model_key",
    "custom_otel_attribute_error",
    "map_graph_event",
    "map_node_attributes",
    "map_workflow_attributes",
    "map_workflow_result_attributes",
    "normalize_attribute_component",
    "split_otel_attributes",
    "workflow_span_name",
]
