"""Core client for recording agent flows into the AgentTrace JSONL format.

A trace part is a ``.jsonl`` file: line 1 is a ``header`` record (version, name,
meta, graph — everything but messages), then one ``message`` record per
completed message, and — only on a part that rotated away — a final ``seal``
record naming the next part. Assembling the header plus the message lines yields
an ``AgentTraceFile`` (schema version ``"0.2"``), the exact object the
visualizer loads; see ``src/types/agenttrace.ts`` in the repo for the consuming
type. :meth:`Client.to_dict` returns that assembled form for the active part.

Persistence model: there is no explicit "save" in user code. Each
:meth:`Client.end_message` appends exactly one line — O(1) regardless of how
large the part has grown, so the write lock is held only for one append. When
the active part would grow past ``max_bytes`` (or ``max_messages``) it is sealed
and the message starts a new ``__partN`` file; parts chain forward via the seal
record's ``nextPart`` and backward via ``meta.prevPart``.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import threading
import uuid
import warnings
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Literal, Mapping, Optional, Tuple, Union

from .constants import (
    Defaults,
    Env,
    Errors,
    Ids,
    Logging,
    Output,
    Records,
    Rotation,
    Schema,
)
from .errors import error_record, is_control_flow
from .json_safe import dumps_safe
from .otel import (
    DEFAULT_OTEL_EXPORTER,
    DEFAULT_OTEL_TRACE_SCOPE,
    OTEL_EXPORTERS,
    OTEL_TRACE_SCOPES,
    OTelBridge,
    create_otel_bridge,
)
from .otel_mapping import (
    DEFAULT_CONTENT_MAX_BYTES,
    NODE_KINDS,
    canonical_model_key,
    custom_otel_attribute_error,
    split_otel_attributes,
)

logger = logging.getLogger(Logging.LOGGER_NAME)

# The workflow active in the current execution context. A ContextVar (not a
# thread-local or global) so threads and asyncio tasks each see their own.
_ACTIVE_WORKFLOW: "contextvars.ContextVar[Optional[WorkflowRun]]" = (
    contextvars.ContextVar("wizardflow_active_workflow", default=None)
)

__all__ = [
    "Client",
    "NodeHandle",
    "WorkflowRun",
    "WizardFlowError",
    "UnknownNodeError",
    "LangGraphExtractionError",
]


class WizardFlowError(Exception):
    """Base class for SDK usage errors.

    Startup config errors always raise; runtime ones raise only with
    ``on_error="raise"`` and are otherwise logged as a warning.
    """


class UnknownNodeError(WizardFlowError):
    """Raised when logging to a node id not declared in ``init(nodes=...)``."""


class LangGraphExtractionError(WizardFlowError):
    """Raised when topology can't be read from a LangGraph-like object."""


# --- internal types -------------------------------------------------------

NodeSpec = Union[str, Dict[str, Any]]
EdgeSpec = Union[Tuple[str, str], Dict[str, str]]
NodeColorMap = Mapping[str, str]
NodeDescriptionMap = Mapping[str, str]
NodeLabelMap = Mapping[str, str]
OnError = Literal["raise", "warn"]


def _now_iso() -> str:
    """UTC timestamp in ISO 8601 with a ``Z`` suffix, matching the sample data."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _run_timestamp() -> str:
    """Filename-safe UTC timestamp captured once when a client is created."""
    now = datetime.now(timezone.utc)
    return (
        now.strftime(Rotation.RUN_TIMESTAMP_FORMAT)
        + f"-{now.microsecond // 1000:03d}Z"
    )


def _resolve_output(output_dir: Optional[str], file_prefix: str) -> Tuple[str, str, str]:
    """Resolve output options into (directory, prefix, suffix) for part naming."""
    return output_dir or "", file_prefix or Defaults.PREFIX, Defaults.SUFFIX


def _resolve_enabled(enabled: Optional[bool]) -> bool:
    """The ``enabled`` argument wins; otherwise ``WIZARDFLOW_ENABLED``; else on."""
    if enabled is not None:
        return bool(enabled)
    raw = os.environ.get(Env.ENABLED, "").strip().lower()
    if not raw:
        return True
    if raw in Env.TRUE_VALUES:
        return True
    if raw in Env.FALSE_VALUES:
        return False
    # A typo here must not silently pick a side: "disabled" read as on would
    # write traces where the user meant to turn them off.
    raise WizardFlowError(
        f"{Env.ENABLED}={os.environ[Env.ENABLED]!r} is not a boolean; "
        f"use one of {Env.TRUE_VALUES + Env.FALSE_VALUES}"
    )


def _resolve_on_error(on_error: Optional[str], silent: Optional[bool]) -> str:
    """Resolve ``on_error``, accepting the deprecated ``silent`` alias."""
    if silent is not None:
        if on_error is not None:
            raise WizardFlowError("pass on_error or silent, not both")
        warnings.warn(
            "silent is deprecated; use on_error='warn' (the default) or "
            "on_error='raise'",
            DeprecationWarning,
            stacklevel=3,
        )
        return Errors.WARN if silent else Errors.RAISE
    if on_error is None:
        return Errors.DEFAULT
    if on_error not in Errors.MODES:
        raise WizardFlowError(
            f"on_error must be one of {Errors.MODES} (got {on_error!r})"
        )
    return on_error


def _normalize_node(node: NodeSpec) -> Dict[str, Any]:
    if isinstance(node, str):
        return {"id": node}
    if isinstance(node, dict) and "id" in node:
        return {k: v for k, v in node.items() if v is not None}
    raise WizardFlowError(f"Invalid node spec: {node!r} (expected str or {{'id': ...}})")


def _normalize_edge(edge: EdgeSpec) -> Dict[str, Any]:
    if isinstance(edge, dict) and "source" in edge and "target" in edge:
        out: Dict[str, Any] = {"source": edge["source"], "target": edge["target"]}
        # A conditional (runtime-branch) edge keeps the flag; deterministic and
        # parallel fan-out edges omit it entirely.
        if edge.get("conditional"):
            out["conditional"] = True
        return out
    if isinstance(edge, (tuple, list)) and len(edge) == 2:
        return {"source": edge[0], "target": edge[1]}
    raise WizardFlowError(
        f"Invalid edge spec: {edge!r} (expected (source, target) or "
        "{'source': ..., 'target': ...})"
    )


def _dedupe_edges(edges: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse edges that share a (source, target) pair.

    An edge is just (source, target, conditional?) in the schema, so a repeated
    pair carries no extra information. LangGraph's ``get_graph().edges`` can list
    the same conditional edge more than once (a router mapping several branch
    keys to one target); without this the viewer would receive duplicate
    ``source->target`` keys and the markdown/json exports would carry redundant
    rows. First-seen order is preserved; the survivor keeps ``conditional`` if
    any of its duplicates was conditional.
    """
    by_key: "Dict[Tuple[Any, Any], Dict[str, Any]]" = {}
    for edge in edges:
        key = (edge["source"], edge["target"])
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = edge
        elif edge.get("conditional") and not existing.get("conditional"):
            existing["conditional"] = True
    return list(by_key.values())


def _apply_node_field(
    nodes: List[Dict[str, Any]],
    values: Optional[Mapping[str, Any]],
    *,
    field: str,
    option_name: str,
    on_error: str,
) -> List[Dict[str, Any]]:
    """Attach per-node values (colors, descriptions) keyed by node id.

    Validation runs at init() time, before anything is written — a trace on
    disk is never affected. Unknown ids are logged as a warning on the
    ``wizardflow`` logger and skipped; with ``on_error="raise"`` they fail fast
    instead. When a mapping targets a node whose dict spec already carries the
    field, the mapping wins.
    """
    if not values:
        return nodes
    if not nodes:
        problem = f"{option_name} was given but no nodes are declared"
        if on_error == Errors.RAISE:
            raise WizardFlowError(f"{problem} (nothing to attach to)")
        logger.warning("%s; ignored", problem)
        return nodes

    known = {n["id"] for n in nodes}
    unknown = sorted(node_id for node_id in values if node_id not in known)
    if unknown:
        if on_error == Errors.RAISE:
            raise WizardFlowError(
                f"{option_name} contains unknown node id(s): "
                f"{unknown}. Declared nodes: {sorted(known)}"
            )
        logger.warning(
            "%s contains unknown node id(s) %s; ignored", option_name, unknown
        )

    return [
        {**node, field: values[node["id"]]}
        if node["id"] in values
        else node
        for node in nodes
    ]


def _topology_from_langgraph(app: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Best-effort node/edge extraction from a compiled LangGraph object.

    Duck-typed: the only assumption is that ``app`` exposes ``get_graph()``
    returning an object with ``.nodes`` and ``.edges``. Unknown fields are
    ignored; conditional metadata is included only when reliably present, and
    its absence never fails extraction.
    """
    get_graph = getattr(app, "get_graph", None)
    if not callable(get_graph):
        raise LangGraphExtractionError(
            "expected a compiled LangGraph object with a get_graph() method "
            f"(got {type(app).__name__})"
        )
    try:
        graph = get_graph()
    except Exception as exc:  # noqa: BLE001 - surface as a clean SDK error
        raise LangGraphExtractionError(f"app.get_graph() failed: {exc}") from exc

    raw_nodes = getattr(graph, "nodes", None)
    if raw_nodes is None:
        raise LangGraphExtractionError("get_graph() result has no .nodes")
    if hasattr(raw_nodes, "keys"):  # dict[id, Node] in langchain_core
        node_ids = list(raw_nodes.keys())
    else:  # tolerate an iterable of node objects / ids
        node_ids = [getattr(n, "id", n) for n in raw_nodes]
    nodes = [{"id": nid} for nid in node_ids]

    edges: List[Dict[str, Any]] = []
    for e in getattr(graph, "edges", None) or []:
        source = getattr(e, "source", None)
        target = getattr(e, "target", None)
        if source is None or target is None:
            continue  # skip anything we can't read, rather than fail
        edge: Dict[str, Any] = {"source": source, "target": target}
        if getattr(e, "conditional", False):
            edge["conditional"] = True
        edges.append(edge)
    return nodes, edges


class _Message:
    """Accumulates steps for a single message, keyed by id on the client."""

    def __init__(self, message_id: str, label: Optional[str]):
        self.id = message_id
        self.label = label
        self.meta: Optional[Dict[str, Any]] = None
        # What ended this run early, as an errors.error_record().
        self.error: Optional[Dict[str, str]] = None
        # Exact OTel keys for this workflow's root span; never serialized.
        self.otel_attributes: Dict[str, Any] = {}
        self.completed = False
        self.steps: List[Dict[str, Any]] = []
        self._step_seq = 0
        # One active execution per node. The value keeps timing details that
        # are needed while recording but are not part of the serialized shape.
        self._active_nodes: Dict[str, Dict[str, Any]] = {}

    def _new_step(
        self, node_id: str, timestamp: str, kind: str = "generic"
    ) -> Dict[str, Any]:
        self._step_seq += 1
        step = {
            "id": Ids.STEP_ID_FORMAT.format(message_id=self.id, n=self._step_seq),
            "nodeId": node_id,
            "timestamp": timestamp,
            "payloads": [],
        }
        if kind != "generic":
            step["kind"] = kind
        self.steps.append(step)
        return step

    def start_node(self, node: str, timestamp: str, kind: str) -> bool:
        if node in self._active_nodes:
            return False
        step = self._new_step(node, timestamp, kind)
        self._active_nodes[node] = {
            "step": step,
            "explicit_start": True,
            "last_log": None,
        }
        return True

    def set_error(self, node: str, error: Dict[str, str]) -> None:
        active = self._active_nodes.get(node)
        if active is not None:
            active["step"]["error"] = error

    def end_node(self, node: str, timestamp: str) -> Optional[Dict[str, Any]]:
        active = self._active_nodes.pop(node, None)
        if active is None:
            return None
        active["step"]["endTimestamp"] = timestamp
        active["step"]["timingMode"] = (
            "explicit" if active["explicit_start"] else "inferred"
        )
        return active["step"]

    def log(
        self,
        node: str,
        label: Optional[str],
        content: Any,
        timestamp: str,
        *,
        semantic_type: Optional[str] = None,
        otel_attribute: Optional[str] = None,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
    ) -> Tuple[Dict[str, Any], List[Tuple[str, str, Dict[str, Any]]], bool]:
        # Consecutive logs to the same node fold into one step (multiple
        # payloads), matching the schema where a step carries many payloads.
        active = self._active_nodes.get(node)
        closed: List[Tuple[str, str, Dict[str, Any]]] = []
        if active is not None and not active["explicit_start"] and label is None:
            # Historically a bare log always starts a new visit. Preserve that
            # behavior when no explicit lifecycle groups the calls.
            end_timestamp, closed_step = self._close_inferred(node, active)
            closed.append((node, end_timestamp, closed_step))
            active = None
        started = active is None
        if active is None:
            # An inferred execution ends when the legacy log stream moves to a
            # different node. Explicit executions may overlap other nodes.
            for active_node, state in list(self._active_nodes.items()):
                if not state["explicit_start"]:
                    end_timestamp, closed_step = self._close_inferred(
                        active_node, state
                    )
                    closed.append((active_node, end_timestamp, closed_step))
            step = self._new_step(node, timestamp)
            active = {
                "step": step,
                "explicit_start": False,
                "last_log": None,
            }
            self._active_nodes[node] = active
        else:
            step = active["step"]
        active["last_log"] = timestamp
        if label is not None:
            payload: Dict[str, Any] = {"label": label, "value": content}
            if semantic_type is not None:
                payload["semanticType"] = semantic_type
            if otel_attribute is not None:
                payload["otelAttribute"] = otel_attribute
            if not export_to_jsonl:
                payload["_exportToJsonl"] = False
            if not export_to_otel:
                payload["_exportToOtel"] = False
                if export_to_jsonl:
                    payload["exportToOtel"] = False
            step["payloads"].append(payload)
        return active, closed, started

    def _close_inferred(
        self, node: str, active: Dict[str, Any]
    ) -> Tuple[str, Dict[str, Any]]:
        end_timestamp = (
            active["last_log"] or active["step"]["timestamp"]
        )
        active["step"]["endTimestamp"] = end_timestamp
        active["step"]["timingMode"] = "inferred"
        self._active_nodes.pop(node, None)
        return end_timestamp, active["step"]

    def close_open_nodes(self) -> List[Tuple[str, str, Dict[str, Any]]]:
        closed: List[Tuple[str, str, Dict[str, Any]]] = []
        for node, active in list(self._active_nodes.items()):
            end_timestamp = (
                active["last_log"] or active["step"]["timestamp"]
            )
            active["step"]["endTimestamp"] = end_timestamp
            active["step"]["timingMode"] = (
                "auto_closed" if active["explicit_start"] else "inferred"
            )
            closed.append((node, end_timestamp, active["step"]))
            self._active_nodes.pop(node, None)
        return closed

    def to_dict(self) -> Dict[str, Any]:
        steps: List[Dict[str, Any]] = []
        for step in self.steps:
            serialized = {key: value for key, value in step.items() if key != "payloads"}
            serialized["payloads"] = [
                {
                    key: value
                    for key, value in payload.items()
                    if not key.startswith("_")
                }
                for payload in step["payloads"]
                if payload.get("_exportToJsonl", True)
            ]
            steps.append(serialized)
        message: Dict[str, Any] = {"id": self.id, "steps": steps}
        if self.label is not None:
            message["label"] = self.label
        if self.meta is not None:
            message["meta"] = self.meta
        if self.error is not None:
            message["error"] = self.error
        return message


class Client:
    """A WizardFlow recording session.

    Build one with :func:`wizardflow.init`. Record steps with ``log(id, node,
    ...)`` — the first argument names the message a step belongs to — then call
    :meth:`end_message` to finalize that message and write the trace to
    ``output_dir``. ``end_message`` is the only thing that touches disk.
    """

    def __init__(
        self,
        output_dir: Optional[str] = None,
        file_prefix: str = Defaults.PREFIX,
        name: Optional[str] = None,
        description: Optional[str] = None,
        nodes: Optional[Iterable[NodeSpec]] = None,
        edges: Optional[Iterable[EdgeSpec]] = None,
        node_labels: Optional[NodeLabelMap] = None,
        node_colors: Optional[NodeColorMap] = None,
        node_descriptions: Optional[NodeDescriptionMap] = None,
        meta: Optional[Dict[str, Any]] = None,
        silent: Optional[bool] = None,
        max_bytes: int = Rotation.DEFAULT_MAX_BYTES,
        max_messages: int = Rotation.DEFAULT_MAX_MESSAGES,
        jsonl: bool = True,
        otel: bool = False,
        otel_endpoint: Optional[str] = None,
        otel_exporter: str = DEFAULT_OTEL_EXPORTER,
        otel_trace_scope: str = DEFAULT_OTEL_TRACE_SCOPE,
        otel_workflow_name: Optional[str] = None,
        otel_attributes: Optional[Mapping[str, Any]] = None,
        otel_include_content: bool = True,
        otel_content_max_bytes: int = DEFAULT_CONTENT_MAX_BYTES,
        export_graph_to_otel: bool = False,
        on_error: Optional[OnError] = None,
        enabled: Optional[bool] = None,
    ):
        """``on_error`` decides what a runtime usage error does: ``"warn"``
        (default) logs it once on the ``wizardflow`` logger and drops the bad
        call, ``"raise"`` raises it. ``silent`` is its deprecated alias.

        ``enabled=False`` turns recording off: config is still validated, but
        no file, directory or OTel exporter is created and every recording
        call is a no-op. Unset, it reads ``WIZARDFLOW_ENABLED``.
        """
        self.name = name
        self.on_error = _resolve_on_error(on_error, silent)
        self._enabled = _resolve_enabled(enabled)
        self._warned: set = set()
        # Types stored as text while writing the current message.
        self._converted_types: set = set()
        self.jsonl = jsonl
        if otel_content_max_bytes <= 0:
            raise WizardFlowError("otel_content_max_bytes must be greater than zero")
        if otel_exporter not in OTEL_EXPORTERS:
            raise WizardFlowError(
                "otel_exporter must be 'auto', 'builtin' or 'otel-sdk'"
            )
        if otel_trace_scope not in OTEL_TRACE_SCOPES:
            raise WizardFlowError(
                "otel_trace_scope must be 'workflow' or 'recording'"
            )
        if otel_workflow_name is not None and (
            not isinstance(otel_workflow_name, str)
            or not otel_workflow_name.strip()
            or otel_workflow_name != otel_workflow_name.strip()
        ):
            raise WizardFlowError(
                "otel_workflow_name must be a non-empty string without "
                "leading or trailing whitespace"
            )
        self._otel_configured = otel
        self._otel_endpoint = otel_endpoint
        self._otel_exporter = otel_exporter
        self._otel_trace_scope = otel_trace_scope
        self._otel_workflow_name = otel_workflow_name
        self._otel_root_attributes = self._valid_otel_attributes(otel_attributes)
        self._otel_name = name
        self._otel_include_content = otel_include_content
        self._otel_content_max_bytes = otel_content_max_bytes
        self._export_graph_to_otel = export_graph_to_otel
        self._otel: Optional[OTelBridge] = None
        # Clamp to the hard ceiling: parts are sized for the viewer, and a part
        # past the ceiling loads sluggishly in a browser tab on ordinary
        # hardware.
        self.max_bytes = min(max_bytes, Rotation.MAX_MAX_BYTES)
        if max_bytes > Rotation.MAX_MAX_BYTES:
            logger.warning(
                "max_bytes %d exceeds the %d ceiling; clamped to %d",
                max_bytes,
                Rotation.MAX_MAX_BYTES,
                self.max_bytes,
            )
        self.max_messages = max_messages
        self.meta: Dict[str, Any] = dict(meta or {})
        if description is not None:
            self.meta.setdefault("description", description)

        self._nodes: List[Dict[str, Any]] = [_normalize_node(n) for n in (nodes or [])]
        self._nodes = _apply_node_field(
            self._nodes, node_labels,
            field="label", option_name="node_labels", on_error=self.on_error,
        )
        self._nodes = _apply_node_field(
            self._nodes, node_colors,
            field="color", option_name="node_colors", on_error=self.on_error,
        )
        self._nodes = _apply_node_field(
            self._nodes, node_descriptions,
            field="description", option_name="node_descriptions",
            on_error=self.on_error,
        )
        self._edges: List[Dict[str, str]] = _dedupe_edges(
            [_normalize_edge(e) for e in (edges or [])]
        )
        # Known node ids gate log() when nodes were declared up front.
        self._known: Optional[set] = (
            {n["id"] for n in self._nodes} if nodes is not None else None
        )

        # Guards all mutation of shared recording state (the message registry,
        # the active part, the rotation index) and the file write. Reentrant so
        # a locked public method can call another locked helper. Multi-agent
        # setups end messages concurrently; without this they race on the shared
        # part and the shared temp-file path. Only the log()/end_message()
        # critical sections hold it.
        self._lock = threading.RLock()

        # Insertion-ordered registry of all messages (open + completed).
        self._messages: "Dict[str, _Message]" = {}

        # Output is split into part files. Completed messages of the *active*
        # part stay in memory only to serve to_dict(); writing is append-only
        # and never re-reads them. Sealed parts are fully on disk.
        self._dir, self._prefix, self._suffix = _resolve_output(output_dir, file_prefix)
        self._run_ts = _run_timestamp()
        self._active_index = 1
        self._active_part: List[_Message] = []
        self._active_part_bytes = 0     # bytes appended so far (header included)
        self._part_started = False      # header line written for the active part?

        # Disabled: everything above is validated, but no exporter is built (so
        # missing OTel packages don't matter either).
        if self._otel_configured and self._enabled:
            self._otel = self._create_otel_bridge()
            self._otel.start_run(
                _now_iso(), self._otel_name, self._nodes, self._edges, self.meta
            )

    @classmethod
    def from_langgraph(
        cls,
        app: Any,
        *,
        output_dir: Optional[str] = None,
        file_prefix: str = Defaults.PREFIX,
        name: Optional[str] = None,
        description: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        node_labels: Optional[NodeLabelMap] = None,
        node_colors: Optional[NodeColorMap] = None,
        node_descriptions: Optional[NodeDescriptionMap] = None,
        silent: Optional[bool] = None,
        max_bytes: int = Rotation.DEFAULT_MAX_BYTES,
        max_messages: int = Rotation.DEFAULT_MAX_MESSAGES,
        jsonl: bool = True,
        otel: bool = False,
        otel_endpoint: Optional[str] = None,
        otel_exporter: str = DEFAULT_OTEL_EXPORTER,
        otel_trace_scope: str = DEFAULT_OTEL_TRACE_SCOPE,
        otel_workflow_name: Optional[str] = None,
        otel_attributes: Optional[Mapping[str, Any]] = None,
        otel_include_content: bool = True,
        otel_content_max_bytes: int = DEFAULT_CONTENT_MAX_BYTES,
        export_graph_to_otel: bool = False,
        on_error: Optional[OnError] = None,
        enabled: Optional[bool] = None,
    ) -> "Client":
        """Build a client whose graph is read from a compiled LangGraph ``app``.

        Topology (nodes + directed edges, with a ``conditional`` flag on runtime
        branches) is extracted via duck typing — no langgraph dependency.
        Runtime logging is unchanged; you still call :meth:`log`. When
        disabled, ``app.get_graph()`` is never called.
        """
        enabled = _resolve_enabled(enabled)
        if enabled:
            nodes: Optional[List[Dict[str, Any]]]
            nodes, edges = _topology_from_langgraph(app)
        else:
            # No graph to attach per-node values to, so drop them rather than
            # report every id as unknown.
            nodes, edges = None, []
            node_labels = node_colors = node_descriptions = None
        return cls(
            output_dir=output_dir,
            file_prefix=file_prefix,
            name=name,
            description=description,
            nodes=nodes,
            edges=edges,
            node_labels=node_labels,
            node_colors=node_colors,
            node_descriptions=node_descriptions,
            meta=meta,
            silent=silent,
            on_error=on_error,
            enabled=enabled,
            max_bytes=max_bytes,
            max_messages=max_messages,
            jsonl=jsonl,
            otel=otel,
            otel_endpoint=otel_endpoint,
            otel_exporter=otel_exporter,
            otel_trace_scope=otel_trace_scope,
            otel_workflow_name=otel_workflow_name,
            otel_attributes=otel_attributes,
            otel_include_content=otel_include_content,
            otel_content_max_bytes=otel_content_max_bytes,
            export_graph_to_otel=export_graph_to_otel,
        )

    def _create_otel_bridge(self) -> OTelBridge:
        return create_otel_bridge(
            self._otel_endpoint,
            project_name=self._otel_name,
            trace_scope=self._otel_trace_scope,
            workflow_name=self._otel_workflow_name,
            include_content=self._otel_include_content,
            content_max_bytes=self._otel_content_max_bytes,
            export_graph=self._export_graph_to_otel,
            root_attributes=self._otel_root_attributes,
            exporter=self._otel_exporter,
        )

    def _valid_otel_attributes(
        self, attributes: Optional[Mapping[str, Any]]
    ) -> Dict[str, Any]:
        """Validate ``otel_attributes``; invalid entries raise or are dropped."""
        valid, problems = self._split_otel_attributes(attributes)
        self._report(problems)
        return valid

    @staticmethod
    def _split_otel_attributes(
        attributes: Optional[Mapping[str, Any]],
    ) -> Tuple[Dict[str, Any], List[WizardFlowError]]:
        """Valid entries plus one error per rejected entry, reported later.

        Callers that persist JSONL report the errors only *after* writing, so
        a bad OTel-only value never costs the durable record.
        """
        if attributes is None:
            return {}, []
        valid, errors = split_otel_attributes(attributes)
        return valid, [WizardFlowError(error) for error in errors]

    def _report(self, problems: Iterable[Exception]) -> None:
        for problem in problems:
            self._fail(problem)

    def _otel_safe(self, action: str, call: Callable[[], Any]) -> None:
        """Run one OTel bridge call; a failure there is logged, never raised.

        OTel is an optional projection of the recording. Its failures (an SDK
        or bridge bug, a span in an unexpected state) are not the caller's
        mistake, so ``on_error`` doesn't apply: raising would at best break the
        app and at worst replace its own exception in ``NodeHandle.__exit__``.
        """
        try:
            call()
        except Exception:  # noqa: BLE001 - OTel is optional
            logger.warning(
                "OTel export failed while %s; JSONL is unaffected",
                action,
                exc_info=True,
            )

    # --- recording --------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """Whether this client records anything (see ``init(enabled=...)``)."""
        return self._enabled

    @property
    def silent(self) -> bool:
        """Deprecated read-only view of ``on_error == "warn"``."""
        return self.on_error == Errors.WARN

    def _get_or_create(self, id: str) -> _Message:
        with self._lock:
            msg = self._messages.get(id)
            if msg is None:
                msg = _Message(id, label=None)
                self._messages[id] = msg
            return msg

    def log(
        self,
        id: str,
        node: str,
        label: Optional[str] = None,
        content: Any = None,
        *,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
        otel_attribute: Optional[str] = None,
    ) -> None:
        """Record that ``node`` ran for message ``id``.

        The message is created on first reference. With ``label``/``content`` it
        logs a payload; a bare ``log(id, "node")`` records a visit with no
        payloads. Nothing is written to disk here — :meth:`end_message` is what
        persists the trace.
        """
        if not self._enabled:
            return
        problem = self._otel_attribute_problem(otel_attribute)
        if problem is None and otel_attribute is not None and label is None:
            problem = WizardFlowError("otel_attribute requires a payload label")
        self._record(
            id,
            node,
            label,
            content,
            otel_attribute=None if problem is not None else otel_attribute,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
        )
        if problem is not None:
            self._fail(problem, outcome="OTel key dropped, payload kept")

    @staticmethod
    def _otel_attribute_problem(otel_attribute: Any) -> Optional[WizardFlowError]:
        """Why an exact per-record OTel key is invalid, or ``None``."""
        if otel_attribute is None:
            return None
        error = custom_otel_attribute_error(otel_attribute)
        return WizardFlowError(error) if error is not None else None

    def _record(
        self,
        id: str,
        node: str,
        label: Optional[str],
        content: Any,
        *,
        semantic_type: Optional[str] = None,
        otel_attribute: Optional[str] = None,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
    ) -> None:
        if not self._enabled:
            return
        msg = self._get_or_create(id)
        with self._lock:
            if msg.completed:
                self._fail(
                    WizardFlowError(
                        f"message {id!r} already ended; cannot log to it"
                    ),
                )
                return
            if self._known is not None and node not in self._known:
                self._fail(
                    UnknownNodeError(
                        f"Unknown node {node!r}. Declared nodes: {sorted(self._known)}"
                    ),
                )
                return
            try:
                active, closed, started = msg.log(
                    node,
                    label,
                    content,
                    _now_iso(),
                    semantic_type=semantic_type,
                    otel_attribute=otel_attribute,
                    export_to_jsonl=export_to_jsonl,
                    export_to_otel=export_to_otel,
                )
            except Exception as exc:  # pragma: no cover - defensive
                self._fail(exc)
                return
            bridge = self._otel
            if bridge is None:
                return

            def project() -> None:
                for closed_node, end_timestamp, closed_step in closed:
                    bridge.end_node(
                        id,
                        closed_node,
                        closed_step.get("kind", "generic"),
                        end_timestamp,
                        closed_step["payloads"],
                        msg.meta,
                        error=closed_step.get("error"),
                    )
                if started:
                    bridge.start_node(
                        id,
                        node,
                        active["step"].get("kind", "generic"),
                        active["step"]["timestamp"],
                        self._otel_name,
                    )

            self._otel_safe(f"logging node {node!r} of message {id!r}", project)

    def log_input(
        self,
        id: str,
        node: str,
        value: Any,
        *,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
        otel_attribute: Optional[str] = None,
    ) -> None:
        """Record the node's input.

        ``otel_attribute`` additionally exports the value under that exact
        span attribute; the automatic ``gen_ai.*`` projection is kept.
        """
        self._record_semantic_content(
            id, node, "input", value,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
            otel_attribute=otel_attribute,
        )

    def log_output(
        self,
        id: str,
        node: str,
        value: Any,
        *,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
        otel_attribute: Optional[str] = None,
    ) -> None:
        """Record the node's output.

        ``otel_attribute`` additionally exports the value under that exact
        span attribute; the automatic ``gen_ai.*`` projection is kept.
        """
        self._record_semantic_content(
            id, node, "output", value,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
            otel_attribute=otel_attribute,
        )

    def _record_semantic_content(
        self,
        id: str,
        node: str,
        semantic_type: str,
        value: Any,
        *,
        export_to_jsonl: bool,
        export_to_otel: bool,
        otel_attribute: Optional[str],
    ) -> None:
        if not self._enabled:
            return
        problem = self._otel_attribute_problem(otel_attribute)
        self._record(
            id,
            node,
            semantic_type,
            value,
            semantic_type=semantic_type,
            otel_attribute=None if problem is not None else otel_attribute,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
        )
        if problem is not None:
            self._fail(problem, outcome="OTel key dropped, payload kept")

    def log_usage(
        self,
        id: str,
        node: str,
        *,
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
    ) -> None:
        if not self._enabled:
            return
        if input_tokens is None and output_tokens is None:
            self._fail(WizardFlowError("log_usage requires at least one token count"))
            return
        for name, value in (
            ("input_tokens", input_tokens),
            ("output_tokens", output_tokens),
        ):
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 0
            ):
                self._fail(WizardFlowError(f"{name} must be a non-negative integer"))
                return
        usage: Dict[str, int] = {}
        if input_tokens is not None:
            usage["inputTokens"] = input_tokens
        if output_tokens is not None:
            usage["outputTokens"] = output_tokens
        self._record(
            id,
            node,
            "usage",
            usage,
            semantic_type="usage",
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
        )

    def log_model_parameters(
        self,
        id: str,
        node: str,
        *,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
        **parameters: Any,
    ) -> None:
        if not self._enabled:
            return
        canonical = {
            canonical_model_key(key): value for key, value in parameters.items()
        }
        self._record(
            id,
            node,
            "model_parameters",
            canonical,
            semantic_type="model_parameters",
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
        )

    def _normalize_kind(self, kind: Optional[str]) -> str:
        normalized = kind or "generic"
        if normalized in NODE_KINDS:
            return normalized
        problem = WizardFlowError(
            f"Unknown node kind {normalized!r}. Expected one of {sorted(NODE_KINDS)}"
        )
        self._fail(problem, outcome="using 'generic'")
        return "generic"

    def start_node(self, id: str, node: str, kind: Optional[str] = None) -> None:
        """Mark the explicit start of ``node`` execution for message ``id``."""
        if not self._enabled:
            return
        resolved_kind = self._normalize_kind(kind)
        msg = self._get_or_create(id)
        with self._lock:
            if msg.completed:
                logger.warning(
                    "start_node: message %r already ended; ignored", id
                )
                return
            if self._known is not None and node not in self._known:
                self._fail(
                    UnknownNodeError(
                        f"Unknown node {node!r}. Declared nodes: {sorted(self._known)}"
                    ),
                )
                return
            timestamp = _now_iso()
            if not msg.start_node(node, timestamp, resolved_kind):
                logger.warning(
                    "start_node: node %r is already active for message %r; ignored",
                    node,
                    id,
                )
            elif self._otel is not None:
                bridge = self._otel
                self._otel_safe(
                    f"starting node {node!r} of message {id!r}",
                    lambda: bridge.start_node(
                        id, node, resolved_kind, timestamp, self._otel_name
                    ),
                )

    def node(
        self, message_id: str, node_id: str, kind: Optional[str] = None
    ) -> "NodeHandle":
        """Scope one node execution and close it even when the body raises."""
        return NodeHandle(self, message_id, node_id, kind)

    def workflow(self) -> "WorkflowRun":
        """Scope one workflow execution; leaving the block ends its message.

        The message id is generated for you (``run.message_id``). In
        ``otel_trace_scope="workflow"`` the block is exactly one OTel trace
        rooted at an ``invoke_workflow`` span. Nested workflows in the same
        execution context are rejected; threads and asyncio tasks each get
        their own.
        """
        return WorkflowRun(self)

    def _begin_workflow(self) -> str:
        if not self._enabled:
            # Still a fresh id, so apps can log/correlate it; never registered.
            return Ids.WORKFLOW_ID_FORMAT.format(
                hex=uuid.uuid4().hex[: Ids.WORKFLOW_ID_HEX_CHARS]
            )
        with self._lock:
            while True:
                message_id = Ids.WORKFLOW_ID_FORMAT.format(
                    hex=uuid.uuid4().hex[: Ids.WORKFLOW_ID_HEX_CHARS]
                )
                if message_id not in self._messages:
                    break
            self._get_or_create(message_id)
            if self._otel is not None:
                try:
                    self._otel.start_workflow(message_id, _now_iso())
                except Exception:  # noqa: BLE001 - OTel is optional
                    logger.warning(
                        "OTel export failed while starting workflow %r",
                        message_id,
                        exc_info=True,
                    )
            return message_id

    def _use_workflow(self, message_id: str) -> Any:
        bridge = self._otel
        if bridge is None:
            return contextlib.nullcontext()
        try:
            return bridge.use_workflow(message_id)
        except Exception:  # noqa: BLE001 - OTel is optional
            logger.warning("OTel context activation failed", exc_info=True)
            return contextlib.nullcontext()

    def log_error(
        self, id: str, node: str, error: Union[BaseException, str]
    ) -> None:
        """Mark ``node``'s current execution as failed.

        For an error the node handles itself. One that leaves a
        ``with trace.node(...)`` block is recorded without this. Only the type
        and message are stored, never the stack trace.
        """
        if not self._enabled:
            return
        with self._lock:
            msg = self._messages.get(id)
            if msg is None or node not in msg._active_nodes:
                # Opens the visit; also where unknown nodes are reported.
                self._record(id, node, None, None)
                msg = self._messages.get(id)
            if msg is not None and not msg.completed:
                msg.set_error(node, error_record(error))

    def end_node(self, id: str, node: str) -> None:
        """Mark the explicit end of ``node`` execution for message ``id``."""
        self._end_node(id, node, None)

    def _end_node(self, id: str, node: str, error: Optional[BaseException]) -> None:
        if not self._enabled:
            return
        with self._lock:
            if self._known is not None and node not in self._known:
                # Never replace an error the node body is already raising.
                if error is None:
                    self._fail(
                        UnknownNodeError(
                            f"Unknown node {node!r}. Declared nodes: {sorted(self._known)}"
                        ),
                    )
                return
            msg = self._messages.get(id)
            timestamp = _now_iso()
            failure = None if is_control_flow(error) else error
            if failure is not None and msg is not None and not msg.completed:
                msg.set_error(node, error_record(failure))
            step = (
                None
                if msg is None or msg.completed
                else msg.end_node(node, timestamp)
            )
            if step is None:
                logger.warning(
                    "end_node: node %r is not active for message %r; ignored",
                    node,
                    id,
                )
            elif self._otel is not None:
                # Runs inside NodeHandle.__exit__: a failure here must never
                # replace the exception the node body is raising.
                bridge, ended = self._otel, step
                self._otel_safe(
                    f"ending node {node!r} of message {id!r}",
                    lambda: bridge.end_node(
                        id,
                        node,
                        ended.get("kind", "generic"),
                        timestamp,
                        ended["payloads"],
                        msg.meta,
                        error=failure or ended.get("error"),
                    ),
                )

    def end_message(
        self,
        id: str,
        title: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        *,
        error: Union[BaseException, str, None] = None,
        otel_attributes: Optional[Mapping[str, Any]] = None,
    ) -> Optional[str]:
        """Finalize message ``id`` and append it to the active part. Returns its path.

        This is the **only** thing that writes to disk; :meth:`log` just
        accumulates in memory. Optional ``title`` sets the message's human title;
        optional ``meta`` attaches flat metadata about the message as a whole
        (outcome, latency, user id, …) — keep values short scalars, like the
        trace-level ``meta``; large structured data belongs in :meth:`log`
        payloads. ``error`` marks the whole message as failed; ``workflow()``
        does that itself when its block raises. ``otel_attributes`` sets exact OTel keys (e.g. ``session.id``,
        ``user.id``) on this workflow's root span; they are OTel-only and never
        written to JSONL. Exactly one line is appended per ended message — O(1)
        however large the part already is. If the active part would exceed
        ``max_bytes`` (or holds ``max_messages`` already), it is sealed and the
        message starts a fresh part (rotation happens only at message
        boundaries). Idempotent: a second end on the same id won't append twice.
        Returns ``None`` when the client is disabled.
        """
        if not self._enabled:
            return None
        attributes, problems = self._split_otel_attributes(otel_attributes)
        path = self._finish_message(id, title, meta, attributes, error)
        self._report(problems)
        return path

    def _finish_message(
        self,
        id: str,
        title: Optional[str],
        meta: Optional[Mapping[str, Any]],
        otel_attributes: Mapping[str, Any],
        error: Union[BaseException, str, None],
    ) -> Optional[str]:
        """The one finalization path shared by end_message() and workflow()."""
        if not self._enabled:
            return None
        with self._lock:
            msg = self._messages.get(id)
            if msg is None:
                self._fail(WizardFlowError(f"end_message: unknown message {id!r}"))
                return self._active_path
            if not msg.completed:
                if title is not None:
                    msg.label = title
                if meta is not None:
                    msg.meta = dict(meta)
                failure = (
                    None
                    if isinstance(error, BaseException) and is_control_flow(error)
                    else error
                )
                if failure is not None:
                    msg.error = error_record(failure)
                msg.otel_attributes.update(otel_attributes)
                closed = msg.close_open_nodes()
                if self._otel is not None:
                    # OTel is an optional projection: a failure there must
                    # never prevent the durable JSONL record below.
                    try:
                        for node, end_timestamp, step in closed:
                            self._otel.end_node(
                                id,
                                node,
                                step.get("kind", "generic"),
                                end_timestamp,
                                step["payloads"],
                                msg.meta,
                                error=step.get("error"),
                            )
                        self._otel.end_workflow(
                            id,
                            _now_iso(),
                            title=msg.label,
                            meta=msg.meta,
                            attributes=msg.otel_attributes,
                            error=failure if isinstance(failure, BaseException) else msg.error,
                        )
                    except Exception:  # noqa: BLE001 - keep JSONL durable
                        logger.warning(
                            "OTel export failed while ending message %r; "
                            "JSONL is unaffected",
                            id,
                            exc_info=True,
                        )
                msg.completed = True
                if not self.jsonl:
                    self._active_part.append(msg)
                    return self._active_path
                self._converted_types.clear()
                line = self._render_line(
                    {Records.TYPE_KEY: Records.MESSAGE, **msg.to_dict()}
                )
                try:
                    self._rotate_if_needed(len(line.encode("utf-8")))
                    self._active_part.append(msg)
                    self._append_to_part(line)
                except OSError as exc:
                    # A full disk or vanished directory is a tracing failure,
                    # not the app's: by default the record is dropped and
                    # logged rather than raised into the caller.
                    self._fail(exc, outcome="message not written")
                if self._converted_types:
                    # Reported only now, so the message is on disk either way.
                    problem = WizardFlowError(
                        "Recorded values are not JSON-compatible: "
                        f"{sorted(self._converted_types)}"
                    )
                    if error is None:
                        self._fail(problem, outcome="stored as text")
                    else:
                        # The app is already raising; don't replace its error.
                        logger.warning("%s; stored as text", problem)
            return self._active_path

    def reinit(
        self,
        name: Optional[str] = None,
        description: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        *,
        jsonl: bool = True,
        otel: bool = True,
        otel_attributes: Optional[Mapping[str, Any]] = None,
    ) -> Optional[str]:
        """Independently start a new JSONL run and/or OTel trace.

        ``otel_attributes``, when given with ``otel=True``, replaces the
        init-level root attributes for workflows (or the recording root)
        started afterwards.

        For natural boundaries in a long-lived process (a new user session, a
        new day): the next ended message opens a fresh timestamped entry file.
        The old file is left exactly as it is — **no seal record**, because this
        is a new run, not a rotation (a seal means "continue at nextPart").

        Open (un-ended) messages carry over: a message is written to whichever
        file is active when its :meth:`end_message` arrives. Completed messages
        are dropped from the registry, so their ids become reusable in the new
        trace. ``name`` / ``description`` / ``meta`` replace the current values
        when given; otherwise the old ones are kept. Returns the new trace path,
        or ``None`` when the client is disabled.
        """
        if not self._enabled:
            return None
        with self._lock:
            if jsonl and self.jsonl:
                if name is not None:
                    self.name = name
                if meta is not None:
                    self.meta = dict(meta)
                if description is not None:
                    self.meta["description"] = description
                self._messages = {
                    mid: m for mid, m in self._messages.items() if not m.completed
                }
                # A reinit within the same millisecond would reuse the current
                # filename and append a second header to it; spin until new.
                new_ts = _run_timestamp()
                while new_ts == self._run_ts:
                    new_ts = _run_timestamp()
                self._run_ts = new_ts
                self._active_index = 1
                self._active_part = []
                self._active_part_bytes = 0
                self._part_started = False
                logger.info(
                    "reinitialized JSONL; next trace file is %s",
                    os.path.basename(self._active_path),
                )
            problems: List[WizardFlowError] = []
            if otel and self._otel_configured:
                if name is not None:
                    self._otel_name = name
                if otel_attributes is not None:
                    self._otel_root_attributes, problems = (
                        self._split_otel_attributes(otel_attributes)
                    )
                timestamp = _now_iso()

                def restart() -> None:
                    if self._otel is None:
                        self._otel = self._create_otel_bridge()
                        self._otel.start_run(
                            timestamp, self._otel_name, self._nodes, self._edges, self.meta
                        )
                        return
                    if otel_attributes is not None:
                        self._otel.set_root_attributes(self._otel_root_attributes)
                    self._otel.reinit_run(
                        timestamp,
                        timestamp,
                        self._otel_name,
                        self._nodes,
                        self._edges,
                        self.meta,
                    )

                # reinit() runs mid-process (a new session, a new day), so the
                # startup fail-fast allowance doesn't cover it.
                self._otel_safe("reinitializing the OTel trace", restart)
            path = self._active_path
        self._report(problems)
        return path

    def close_otel(self) -> None:
        """End and flush only WizardFlow's OTel output; JSONL is unaffected.

        A flush that doesn't complete is logged as a warning, never raised.
        """
        with self._lock:
            bridge = self._otel
            if bridge is None:
                return
            self._otel = None
            self._otel_safe("closing the OTel trace", lambda: bridge.close(_now_iso()))

    def _fail(self, exc: Exception, *, outcome: str = "ignored") -> None:
        """Raise ``exc`` under ``on_error="raise"``; otherwise warn once.

        Warn-once keys on the exact message, so a misspelled node inside a hot
        loop logs one line, not one per call.
        """
        if self.on_error == Errors.RAISE:
            raise exc
        key = (type(exc), str(exc))
        if key in self._warned:
            return
        if len(self._warned) < Logging.WARN_ONCE_MAX:
            self._warned.add(key)
        logger.warning("%s; %s", exc, outcome)

    # --- output & rotation ------------------------------------------------

    @property
    def current_path(self) -> Optional[str]:
        """Path of the part currently being written; ``None`` when disabled."""
        return self._active_path if self._enabled else None

    @property
    def _active_path(self) -> str:
        return self._part_filename(self._active_index)

    def _part_filename(self, index: int) -> str:
        if index == 1:
            name = Rotation.RUN_NAME_FORMAT.format(
                prefix=self._prefix,
                timestamp=self._run_ts,
                suffix=self._suffix,
            )
        else:
            name = Rotation.PART_NAME_FORMAT.format(
                prefix=self._prefix,
                timestamp=self._run_ts,
                index=index,
                suffix=self._suffix,
            )
        return os.path.join(self._dir, name) if self._dir else name

    def _rotate_if_needed(self, incoming_bytes: int) -> None:
        """Seal the active part and start a new one if the next message won't fit.

        Rotation only happens at a message boundary, and never on an empty part
        — a lone message larger than the cap gets its own oversized part rather
        than being split.
        """
        if not self._active_part:
            return
        over_bytes = self._active_part_bytes + incoming_bytes > self.max_bytes
        over_count = len(self._active_part) >= self.max_messages
        if not over_bytes and not over_count:
            return
        sealed = self._active_index
        self._active_index += 1
        # The seal line is the sealed part's last record; its presence is what
        # marks a part as complete (an active part has no seal).
        self._append_line(
            self._part_filename(sealed),
            self._render_line(
                {
                    Records.TYPE_KEY: Records.SEAL,
                    "nextPart": os.path.basename(self._active_path),
                }
            ),
        )
        self._active_part = []
        self._active_part_bytes = 0
        self._part_started = False
        logger.info(
            "part %d reached its cap (%d bytes / %d messages); rotated to %s",
            sealed,
            self.max_bytes,
            self.max_messages,
            os.path.basename(self._active_path),
        )

    def to_dict(self) -> Dict[str, Any]:
        """Return the active part as an assembled ``AgentTraceFile`` dict."""
        with self._lock:
            return self._render_part(self._active_index, self._active_part)

    def to_json(self, *, indent: Optional[int] = Output.DEFAULT_INDENT) -> str:
        return dumps_safe(self.to_dict(), indent=indent)[0]

    def _header_fields(self, index: int) -> Dict[str, Any]:
        """Everything an ``AgentTraceFile`` carries except ``messages``."""
        fields: Dict[str, Any] = {"version": Schema.VERSION}
        if self.name is not None:
            fields["name"] = self.name
        meta = dict(self.meta)
        # Part metadata appears only once the trace has actually split, so a
        # single-part trace stays clean (no spurious part: 1). Forward chaining
        # lives in the seal record — an append-only writer can't know nextPart
        # when the header is written.
        if index > 1:
            meta["part"] = index
            meta["prevPart"] = os.path.basename(self._part_filename(index - 1))
        if meta:
            fields["meta"] = meta
        fields["graph"] = {"nodes": self._nodes, "edges": self._edges}
        return fields

    def _render_part(self, index: int, messages: List[_Message]) -> Dict[str, Any]:
        trace = self._header_fields(index)
        trace["messages"] = [m.to_dict() for m in messages]
        return trace

    def _render_line(self, record: Dict[str, Any]) -> str:
        # One record per line: compact separators, no indent. json.dumps
        # escapes any newline inside values, so a record can't span lines.
        line, converted = dumps_safe(record, separators=(",", ":"))
        self._converted_types |= converted
        return line

    def _append_to_part(self, message_line: str) -> None:
        """Append a message line to the active part, opening it with a header
        line first if this is the part's first write."""
        path = self._part_filename(self._active_index)
        if not self._part_started:
            header = self._render_line(
                {Records.TYPE_KEY: Records.HEADER, **self._header_fields(self._active_index)}
            )
            self._append_line(path, header)
            self._active_part_bytes += len(header.encode("utf-8")) + 1
            self._part_started = True
        self._append_line(path, message_line)
        self._active_part_bytes += len(message_line.encode("utf-8")) + 1

    def _append_line(self, path: str, line: str) -> None:
        if self._dir:
            os.makedirs(self._dir, exist_ok=True)
        # newline="\n" so Windows doesn't translate to \r\n; open-per-append so
        # every ended message is durable on disk the moment end_message returns.
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")


class WorkflowRun:
    """One workflow execution, yielded by :meth:`Client.workflow`.

    Owns a generated message id. Record nodes with :meth:`node`, supply the
    final title/meta/OTel attributes with :meth:`set_info`, and leave the
    ``with`` block to end the message — there is no separate end call.
    """

    def __init__(self, client: Client):
        self._client = client
        self._message_id: Optional[str] = None
        self._title: Optional[str] = None
        self._meta: Optional[Dict[str, Any]] = None
        self._otel_attributes: Dict[str, Any] = {}
        self._token: Optional[contextvars.Token] = None
        self._otel_scope: Any = None
        self._state = "new"  # new -> active -> ended

    @property
    def message_id(self) -> str:
        """The generated message id, for correlation with your own logs."""
        if self._message_id is None:
            raise WizardFlowError("workflow has not started; use it in a with block")
        return self._message_id

    def __enter__(self) -> "WorkflowRun":
        if self._state != "new":
            raise WizardFlowError("a WorkflowRun can only be entered once")
        if _ACTIVE_WORKFLOW.get() is not None:
            raise WizardFlowError(
                "nested trace.workflow() blocks are not supported; a workflow "
                "is already active in this context"
            )
        self._message_id = self._client._begin_workflow()
        self._token = _ACTIVE_WORKFLOW.set(self)
        self._state = "active"
        scope = self._client._use_workflow(self._message_id)
        try:
            scope.__enter__()
            self._otel_scope = scope
        except Exception:  # noqa: BLE001 - OTel is optional
            logger.warning("OTel context activation failed", exc_info=True)
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self._state = "ended"
        try:
            self._client._finish_message(
                self.message_id,
                self._title,
                self._meta,
                self._otel_attributes,
                exc if isinstance(exc, BaseException) else None,
            )
        finally:
            scope, self._otel_scope = self._otel_scope, None
            if scope is not None:
                try:
                    scope.__exit__(None, None, None)
                except Exception:  # noqa: BLE001 - OTel is optional
                    logger.warning("OTel context deactivation failed", exc_info=True)
            if self._token is not None:
                _ACTIVE_WORKFLOW.reset(self._token)
                self._token = None
        # Never swallow the body's exception.

    def node(self, node_id: str, kind: Optional[str] = None) -> "NodeHandle":
        """Scope one node execution within this workflow."""
        return self._client.node(self.message_id, node_id, kind=kind)

    def set_info(
        self,
        *,
        title: Optional[str] = None,
        meta: Optional[Mapping[str, Any]] = None,
        otel_attributes: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Store the final title, ``meta`` and root ``otel_attributes``.

        May be called any number of times inside the block: a title replaces
        the previous one, ``meta`` and ``otel_attributes`` merge shallowly.
        Nothing is written or ended here; leaving the block does that.
        """
        if self._state != "active":
            self._client._fail(
                WizardFlowError("set_info() called outside an active workflow block"),
            )
            return
        if not self._client.enabled:
            return
        if title is not None:
            self._title = title
        if meta is not None:
            self._meta = {**(self._meta or {}), **dict(meta)}
        self._otel_attributes.update(self._client._valid_otel_attributes(otel_attributes))


class NodeHandle:
    """Logging handle yielded by :meth:`Client.node`."""

    def __init__(
        self,
        client: Client,
        message_id: str,
        node_id: str,
        kind: Optional[str],
    ):
        self._client = client
        self._message_id = message_id
        self._node_id = node_id
        self._kind = kind

    def __enter__(self) -> "NodeHandle":
        self._client.start_node(self._message_id, self._node_id, kind=self._kind)
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        # The exception still propagates; the span just records where it hit.
        self._client._end_node(
            self._message_id,
            self._node_id,
            exc if isinstance(exc, BaseException) else None,
        )

    def log(
        self,
        label: str,
        value: Any,
        *,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
        otel_attribute: Optional[str] = None,
    ) -> None:
        self._client.log(
            self._message_id,
            self._node_id,
            label,
            value,
            otel_attribute=otel_attribute,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
        )

    def log_input(
        self,
        value: Any,
        *,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
        otel_attribute: Optional[str] = None,
    ) -> None:
        self._client.log_input(
            self._message_id,
            self._node_id,
            value,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
            otel_attribute=otel_attribute,
        )

    def log_output(
        self,
        value: Any,
        *,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
        otel_attribute: Optional[str] = None,
    ) -> None:
        self._client.log_output(
            self._message_id,
            self._node_id,
            value,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
            otel_attribute=otel_attribute,
        )

    def log_error(self, error: Union[BaseException, str]) -> None:
        """Mark this execution as failed by an error the node handles itself."""
        self._client.log_error(self._message_id, self._node_id, error)

    def log_usage(
        self,
        *,
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
    ) -> None:
        self._client.log_usage(
            self._message_id,
            self._node_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
        )

    def log_model_parameters(
        self,
        *,
        export_to_jsonl: bool = True,
        export_to_otel: bool = True,
        **parameters: Any,
    ) -> None:
        self._client.log_model_parameters(
            self._message_id,
            self._node_id,
            export_to_jsonl=export_to_jsonl,
            export_to_otel=export_to_otel,
            **parameters,
        )
