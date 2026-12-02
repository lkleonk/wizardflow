"""JSON text for recorded values, whatever the app logged.

Recording must not break the app, so a value JSON can't hold (a LangChain
message, a ``datetime``, a ``set``) is stored as its ``str()`` instead of
raising. Values that are already JSON-compatible take the plain ``json.dumps``
path and come out unchanged.
"""

from __future__ import annotations

import json
from typing import Any, Optional, Set, Tuple

# Nesting past this is stored as text, well below Python's recursion limit.
_MAX_DEPTH = 200


def dumps_safe(
    value: Any,
    *,
    indent: Optional[int] = None,
    separators: Optional[Tuple[str, str]] = None,
    sort_keys: bool = False,
) -> Tuple[str, Set[str]]:
    """Return UTF-8-encodable JSON text and the names of what was converted."""

    def dump(item: Any) -> str:
        text = json.dumps(
            item,
            indent=indent,
            separators=separators,
            sort_keys=sort_keys,
            ensure_ascii=False,
        )
        text.encode("utf-8")  # a lone surrogate can't be written to the file
        return text

    try:
        return dump(value), set()
    except (TypeError, ValueError, RecursionError):
        converted: Set[str] = set()
        return dump(_to_safe(value, converted, set(), 0)), converted


def _to_safe(value: Any, converted: Set[str], parents: Set[int], depth: int) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _text(value, converted)
    if isinstance(value, (dict, list, tuple)):
        if id(value) in parents:
            converted.add("circular reference")
            return "<circular reference>"
        if depth >= _MAX_DEPTH:
            converted.add("deep nesting")
            return "<nested too deeply>"
        parents.add(id(value))
        try:
            if isinstance(value, dict):
                return {
                    _key(key, converted): _to_safe(item, converted, parents, depth + 1)
                    for key, item in value.items()
                }
            return [_to_safe(item, converted, parents, depth + 1) for item in value]
        finally:
            parents.discard(id(value))
    converted.add(type(value).__name__)
    return _str(value, converted)


def _key(key: Any, converted: Set[str]) -> Any:
    if key is None or isinstance(key, (bool, int, float)):
        return key  # json.dumps turns these into strings itself
    if isinstance(key, str):
        return _text(key, converted)
    converted.add(f"{type(key).__name__} key")
    return _str(key, converted)


def _str(value: Any, converted: Set[str]) -> str:
    try:
        return _text(str(value), converted)
    except Exception:  # noqa: BLE001 - app-defined __str__ may do anything
        return f"<unprintable {type(value).__name__}>"


def _text(value: str, converted: Set[str]) -> str:
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        converted.add("invalid Unicode")
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
