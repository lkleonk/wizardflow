# WizardFlow

Replay and inspect AI agent runs as messages moving through a graph, one run
file at a time or many runs and OpenTelemetry traces in a local dashboard.

**Website: [getwizardflow.com](https://getwizardflow.com) · ▶ Live demo:
[watch an example run replay](https://getwizardflow.com/?example=degree-consultant) ·
[Get started](https://getwizardflow.com/?tutorial)**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="sdk/python/assets/replay-dark.png">
  <img alt="WizardFlow replaying an agent run on its graph" src="sdk/python/assets/replay-light.png">
</picture>

WizardFlow has two halves that share one file format (`AgentTrace` JSONL):

- **[`web/`](web/)** — a fully client-side Next.js viewer that replays a run as a
  message timeline, ordered node steps, live graph activity, and payload
  inspection. Nothing is uploaded; flows are processed in your browser. The
  same app holds the local dashboard's pages, bundled into the Python package.
- **[`sdk/python/`](sdk/python/)** — a zero-dependency Python SDK that records
  your agent runs into the JSONL trace the viewer replays, plus the
  `wizardflow` CLI: local replay, export, and the dashboard with its database
  and OTLP receiver. `pip install wizardflow`.

## Why WizardFlow?

- **The trace is a file.** Recording a run produces a `.jsonl` you can commit,
  diff, grep, or attach to a bug report. It needs no server, account, or
  infrastructure.
- **Anyone can replay it.** Drop the file into
  [getwizardflow.com](https://getwizardflow.com), without installing Python or
  anything else. The viewer runs entirely in the browser, so nothing is
  uploaded.
- **Small, zero-dependency API.** Scope a node execution, record the values you
  care about, and end the message when its run through the graph is complete.
- **Explicit by design.** You place every recording call, so a trace contains
  exactly what you chose to record and nothing more.
- **OpenTelemetry in and out.** Runs export to any OTLP backend, and the local
  dashboard takes OTLP from any app, so agent graphs and ordinary traces sit
  side by side.

## Quickstart

Record a run with the SDK, then open the trace in the viewer:

```python
import wizardflow

trace = wizardflow.init(
    file_prefix="run",
    nodes=["generator"],
)

with trace.workflow() as run:
    with run.node("generator") as node:
        node.log_input(prompt)
        node.log_output(response)

print(trace.current_path)  # run__<timestamp>.jsonl
```

Leaving the `workflow()` block appends the run to the trace, also when your code
raises.

OpenTelemetry export is optional: WizardFlow can project the same node
executions to OTLP-compatible observability platforms while retaining JSONL as
the portable source of truth. The base SDK remains dependency-free.

For generic `log()` records, lower-level lifecycle control, and detailed
OpenTelemetry configuration, see the [Python SDK guide](sdk/python/README.md).

Drop the `.jsonl` file into [getwizardflow.com](https://getwizardflow.com), or
replay it locally with `wizardflow replay run.jsonl`.

## Local dashboard

For more than one run, `wizardflow dashboard` keeps your runs and any
OpenTelemetry traces in a local SQLite database: a span waterfall with the
graph beside it, GenAI messages and token counts, and a receiver on
`localhost:4318` that apps with OpenTelemetry can send to directly.

```bash
wizardflow dashboard run.jsonl   # import a run, then open the dashboard
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="sdk/python/assets/dashboard-dark.png">
  <img alt="The WizardFlow dashboard: a span waterfall, the graph, and the span inspector" src="sdk/python/assets/dashboard-light.png">
</picture>

See the [dashboard guide](sdk/python/docs/otel-dashboard.md).

## Repo layout

| Path | What |
|------|------|
| `web/` | Next.js viewer and dashboard UI (static export) |
| [`sdk/python/`](sdk/python/) | `wizardflow` Python SDK and full usage documentation |

See the [Python SDK guide](sdk/python/README.md) for semantic logging,
OpenTelemetry configuration, privacy controls, trace rotation, and CLI usage.
