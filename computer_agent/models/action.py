"""Strict, validated action schema for everything the AI is allowed to ask for.

Every AI response is parsed into an :class:`Action` before anything is executed.
Nothing from the model is ever evaluated as code or passed to a shell.

Supported actions
-----------------
Core (from the project protocol):
    click, type, key, scroll, drag, move, wait, done, error, approval_required

Browser-native extensions (needed because Playwright page screenshots do not
include browser chrome, so the agent cannot click an address bar or a tab strip):
    navigate, back, new_tab
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, ValidationError, model_validator

MAX_TEXT_LEN = 4000
MAX_URL_LEN = 2048


class ActionName(str, Enum):
    CLICK = "click"
    TYPE = "type"
    KEY = "key"
    SCROLL = "scroll"
    DRAG = "drag"
    MOVE = "move"
    WAIT = "wait"
    DONE = "done"
    ERROR = "error"
    APPROVAL_REQUIRED = "approval_required"
    # browser-native extensions
    NAVIGATE = "navigate"
    BACK = "back"
    NEW_TAB = "new_tab"


class ActionValidationError(ValueError):
    """Raised when an AI response does not satisfy the action schema/bounds."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


# ---------------------------------------------------------------------------
# Keyboard allowlist
# ---------------------------------------------------------------------------

NAMED_KEYS = {
    "Enter", "Escape", "Tab", "Backspace", "Delete", "Space", "Home", "End",
    "PageUp", "PageDown", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
    "Insert", "CapsLock", "PrintScreen",
    *{f"F{i}" for i in range(1, 13)},
}
MODIFIER_KEYS = {"Control", "Alt", "Shift", "Meta"}
MODIFIER_ALIASES = {
    "ctrl": "Control", "control": "Control",
    "alt": "Alt", "option": "Alt", "opt": "Alt",
    "shift": "Shift",
    "meta": "Meta", "cmd": "Meta", "command": "Meta", "super": "Meta", "win": "Meta", "windows": "Meta",
}
KEY_ALIASES = {
    "esc": "Escape", "escape": "Escape",
    "return": "Enter", "enter": "Enter",
    "del": "Delete", "delete": "Delete",
    "backspace": "Backspace", "back": "Backspace",
    "tab": "Tab", "space": "Space", "spacebar": "Space",
    "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
    "arrowup": "ArrowUp", "arrowdown": "ArrowDown", "arrowleft": "ArrowLeft", "arrowright": "ArrowRight",
    "pageup": "PageUp", "pagedown": "PageDown", "pgup": "PageUp", "pgdn": "PageDown",
    "home": "Home", "end": "End", "insert": "Insert", "ins": "Insert",
    "capslock": "CapsLock", "printscreen": "PrintScreen",
}
# Convenience alias exported for docs/tests.
KEY_ALLOWLIST = sorted(NAMED_KEYS | MODIFIER_KEYS)

_SINGLE_CHAR_RE = re.compile(r"^[A-Za-z0-9]$")


def normalize_key(raw: str) -> str:
    """Normalise a key or shortcut string into Playwright syntax.

    Examples: ``"ctrl+a"`` -> ``"Control+a"``, ``"esc"`` -> ``"Escape"``,
    ``"CTRL+SHIFT+T"`` -> ``"Control+Shift+T"``.
    """
    if not isinstance(raw, str):
        raise ValueError("key must be a string")
    if raw == " ":
        return "Space"
    s = raw.strip()
    if not s:
        raise ValueError("key must not be empty")
    if "+" not in s:
        low = s.lower()
        if low in KEY_ALIASES:
            return KEY_ALIASES[low]
        if low in MODIFIER_ALIASES:
            return MODIFIER_ALIASES[low]
        if len(s) == 1 and s.isprintable():
            return low if s.isalpha() else s
        ci = {k.lower(): k for k in (NAMED_KEYS | MODIFIER_KEYS)}
        if low in ci:
            return ci[low]
        raise ValueError(f"unsupported key {raw!r}")
    parts = [p.strip() for p in s.split("+")]
    if any(not p for p in parts):
        raise ValueError(f"malformed key shortcut: {raw!r}")
    *mods, last = parts
    norm_mods: list[str] = []
    for m in mods:
        ml = m.lower()
        if ml in MODIFIER_ALIASES:
            norm_mods.append(MODIFIER_ALIASES[ml])
        elif m in MODIFIER_KEYS:
            norm_mods.append(m)
        else:
            raise ValueError(f"{m!r} is not a valid modifier in {raw!r}")
    return "+".join([*norm_mods, _normalize_last_key(last, raw)])


def _normalize_last_key(last: str, raw: str) -> str:
    low = last.lower()
    if low in KEY_ALIASES:
        return KEY_ALIASES[low]
    if low in MODIFIER_ALIASES:
        return MODIFIER_ALIASES[low]
    # Single letters stay lowercase: in Playwright "A" means Shift+a, while "a" is
    # the plain key. Digits and symbols pass through unchanged.
    cand = low if len(last) == 1 and last.isalpha() else last
    if _SINGLE_CHAR_RE.match(cand) or cand in NAMED_KEYS or cand in MODIFIER_KEYS:
        return cand
    if len(cand) == 1 and cand.isprintable():
        return cand
    raise ValueError(f"unsupported key {last!r} in {raw!r}")


def is_valid_key(raw: str) -> bool:
    try:
        normalize_key(raw)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


class Action(BaseModel):
    """One logical action returned by the AI.

    The field set follows the protocol in the project brief. ``url`` is the only
    added field and is used exclusively by the ``navigate`` extension.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: ActionName

    # pointer
    x: StrictInt | None = None
    y: StrictInt | None = None
    button: str | None = None
    clicks: StrictInt | None = None

    # text entry / keyboard
    text: str | None = None
    key: str | None = None

    # scroll
    direction: str | None = None
    amount: StrictInt | None = None

    # drag / move
    from_x: StrictInt | None = None
    from_y: StrictInt | None = None
    to_x: StrictInt | None = None
    to_y: StrictInt | None = None

    # wait
    seconds: StrictFloat | StrictInt | None = None

    # narrative
    summary: str = Field(min_length=1, max_length=500)
    reason: str | None = Field(default=None, max_length=500)

    # approval_required
    approval_reason: str | None = Field(default=None, max_length=500)

    # navigate (extension)
    url: str | None = Field(default=None, max_length=MAX_URL_LEN)

    # ------------------------------------------------------------------ checks
    @model_validator(mode="after")
    def _validate_by_action(self) -> "Action":
        a = self.action
        if a in (ActionName.CLICK, ActionName.MOVE):
            self._require_coords("x", "y")
        if a == ActionName.CLICK:
            if self.button is None:
                self.button = "left"
            if self.clicks is None:
                self.clicks = 1
            if self.button not in ("left", "right", "middle"):
                raise ValueError("button must be one of: left, right, middle")
            if not (1 <= self.clicks <= 3):
                raise ValueError("clicks must be between 1 and 3")
        elif a == ActionName.TYPE:
            if not self.text:
                raise ValueError("type requires non-empty 'text'")
            if len(self.text) > MAX_TEXT_LEN:
                raise ValueError(f"text exceeds {MAX_TEXT_LEN} characters")
        elif a == ActionName.KEY:
            if not self.key:
                raise ValueError("key requires 'key' (e.g. 'Enter' or 'Control+a')")
            try:
                self.key = normalize_key(self.key)
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
        elif a == ActionName.SCROLL:
            if self.direction is None:
                raise ValueError("scroll requires 'direction' (up/down/left/right)")
            self.direction = self.direction.lower()
            if self.direction not in ("up", "down", "left", "right"):
                raise ValueError("direction must be one of: up, down, left, right")
            if self.amount is None:
                self.amount = 400
            if not (1 <= self.amount <= 5000):
                raise ValueError("amount must be between 1 and 5000 pixels")
        elif a == ActionName.DRAG:
            for f in ("from_x", "from_y", "to_x", "to_y"):
                if getattr(self, f) is None:
                    raise ValueError(f"drag requires 'from_x', 'from_y', 'to_x', 'to_y' (missing {f})")
        elif a == ActionName.WAIT:
            if self.seconds is None:
                raise ValueError("wait requires 'seconds'")
            if not (0.05 <= float(self.seconds) <= 30.0):
                raise ValueError("seconds must be between 0.05 and 30")
            self.seconds = float(self.seconds)
        elif a == ActionName.ERROR:
            if not self.reason:
                raise ValueError("error requires 'reason'")
        elif a == ActionName.APPROVAL_REQUIRED:
            if not self.approval_reason:
                raise ValueError("approval_required requires 'approval_reason'")
        elif a == ActionName.NAVIGATE:
            if not self.url:
                raise ValueError("navigate requires 'url'")
            parsed = urlparse(self.url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("url must be an absolute http:// or https:// URL")
        return self

    def _require_coords(self, *fields: str) -> None:
        missing = [f for f in fields if getattr(self, f) is None]
        if missing:
            raise ValueError(f"{self.action.value} requires coordinates: missing {', '.join(missing)}")

    # ------------------------------------------------------------------ bounds
    def coordinate_points(self) -> list[tuple[str, int, int]]:
        """Return all (x, y) points used by this action with their labels."""
        pts: list[tuple[str, int, int]] = []
        if self.action in (ActionName.CLICK, ActionName.MOVE):
            pts.append(("x,y", self.x, self.y))  # type: ignore[arg-type]
        if self.action == ActionName.DRAG:
            pts.append(("from_x,from_y", self.from_x, self.from_y))  # type: ignore[arg-type]
            pts.append(("to_x,to_y", self.to_x, self.to_y))  # type: ignore[arg-type]
        return pts

    def check_bounds(self, width: int, height: int) -> None:
        """Coordinates must refer to a pixel inside the analysed screenshot."""
        errors: list[str] = []
        for label, x, y in self.coordinate_points():
            if not (0 <= x < width and 0 <= y < height):
                errors.append(
                    f"{label}=({x},{y}) is outside the screenshot bounds {width}x{height} (valid: 0..{width - 1}, 0..{height - 1})"
                )
        if errors:
            raise ActionValidationError(errors)

    # ------------------------------------------------------------- helpers
    def signature(self) -> str:
        """Stable string identifying the action (used for duplicate/approval tracking)."""
        d = self.model_dump(exclude={"summary", "reason", "approval_reason"}, exclude_none=True)
        return repr(sorted(d.items()))

    def is_terminal(self) -> bool:
        return self.action in (ActionName.DONE, ActionName.ERROR, ActionName.APPROVAL_REQUIRED)

    def needs_browser(self) -> bool:
        return self.action in (
            ActionName.CLICK, ActionName.TYPE, ActionName.KEY, ActionName.SCROLL,
            ActionName.DRAG, ActionName.MOVE, ActionName.NAVIGATE, ActionName.BACK,
            ActionName.NEW_TAB,
        )


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def _format_pydantic_errors(exc: ValidationError) -> list[str]:
    out: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "response"
        msg = err.get("msg", "invalid value")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        out.append(f"{loc}: {msg}")
    return out


def parse_action(data: Any, *, max_text_len: int = MAX_TEXT_LEN) -> Action:
    """Validate a decoded JSON object into an :class:`Action`.

    Raises :class:`ActionValidationError` with human-readable messages suitable
    for a repair prompt back to the model.
    """
    if not isinstance(data, dict):
        raise ActionValidationError(["response must be a JSON object"])
    try:
        action = Action.model_validate(data)
    except ValidationError as exc:
        raise ActionValidationError(_format_pydantic_errors(exc)) from exc
    if action.text is not None and len(action.text) > max_text_len:
        raise ActionValidationError([f"text: exceeds configured limit of {max_text_len} characters"])
    return action
