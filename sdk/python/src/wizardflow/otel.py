"""Optional OpenTelemetry trace bridge.

OpenTelemetry is imported dynamically only when an application enables this
output. WizardFlow never installs or mutates the application's global tracer
provider.
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import threading
from datetime import datetime, timezone
from importlib import import_module
from typing import Any, ContextManager, Dict, Iterable, Mapping, Optional, Tuple, Union

from .constants import Logging
from .errors import error_record, error_type
from .otel_mapping import (
    DEFAULT_CONTENT_MAX_BYTES,
    DEFAULT_GRAPH_MAX_BYTES,
    map_graph_event,
    map_node_attributes,
    map_run_attributes,
    map_workflow_attributes,
    map_workflow_result_attributes,
    workflow_span_name,
)

OTEL_INSTALL = (
    "pip install opentelemetry-api opentelemetry-sdk "
    "opentelemetry-exporter-otlp-proto-http"
)
logger = logging.getLogger(Logging.LOGGER_NAME)
PROJECT_NAME_RESOURCE = "openinference.project.name"
OTEL_TRACE_SCOPES = frozenset({"workflow", "recording"})
DEFAULT_OTEL_TRACE_SCOPE = "workflow"
# How live export to an endpoint sends: the OTel SDK when installed, else the
# built-in sender (``auto``), or one of them by name.
OTEL_EXPORTERS = frozenset({"auto", "builtin", "otel-sdk"})
DEFAULT_OTEL_EXPORTER = "auto"


class OTelConfigurationError(RuntimeError):
    """Raised when optional OpenTelemetry packages are unavailable."""


class OTelExportError(RuntimeError):
    """Raised by the offline exporter when spans could not be flushed.

    Live recording never raises this: there a failed flush is only logged.
    """


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _nanoseconds(timestamp: str) -> int:
    # Integer math: `timestamp() * 1e9` goes through a float and turns
    # 10:00:01.250000 into …01.249999999, a microsecond early.
    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()  # naive means local time, as timestamp() assumes
    delta = parsed - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


class OTelBridge:
    """Own workflow/run/node spans while delegating record semantics to the mapper."""

    def __init__(
        self,
        tracer: Any,
        *,
        trace_api: Any = None,
        provider: Any = None,
        trace_scope: str = DEFAULT_OTEL_TRACE_SCOPE,
        workflow_name: Optional[str] = None,
        include_content: bool = True,
        content_max_bytes: int = DEFAULT_CONTENT_MAX_BYTES,
        export_graph: bool = False,
        graph_max_bytes: int = DEFAULT_GRAPH_MAX_BYTES,
        root_attributes: Optional[Mapping[str, Any]] = None,
    ):
        self._tracer = tracer
        self._trace_api = trace_api
        self._provider = provider
        self._trace_scope = trace_scope
        self._workflow_name = workflow_name
        self._include_content = include_content
        self._content_max_bytes = content_max_bytes
        self._export_graph = export_graph
        self._graph_max_bytes = graph_max_bytes
        self._root_attributes = dict(root_attributes or {})
        self._run_span: Any = None
        self._run_context: Any = None
        # One independent root span and parent context per open workflow,
        # keyed by message id. Each keeps the context captured at creation, so
        # a reinitialization never moves an already-open workflow.
        self._workflow_roots: Dict[str, Tuple[Any, Any]] = {}
        self._warned_recording_attributes = False
        self._trace_name: Optional[str] = None
        self._run_attributes: Dict[str, Any] = {}
        self._nodes: Tuple[Mapping[str, Any], ...] = ()
        self._edges: Tuple[Mapping[str, Any], ...] = ()
        self._spans: Dict[Tuple[str, str], Any] = {}
        self._lock = threading.RLock()
        self._closed = False
        # Ending a WizardFlow-owned run span is safe in global-provider mode;
        # ``close`` only shuts down the provider when it is our private one.
        # An explicit close() unregisters this, so a closed bridge isn't kept
        # alive by the atexit list until the process ends.
        self._at_exit = False
        atexit.register(self._close_at_exit)

    def set_root_attributes(self, attributes: Mapping[str, Any]) -> None:
        """Replace the attributes applied to roots started from now on."""
        with self._lock:
            self._root_attributes = dict(attributes)

    def _set_span_in_context(self, span: Any) -> Any:
        set_context = getattr(self._trace_api, "set_span_in_context", None)
        return set_context(span) if callable(set_context) else None

    def _internal_kind(self) -> Dict[str, Any]:
        span_kind = getattr(self._trace_api, "SpanKind", None)
        internal = getattr(span_kind, "INTERNAL", None)
        return {"kind": internal} if internal is not None else {}

    def _add_graph_event(self, span: Any) -> None:
        graph_attributes = map_graph_event(
            self._nodes, self._edges, max_bytes=self._graph_max_bytes
        )
        span.add_event("wizardflow.graph", attributes=graph_attributes)
        if graph_attributes.get("wizardflow.graph.omitted"):
            logger.warning(
                "OTel graph content exceeded %d bytes; emitted summary only",
                self._graph_max_bytes,
            )

    def start_run(
        self,
        timestamp: str,
        trace_name: Optional[str],
        nodes: Iterable[Mapping[str, Any]],
        edges: Iterable[Mapping[str, Any]],
        meta: Optional[Mapping[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._closed = False
            self._trace_name = trace_name
            self._nodes = tuple(nodes)
            self._edges = tuple(edges)
            self._run_attributes = map_run_attributes(
                meta=meta,
                include_content=self._include_content,
                content_max_bytes=self._content_max_bytes,
            )
            if self._trace_scope == "workflow":
                return
            attributes: Dict[str, Any] = {**self._root_attributes, **self._run_attributes}
            if trace_name is not None:
                attributes["wizardflow.trace.name"] = trace_name
            self._run_span = self._tracer.start_span(
                "wizardflow.run",
                start_time=_nanoseconds(timestamp),
                attributes=attributes,
            )
            self._run_context = self._set_span_in_context(self._run_span)
            if self._export_graph:
                self._add_graph_event(self._run_span)

    def reinit_run(
        self,
        end_timestamp: str,
        start_timestamp: str,
        trace_name: Optional[str],
        nodes: Iterable[Mapping[str, Any]],
        edges: Iterable[Mapping[str, Any]],
        meta: Optional[Mapping[str, Any]] = None,
    ) -> None:
        with self._lock:
            if self._trace_scope == "recording":
                self._end_run(end_timestamp)
            self.start_run(start_timestamp, trace_name, nodes, edges, meta)

    def _start_workflow_root(self, message_id: str, timestamp: str) -> Any:
        """The single builder for workflow roots (live, low-level and offline)."""
        root = self._workflow_roots.get(message_id)
        if root is not None:
            return root[1]
        attributes: Dict[str, Any] = {
            **self._root_attributes,
            **self._run_attributes,
            **map_workflow_attributes(
                message_id=message_id,
                workflow_name=self._workflow_name,
                trace_name=self._trace_name,
            ),
        }
        span = self._tracer.start_span(
            workflow_span_name(self._workflow_name),
            start_time=_nanoseconds(timestamp),
            attributes=attributes,
            **self._internal_kind(),
        )
        context = self._set_span_in_context(span)
        self._workflow_roots[message_id] = (span, context)
        if self._export_graph:
            self._add_graph_event(span)
        return context

    def start_workflow(self, message_id: str, timestamp: str) -> None:
        """Start a workflow root at an explicit boundary (context API, offline)."""
        if self._trace_scope != "workflow":
            return
        with self._lock:
            self._start_workflow_root(message_id, timestamp)

    def use_workflow(self, message_id: str) -> ContextManager[Any]:
        """Make a workflow root the current span while the workflow block runs.

        Auto-instrumented operations inside the block (HTTP clients, model
        SDKs) then parent under the workflow. Exceptions are recorded by
        :meth:`end_workflow`, not here.
        """
        with self._lock:
            root = self._workflow_roots.get(message_id)
        use_span = getattr(self._trace_api, "use_span", None)
        if root is None or not callable(use_span):
            return contextlib.nullcontext()
        return use_span(
            root[0],
            end_on_exit=False,
            record_exception=False,
            set_status_on_exception=False,
        )

    def start_node(
        self,
        message_id: str,
        node: str,
        kind: str,
        timestamp: str,
        trace_name: Optional[str],
    ) -> None:
        attributes: Dict[str, Any] = {
            "wizardflow.message.id": message_id,
            "wizardflow.node.id": node,
            "wizardflow.node.kind": kind,
        }
        if trace_name is not None:
            attributes["wizardflow.trace.name"] = trace_name
        kwargs: Dict[str, Any] = {
            "start_time": _nanoseconds(timestamp),
            "attributes": attributes,
        }
        with self._lock:
            # A low-level message has no explicit start: its root is created
            # lazily from the first node's start time.
            context = (
                self._start_workflow_root(message_id, timestamp)
                if self._trace_scope == "workflow"
                else self._run_context
            )
            if context is not None:
                kwargs["context"] = context
            self._spans[(message_id, node)] = self._tracer.start_span(node, **kwargs)

    def end_node(
        self,
        message_id: str,
        node: str,
        kind: str,
        timestamp: str,
        payloads: Iterable[Mapping[str, Any]],
        message_meta: Optional[Mapping[str, Any]] = None,
        *,
        error: Union[BaseException, Mapping[str, str], None] = None,
    ) -> None:
        with self._lock:
            span = self._spans.pop((message_id, node), None)
        if span is None:
            return
        attributes = map_node_attributes(
            message_id=message_id,
            node_id=node,
            kind=kind,
            payloads=payloads,
            message_meta=message_meta,
            include_content=self._include_content,
            content_max_bytes=self._content_max_bytes,
        )
        for name, value in attributes.items():
            span.set_attribute(name, value)
        if error is not None:
            self._mark_error(span, error)
        span.end(end_time=_nanoseconds(timestamp))

    def _mark_error(
        self, span: Any, error: Union[BaseException, Mapping[str, str]]
    ) -> None:
        """Record ``error`` on ``span``: ``error.type``, exception event, status.

        A mapping is an already recorded error (``errors.error_record``), from a
        trace file or ``log_error()``: it has no exception object behind it.
        """
        if isinstance(error, BaseException):
            description = error_record(error)["message"]
            span.set_attribute("error.type", error_type(error))
            record_exception = getattr(span, "record_exception", None)
            if callable(record_exception):
                record_exception(error)
        else:
            type_name = str(error.get("type") or "error")
            description = str(error.get("message") or "")
            span.set_attribute("error.type", type_name)
            add_event = getattr(span, "add_event", None)
            if callable(add_event):
                add_event(
                    "exception",
                    {"exception.type": type_name, "exception.message": description},
                )
        status_cls = getattr(self._trace_api, "Status", None)
        status_code = getattr(getattr(self._trace_api, "StatusCode", None), "ERROR", None)
        set_status = getattr(span, "set_status", None)
        if status_cls is not None and status_code is not None and callable(set_status):
            set_status(status_cls(status_code, description or None))

    def end_workflow(
        self,
        message_id: str,
        timestamp: str,
        *,
        title: Optional[str] = None,
        meta: Optional[Mapping[str, Any]] = None,
        attributes: Optional[Mapping[str, Any]] = None,
        error: Union[BaseException, Mapping[str, str], None] = None,
    ) -> None:
        """Apply final execution details to a workflow root and end it.

        A message that never started a node still gets a zero-child root, so
        an explicitly ended execution is always represented. In recording
        scope there is no per-workflow root: per-workflow ``attributes`` are
        ignored (with one warning) rather than attached to the recording root,
        because backends treat session/user identity as a whole-trace property.
        """
        if self._trace_scope != "workflow":
            if attributes and not self._warned_recording_attributes:
                self._warned_recording_attributes = True
                logger.warning(
                    "per-workflow otel_attributes are ignored in "
                    "otel_trace_scope='recording' (there is no workflow root); "
                    "use otel_trace_scope='workflow' or init(otel_attributes=...)"
                )
            return
        with self._lock:
            self._start_workflow_root(message_id, timestamp)
            span = self._workflow_roots.pop(message_id)[0]
        final = map_workflow_result_attributes(
            title=title,
            meta=meta,
            include_content=self._include_content,
            content_max_bytes=self._content_max_bytes,
        )
        # Application attributes are applied last: they may override
        # init-level root attributes but never the protected keys (validated
        # before they reach the bridge).
        final.update(attributes or {})
        for name, value in final.items():
            span.set_attribute(name, value)
        if error is not None:
            self._mark_error(span, error)
        span.end(end_time=_nanoseconds(timestamp))

    def _end_run(self, timestamp: str) -> None:
        span = self._run_span
        self._run_span = None
        self._run_context = None
        if span is not None:
            span.end(end_time=_nanoseconds(timestamp))

    def _close_at_exit(self) -> None:
        # Never unregister from inside the atexit run itself.
        self._at_exit = True
        self.close()

    def close(self, timestamp: Optional[str] = None) -> bool:
        """End the run and open workflows; shut down only a WizardFlow-owned provider.

        Never raises: like the OTel SDK's own ForceFlush/Shutdown, it only
        reports. Returns ``False`` (after logging a warning) when spans may
        not have been exported, else ``True``.
        """
        with self._lock:
            if self._closed:
                return True
            self._closed = True
            if not self._at_exit:
                atexit.unregister(self._close_at_exit)
            if timestamp is None:
                timestamp = datetime.now().astimezone().isoformat()
            ok = self._quietly("ending the run span", lambda: self._end_run(timestamp))
            # Unfinished workflows end as incomplete with UNSET status: no
            # failure was observed, the execution simply never ended.
            for span, _context in self._workflow_roots.values():
                ok &= self._quietly(
                    "ending an unfinished workflow span",
                    lambda span=span: span.end(end_time=_nanoseconds(timestamp)),
                )
            self._workflow_roots.clear()
            if self._provider is None:
                return ok
            # Shutdown must run even when the flush itself raises.
            flushed = self._quietly("flushing spans", self._force_flush)
            ok &= self._quietly(
                "shutting down the OTel provider",
                getattr(self._provider, "shutdown", None) or (lambda: None),
            )
            return ok and flushed

    def _force_flush(self) -> None:
        force_flush = getattr(self._provider, "force_flush", None)
        if callable(force_flush) and force_flush() is False:
            raise OTelExportError("OpenTelemetry provider did not flush all spans")

    @staticmethod
    def _quietly(action: str, call: Any) -> bool:
        try:
            call()
        except Exception:  # noqa: BLE001 - closing must never raise
            logger.warning(
                "OTel close: failed while %s; some spans may not have been exported",
                action,
                exc_info=True,
            )
            return False
        return True


def create_otel_bridge(
    endpoint: Optional[str] = None,
    *,
    project_name: Optional[str] = None,
    trace_scope: str = DEFAULT_OTEL_TRACE_SCOPE,
    workflow_name: Optional[str] = None,
    include_content: bool = True,
    content_max_bytes: int = DEFAULT_CONTENT_MAX_BYTES,
    export_graph: bool = False,
    graph_max_bytes: int = DEFAULT_GRAPH_MAX_BYTES,
    root_attributes: Optional[Mapping[str, Any]] = None,
    exporter: str = DEFAULT_OTEL_EXPORTER,
) -> OTelBridge:
    """Create a bridge using global app config or a private OTLP provider.

    ``project_name`` reaches the backend only with an ``endpoint``: a resource
    belongs to a provider, and WizardFlow never modifies the application's
    global provider.

    With an ``endpoint``, ``exporter`` picks how spans are sent: ``otel-sdk``
    (the OpenTelemetry SDK), ``builtin`` (the standard library, see
    :mod:`wizardflow.otlp_live`), or ``auto``: the SDK when it is installed,
    else built-in. Without an endpoint the spans join the app's own tracing,
    which only the OpenTelemetry API can do.
    """
    if exporter not in OTEL_EXPORTERS:
        raise OTelConfigurationError(
            f"otel_exporter must be one of {sorted(OTEL_EXPORTERS)}, not {exporter!r}"
        )
    options: Dict[str, Any] = {
        "trace_scope": trace_scope,
        "workflow_name": workflow_name,
        "include_content": include_content,
        "content_max_bytes": content_max_bytes,
        "export_graph": export_graph,
        "graph_max_bytes": graph_max_bytes,
        "root_attributes": root_attributes,
    }
    if endpoint is None and exporter == "builtin":
        raise OTelConfigurationError(
            'otel_exporter="builtin" needs an otel_endpoint: without one, spans join '
            "the app's own OpenTelemetry tracing"
        )
    if endpoint is not None and exporter == "builtin":
        return _builtin_bridge(endpoint, project_name, options)
    try:
        trace = import_module("opentelemetry.trace")
        if endpoint is None:
            return OTelBridge(trace.get_tracer("wizardflow"), trace_api=trace, **options)
        sdk_trace = import_module("opentelemetry.sdk.trace")
        sdk_resources = import_module("opentelemetry.sdk.resources")
        sdk_export = import_module("opentelemetry.sdk.trace.export")
        otlp = import_module(
            "opentelemetry.exporter.otlp.proto.http.trace_exporter"
        )
    except ImportError as exc:
        if endpoint is not None and exporter == "auto":
            logger.info(
                "OTel export: the OpenTelemetry SDK is not installed, so spans go to %s "
                "with WizardFlow's built-in sender. Install it (%s) to have them join "
                "your app's own traces.",
                endpoint,
                OTEL_INSTALL,
            )
            return _builtin_bridge(endpoint, project_name, options)
        raise OTelConfigurationError(
            "OpenTelemetry output requires optional packages. Install them with: "
            + OTEL_INSTALL
        ) from exc

    resource = (
        sdk_resources.Resource.create({PROJECT_NAME_RESOURCE: project_name})
        if project_name is not None
        else None
    )
    provider = sdk_trace.TracerProvider(resource=resource)
    exporter = otlp.OTLPSpanExporter(endpoint=endpoint)
    provider.add_span_processor(sdk_export.BatchSpanProcessor(exporter))
    return OTelBridge(
        provider.get_tracer("wizardflow"),
        trace_api=trace,
        provider=provider,
        **options,
    )


def _builtin_bridge(endpoint: str, project_name: Optional[str], options: Dict[str, Any]) -> OTelBridge:
    """A bridge whose spans go out through the standard-library sender."""
    # Imported here: the file exporter imports this module.
    from .otel_file_exporter import _endpoint_resource, _package_version
    from .otlp_live import LiveExporter, LiveSpanRecorder

    recorder = LiveSpanRecorder(
        LiveExporter(
            endpoint,
            resource_attributes=_endpoint_resource(project_name),
            scope_version=_package_version(),
        )
    )
    return OTelBridge(recorder, trace_api=recorder, provider=recorder, **options)


__all__ = [
    "DEFAULT_OTEL_EXPORTER",
    "DEFAULT_OTEL_TRACE_SCOPE",
    "OTEL_EXPORTERS",
    "OTelBridge",
    "OTelConfigurationError",
    "OTelExportError",
    "OTEL_INSTALL",
    "OTEL_TRACE_SCOPES",
    "create_otel_bridge",
]
