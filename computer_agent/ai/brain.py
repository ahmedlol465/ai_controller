"""Brain interface: anything that can turn (prompt, screenshot) into model text.

The production implementation is :class:`~computer_agent.ai.deepseek_browser.DeepSeekBrowser`,
which drives the normal DeepSeek web chat UI in a real browser. Test doubles
implement the same protocol.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Protocol, runtime_checkable


@runtime_checkable
class Brain(Protocol):
    async def start(self, playwright: Any = None) -> None: ...

    async def send(self, prompt: str, screenshot_path: str | None, *, timeout: float | None = None) -> str: ...

    async def recover(self) -> None: ...

    async def close(self) -> None: ...


class ScriptedBrain:
    """Deterministic brain for tests: returns pre-scripted responses in order."""

    def __init__(self, responses: list[str] | Callable[[str, str | None], str], *, fail_times: int = 0):
        self._script = responses
        self._index = 0
        self._fn: Callable[[str, str | None], str] | None = responses if callable(responses) else None
        self.fail_times = fail_times
        self.prompts: list[str] = []
        self.screenshots: list[str | None] = []
        self.recoveries = 0
        self.started = 0
        self.closed = 0

    async def start(self, playwright: Any = None) -> None:
        self.started += 1

    async def send(self, prompt: str, screenshot_path: str | None, *, timeout: float | None = None) -> str:
        self.prompts.append(prompt)
        self.screenshots.append(screenshot_path)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("scripted brain failure")
        if self._fn is not None:
            res = self._fn(prompt, screenshot_path)
            if asyncio.iscoroutine(res):
                res = await res
            return str(res)
        if self._index >= len(self._script):  # type: ignore[arg-type]
            raise AssertionError("ScriptedBrain ran out of responses")
        resp = self._script[self._index]  # type: ignore[index]
        self._index += 1
        return resp

    async def recover(self) -> None:
        self.recoveries += 1

    async def close(self) -> None:
        self.closed += 1


class CallableBrain(ScriptedBrain):
    """Brain backed by a plain function ``fn(prompt, screenshot_path) -> response``."""

    def __init__(self, fn: Callable[[str, str | None], str]):
        super().__init__(fn)
