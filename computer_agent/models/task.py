"""Task state dataclasses shared across the agent."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .action import Action


@dataclass
class Shot:
    """A screenshot of the TARGET environment that the AI analysed."""

    path: Path
    width: int
    height: int
    ts: float = field(default_factory=time.time)
    source: str = "browser"  # "browser" | "desktop"


@dataclass
class ExecutionResult:
    ok: bool
    detail: str
    changed: bool | None = None      # True/False if a follow-up screenshot was compared
    changed_ratio: float | None = None
    url: str | None = None
    title: str | None = None
    error: str | None = None

    def describe(self) -> str:
        parts = [f"{'OK' if self.ok else 'FAILED'}: {self.detail}"]
        if self.error:
            parts.append(f"error: {self.error}")
        if self.changed is not None:
            parts.append(
                f"screen_changed={'yes' if self.changed else 'no'}"
                + (f" ({self.changed_ratio:.1%} of pixels)" if self.changed_ratio is not None else "")
            )
        if self.url:
            parts.append(f"url={self.url}")
        if self.title:
            parts.append(f"title={self.title!r}")
        return "; ".join(parts)


@dataclass
class StepRecord:
    step: int
    action: Action | None
    raw_response: str | None
    result: str
    ts: float = field(default_factory=time.time)
    approval: str | None = None       # "granted" | "rejected" | "not_required"
    validation_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "ts": self.ts,
            "action": self.action.model_dump(mode="json", exclude_none=True) if self.action else None,
            "raw_response": self.raw_response,
            "result": self.result,
            "approval": self.approval,
            "validation_error": self.validation_error,
        }


@dataclass
class TaskState:
    task: str
    started_at: float = field(default_factory=time.time)
    step: int = 0
    status: str = "Task received."
    history: list[StepRecord] = field(default_factory=list)
    last_action: Action | None = None
    last_result: str | None = None
    last_shot: Shot | None = None
    consecutive_errors: int = 0
    # signature -> how many times this exact action was executed
    repeat_counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    rejected: bool = False
    outcome: str | None = None          # "completed" | "error" | "cancelled" | "rejected" | "limit"

    def elapsed(self) -> float:
        return time.time() - self.started_at

    def recent_history_text(self, n: int = 5) -> str:
        if not self.history:
            return "(none yet)"
        lines = []
        for rec in self.history[-n:]:
            act = rec.action.action.value if rec.action else "invalid"
            summary = rec.action.summary if rec.action else (rec.validation_error or "unparseable response")
            lines.append(f"step {rec.step}: {act} - {summary} -> {rec.result}")
        return "\n".join(lines)
