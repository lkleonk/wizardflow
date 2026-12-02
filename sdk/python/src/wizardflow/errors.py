"""How a failure is written into a trace: ``{"type": ..., "message": ...}``.

No stack trace on purpose: traces are made to be shared, and a traceback is long
and exposes file paths.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Union

MESSAGE_MAX_CHARS = 2_000
_GENERIC_TYPE = "error"


def error_type(error: BaseException) -> str:
    """Fully qualified exception class name, as ``error.type`` recommends."""
    cls = type(error)
    module = cls.__module__
    if module in ("builtins", "__main__"):
        return cls.__qualname__
    return f"{module}.{cls.__qualname__}"


def is_control_flow(error: Optional[BaseException]) -> bool:
    """Whether ``error`` is LangGraph steering the graph, not a failure.

    ``interrupt()`` and parent commands travel as ``GraphBubbleUp`` exceptions.
    Matched by name, so langgraph is never imported.
    """
    return error is not None and any(
        cls.__name__ == "GraphBubbleUp"
        and cls.__module__.partition(".")[0] == "langgraph"
        for cls in type(error).__mro__
    )


def error_record(
    error: Union[BaseException, str], type_name: Optional[str] = None
) -> Dict[str, str]:
    """The JSON shape of one error, its message bounded in length."""
    if isinstance(error, BaseException):
        type_name = type_name or error_type(error)
    try:
        message = str(error)
    except Exception:  # noqa: BLE001 - app-defined __str__ may do anything
        message = ""
    if len(message) > MESSAGE_MAX_CHARS:
        message = message[: MESSAGE_MAX_CHARS - 1] + "…"
    return {"type": type_name or _GENERIC_TYPE, "message": message}


def error_text(error: Any) -> Optional[str]:
    """One-line-ish text for an ``error`` field read from a file, if it is one."""
    if not isinstance(error, dict):
        return None
    type_name, message = error.get("type"), error.get("message")
    parts = [str(part) for part in (type_name, message) if part]
    return ": ".join(parts) or _GENERIC_TYPE
