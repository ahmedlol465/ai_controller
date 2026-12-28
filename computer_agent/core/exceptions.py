"""Control-flow exceptions for the orchestrator."""

from __future__ import annotations


class BrainUnavailable(RuntimeError):
    """The DeepSeek web chat could not produce a response after safe recovery attempts."""


class TaskCancelled(RuntimeError):
    """The user cancelled the task."""


class TaskStopped(RuntimeError):
    """A non-recoverable condition requires stopping the task (e.g. CAPTCHA waiting for human)."""
