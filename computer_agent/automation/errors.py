"""Errors raised by target adapters."""

from __future__ import annotations


class TargetError(RuntimeError):
    """Generic target automation failure."""


class UnsupportedTargetAction(TargetError):
    """The current target adapter cannot perform this action."""


class TargetClosedError(TargetError):
    """The target browser / window disappeared."""
