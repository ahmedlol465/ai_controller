"""Extract and validate a structured action from a DeepSeek chat response.

The model is instructed to return exactly one JSON object, but real chat models
sometimes wrap it in a Markdown fence or add a sentence before/after it. This
module extracts the JSON strictly (no ``eval``, no regex-based "repair" of
broken JSON) and then validates it against the Pydantic schema.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..models.action import Action, ActionValidationError, MAX_TEXT_LEN, parse_action


@dataclass
class ParsedResponse:
    action: Action | None
    raw_text: str
    json_text: str | None = None
    error: str | None = None
    candidates: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.action is not None


def _iter_json_objects(text: str) -> list[str]:
    """Return every top-level balanced ``{...}`` substring that parses as JSON.

    String literals and escapes are respected so braces inside strings do not
    confuse the scanner. Nested objects are returned only as part of their
    outermost enclosing object.
    """
    found: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth = 0
        in_str = False
        escaped = False
        end = -1
        for j in range(i, n):
            ch = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
        if end == -1:
            break
        chunk = text[i : end + 1]
        try:
            obj = json.loads(chunk)
        except json.JSONDecodeError:
            i += 1  # could be prose containing '{' - keep scanning from next char
            continue
        if isinstance(obj, dict):
            found.append(chunk)
            i = end + 1
        else:
            i += 1
    return found


def parse_response(
    text: str,
    *,
    width: int | None = None,
    height: int | None = None,
    max_text_len: int = MAX_TEXT_LEN,
) -> ParsedResponse:
    """Parse raw model text into a validated :class:`Action`."""
    raw = text or ""
    if not raw.strip():
        return ParsedResponse(action=None, raw_text=raw, error="response was empty")

    candidates = _iter_json_objects(raw)
    if not candidates:
        return ParsedResponse(
            action=None,
            raw_text=raw,
            error="no valid JSON object found in the response",
        )

    # Prefer the last object that looks like an action (models sometimes restate
    # an example earlier in the message).
    chosen: str | None = None
    for chunk in reversed(candidates):
        try:
            obj: Any = json.loads(chunk)
        except json.JSONDecodeError:  # pragma: no cover - scanner already checked
            continue
        if isinstance(obj, dict) and "action" in obj:
            chosen = chunk
            break
    if chosen is None:
        chosen = candidates[-1]

    try:
        data = json.loads(chosen)
    except json.JSONDecodeError as exc:
        return ParsedResponse(action=None, raw_text=raw, candidates=candidates, error=f"invalid JSON: {exc}")

    try:
        action = parse_action(data, max_text_len=max_text_len)
        if width is not None and height is not None:
            action.check_bounds(width, height)
    except ActionValidationError as exc:
        return ParsedResponse(
            action=None,
            raw_text=raw,
            json_text=chosen,
            error="; ".join(exc.errors),
            candidates=candidates,
        )
    return ParsedResponse(action=action, raw_text=raw, json_text=chosen, candidates=candidates)
