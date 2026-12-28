"""User approval gate for sensitive / irreversible actions."""

from __future__ import annotations

import asyncio
import inspect
from enum import Enum
from typing import Any, Callable


class ApprovalDecision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalManager:
    """Ask the user to approve or reject one concrete pending action.

    ``ask`` is injectable for tests; by default it reads a line from stdin in a
    worker thread. ``auto`` is only meant for automated tests (None = ask).
    """

    def __init__(
        self,
        *,
        ask: Callable[[str], Any] | None = None,
        print_fn: Callable[[str], None] = print,
        auto: bool | None = None,
    ):
        self._ask = ask or self._default_ask
        self._print = print_fn
        self._auto = auto

    @staticmethod
    async def _default_ask(prompt: str) -> str:
        return await asyncio.to_thread(input, prompt)

    async def request(self, *, reason: str, summary: str | None = None) -> ApprovalDecision:
        self._print("")
        self._print("[APPROVAL REQUIRED]")
        self._print(reason.strip() if reason else "The next action is sensitive.")
        if summary:
            self._print(f"Pending action: {summary}")
        self._print("")
        self._print("1. Approve")
        self._print("2. Reject")

        if self._auto is True:
            return ApprovalDecision.APPROVED
        if self._auto is False:
            return ApprovalDecision.REJECTED

        for _ in range(3):
            try:
                answer = self._ask("> ")
                if inspect.isawaitable(answer):
                    answer = await answer
            except (EOFError, KeyboardInterrupt):
                return ApprovalDecision.REJECTED
            ans = str(answer).strip().lower()
            if ans in ("1", "approve", "approved", "yes", "y"):
                return ApprovalDecision.APPROVED
            if ans in ("2", "reject", "rejected", "no", "n") or ans == "":
                return ApprovalDecision.REJECTED
            self._print("Please enter 1 (Approve) or 2 (Reject).")
        return ApprovalDecision.REJECTED
