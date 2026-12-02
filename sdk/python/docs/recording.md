# Recording agent runs

This guide covers WizardFlow's recording model and Python API. WizardFlow writes
portable WizardFlow JSONL files; OpenTelemetry export is an optional projection
described in [opentelemetry.md](opentelemetry.md).

## Basic recording

`wizardflow.init()` returns a `Client`. Instance-style calls are the clearest
choice, especially when an application may record more than one flow:

```python
import wizardflow

trace = wizardflow.init(
    output_dir="traces",
    file_prefix="run",
    nodes=["router", "generator"],
    edges=[("router", "generator")],
)

with trace.workflow() as run:
    with run.node("generator") as node:
        node.log_input(prompt)
        node.log_output(response)

print(trace.current_path)
```

Leaving the `workflow()` block persists the completed message, also when the
body raises. There is no separate `save()` call.

`init()` also installs the returned client as the module default, so an
equivalent module-level style remains available:

```python
wizardflow.init(nodes=["generator"])

with wizardflow.workflow() as run:
    with run.node("generator") as node:
        node.log_input(prompt)
        node.log_output(response)
```

Do not mix module-level calls with several clients: module-level calls always
target the most recently initialized client.

### Error handling: `on_error`

Tracing should never break the app it traces. By default
(`on_error="warn"`), a runtime usage error (an unknown node id,
`end_message` on an unknown message, an invalid OTel attribute, a value that
isn't JSON-compatible, a trace file that can't be written) is logged once on Python's `wizardflow` logger at
warning level and the bad call is dropped. The same error repeated in a loop
is logged only the first time.

Choose `on_error="raise"` to get a `WizardFlowError` instead, which is useful
in tests and while wiring up a new graph:

```python
trace = wizardflow.init(nodes=["classifier"], on_error="raise")
```

Startup configuration errors raise regardless of `on_error`: a bad
`otel_trace_scope`, `otel_content_max_bytes` or `otel_workflow_name`, a
malformed node or edge spec, a LangGraph app whose graph can't be read, or an
unparseable `WIZARDFLOW_ENABLED`. Exceptions raised by the application itself,
including inside `with trace.node(...)`, are never swallowed.

Warnings print to stderr when your app has no logging set up. Once it has (for
example `logging.basicConfig()`), they go through its handlers instead. To hide
them, use `logging.getLogger("wizardflow").setLevel(logging.ERROR)`.

`silent=True` / `silent=False` still work as deprecated aliases for
`on_error="warn"` / `on_error="raise"`.

### Turning tracing off: `enabled`

`on_error` keeps recording but decides what a mistake does. `enabled=False`
turns recording off entirely, while the API stays usable, so app code never
has to check whether tracing is on:

```python
trace = wizardflow.init_from_langgraph(app, enabled=settings.TRACING_ENABLED)

with trace.node(message_id, "classifier") as node:   # no-op when disabled
    node.log_input(user_message)
```

When disabled, no trace file, directory or OTel exporter is created, nothing is
buffered in memory, and `init_from_langgraph` doesn't call `app.get_graph()`.
`end_message()`, `reinit()` and `current_path` return `None`, `to_dict()`
returns an empty trace, and `trace.workflow()` still hands out fresh message
ids. Startup configuration is still validated. `trace.enabled` reports the
current state.

Without an explicit `enabled=` argument, the `WIZARDFLOW_ENABLED` environment
variable decides (`false`/`0`/`no`/`off` or `true`/`1`/`yes`/`on`); unset means
on. The argument always wins over the variable.

## Messages and node executions

A message is one unit of work, usually one user turn through the graph: one
workflow execution. The simplest way to record one is the workflow context
manager, which generates the message ID and ends the message when the block
exits:

```python
with trace.workflow() as run:
    run.set_info(title="Degree consultation", meta={"language": "de"})

    with run.node("classifier") as node:
        node.log_input(question)
        node.log_output("degree_question")

    with run.node("advisor") as node:
        node.log_output(answer)
```

`run.message_id` exposes the generated ID for correlation. `set_info()` may be
called any number of times inside the block: a `title` replaces the previous
one, `meta` and `otel_attributes` merge. Leaving the block is the completion
signal, also when the body raises: the message is still written and the
exception propagates. Workflows cannot be nested in the same execution
context; separate threads and asyncio tasks each run their own.

When your integration already owns an execution ID, pass it yourself. The ID
must be unique until `end_message()` completes it. A fresh UUID is a good
default; do not use a long-lived session or user ID as the message ID. Nothing
is written until `end_message()` runs, so call it in a `finally` block:

```python
try:
    with trace.node(message_id, "generator") as node:
        node.log_input(prompt)
        node.log_output(response)
finally:
    trace.end_message(message_id)
```

The node context manager records a resolved execution interval and closes the
node even when its body raises:

```python
with trace.node(message_id, "researcher") as node:
    node.log("query_count", 3)
```

For lower-level integrations, the equivalent lifecycle is:

```python
trace.start_node(message_id, "researcher")
try:
    trace.log(message_id, "researcher", "query_count", 3)
finally:
    trace.end_node(message_id, "researcher")
```

An exception that leaves the node block marks that step as failed, and one that
leaves `workflow()` marks the whole message; the viewer shows both. The error's
type and message are stored, without the stack trace. An error message can contain
private data, so check it before sharing a trace.

WizardFlow can't see an error the node handles itself. Report it with
`log_error()`:

```python
with trace.node(message_id, "lookup") as node:
    try:
        result = search_orders(query)
    except ToolError as exc:
        node.log_error(exc)
        result = None
```

Without `workflow()`, mark the message with `trace.end_message(message_id,
error=exc)`. LangGraph's `interrupt()` and parent commands also travel as
exceptions, but they are not failures and are not recorded as errors.

The step's `timestamp` is its start and `endTimestamp` is its resolved end.
`timingMode` records whether both boundaries were explicit, inferred from log
activity, or automatically closed by `end_message()`; older traces omit it.
Calling `end_message()` automatically closes any node executions still open for
that message.

## Semantic records

The scoped methods record stable WizardFlow meanings without embedding OTel
attribute names in the file:

```python
with trace.node(message_id, "generator") as node:
    node.log_input(messages)
    node.log_model_parameters(
        model="gpt-5",
        temperature=0.7,
        max_tokens=500,
        reasoning_effort="high",
    )
    node.log_output(response)
    node.log_usage(input_tokens=120, output_tokens=30)
```

- `log_input(value)` and `log_output(value)` preserve any JSON-compatible value.
  Anything else (a LangChain message, a `datetime`, a `set`) is stored as its
  `str()` and reported through `on_error` after the message is written. Convert
  such values yourself to keep their structure, e.g. `message.model_dump()`.
  On an `llm` or `agent` node, a chat message list
  (`[{"role": "system", "content": ...}, ...]`) exports as one GenAI message
  per entry; see [OpenTelemetry](opentelemetry.md#content-privacy-and-size-bounds).
- `log_usage()` accepts non-negative integer token counts.
- `log_model_parameters()` preserves both recognized and provider-specific
  parameters. Known snake-case names such as `max_tokens` receive stable
  camel-case JSONL names such as `maxTokens`.

These meanings are generic. `log_input()` does not by itself declare an LLM
operation; the node kind controls whether an OTel projection may use GenAI
semantic conventions.

## Node kinds

An optional kind describes what the execution represents:

```python
with trace.node(message_id, "model", kind="llm") as node:
    ...
```

Accepted kinds are:

- `agent`
- `llm`
- `tool`
- `retriever`
- `embedding`
- `reranker`

Omitting the kind means a generic node and omits `kind` from JSONL. Kind belongs
to the execution step rather than the declared graph node, so the same node ID
can be used differently across executions.

## Generic logs

Use `log()` for developer-defined data that has no first-class WizardFlow
meaning:

```python
with trace.node(message_id, "retriever") as node:
    node.log("confidence", 0.91)
    node.log("retrieval", documents)
```

WizardFlow never infers semantics from labels such as `temperature`,
`llm_input`, or `output`. Generic values remain complete in JSONL.

The unscoped form remains useful in callback-style integrations:

```python
trace.log(message_id, "router", "decision", "research")
```

Consecutive labeled logs to the same node fold into one inferred step. Use the
context manager when exact execution boundaries matter.

### Custom OpenTelemetry attribute key

Generic payloads normally export as `wizardflow.payload.<normalized_label>`. When an
application needs an exact, application-owned OTel key, keep the readable trace
label and set the export key separately:

```python
node.log(
    "retrieval_results",
    documents,
    otel_attribute="app.main.retrieval",
)
```

The JSONL/UI label remains `retrieval_results`; live and later offline OTel
export use `app.main.retrieval` exactly. The optional key is persisted in JSONL
so both export paths agree. Explicit keys may extend or override `gen_ai.*` and
WizardFlow mappings. Only the structural identity keys `wizardflow.node.id`,
`wizardflow.node.kind`, `wizardflow.message.id`, and `wizardflow.trace.name` are
protected. Prefer `log_input()`, `log_output()`, `log_usage()`, and
`log_model_parameters()` whenever the data has one of those known meanings.

`log_input()` and `log_output()` also accept `otel_attribute`. For them it is
additive: the value keeps its automatic `gen_ai.*` mapping and is also
exported under your key, without a second JSONL payload:

```python
node.log_output(answer, otel_attribute="output.value")
```

## Selecting outputs per record

Every logging method supports explicit output selection:

```python
node.log(
    "debug",
    value,
    export_to_jsonl=True,
    export_to_otel=False,
)
```

- `export_to_jsonl=False` omits the record from the artifact.
- `export_to_otel=False` prevents live export and is persisted as
  `exportToOtel: false` when the record remains in JSONL.
- Client-level `jsonl=False` or `otel=False` overrides per-record enablement.

No label is inspected to decide where a value goes.

## Message metadata and titles

```python
trace.end_message(
    message_id,
    title="First question",
    meta={"outcome": "ok", "latency_ms": 320},
)
```

Keep message metadata flat and scalar. Large or structured values belong in
node payloads. Inside `trace.workflow()`, supply the same values with
`run.set_info(title=..., meta=...)`.

Both forms also accept `otel_attributes`: exact OTel keys for the workflow's
root span, such as `session.id` or `user.id`. They are OTel-only and never
written to JSONL; see [opentelemetry.md](opentelemetry.md#application-attributes-on-the-workflow-root).

## LangGraph topology

Topology extraction is duck-typed and does not import LangGraph:

```python
trace = wizardflow.init_from_langgraph(
    compiled_app,
    output_dir="traces",
    node_labels={"generate": "Generate answer"},
    node_descriptions={"generate": "Calls the response model."},
)
```

Call it after `compile()`. WizardFlow reads `app.get_graph()`, retains
conditional edges where available, and keeps `__start__` and `__end__` nodes.

This reads the graph only; recording the nodes is up to you. Wrap each node
function once when adding it, and run the app inside `workflow()`. Passing the
message ID through LangGraph's `config` keeps it out of your state:

```python
from typing import TypedDict

import wizardflow
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph


class State(TypedDict, total=False):
    question: str
    answer: str


def generate(state: State) -> State:
    return {"answer": f"You asked: {state['question']}"}


def recorded(name, fn):
    def wrapper(state: State, config: RunnableConfig):
        message_id = config["configurable"]["message_id"]
        with trace.node(message_id, name) as node:
            node.log_input(state)
            update = fn(state)
            node.log_output(update)
        return update

    return wrapper


graph = StateGraph(State)
graph.add_node("generate", recorded("generate", generate))
graph.add_edge(START, "generate")
graph.add_edge("generate", END)
app = graph.compile()

trace = wizardflow.init_from_langgraph(app, output_dir="traces", file_prefix="run")

with trace.workflow() as run:
    result = app.invoke(
        {"question": "What is a trace?"},
        config={"configurable": {"message_id": run.message_id}},
    )

print(trace.current_path)
```

Keep the `RunnableConfig` annotation on the wrapper: LangGraph uses it to decide
whether to pass `config`. For async nodes, make the wrapper `async def`, use
`await fn(state)`, and call `app.ainvoke()`.

## Long-lived processes

JSONL and OTel run boundaries can be reinitialized independently:

```python
trace.reinit(jsonl=True, otel=False)   # new JSONL run only
trace.reinit(jsonl=False, otel=True)   # new OTel trace only
trace.reinit()                         # both
```

Open messages survive reinitialization and are persisted to whichever JSONL run
is active when they end. See [opentelemetry.md](opentelemetry.md) for the OTel
ownership rules.

## Next guides

- [OpenTelemetry export](opentelemetry.md)
- [WizardFlow JSONL format](jsonl-file-format.md)
- [CLI and local viewer](cli.md)
