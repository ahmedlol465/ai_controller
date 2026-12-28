"""Central action executor: validated Action + screenshot -> Target method."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..config import Config
from ..models.action import Action, ActionName
from ..models.task import ExecutionResult, Shot
from ..vision.image_processor import scale_point
from .errors import TargetError, UnsupportedTargetAction

log = logging.getLogger(__name__)


class ActionExecutor:
    def __init__(self, target: Any, cfg: Config, *, log_: logging.Logger | None = None):
        self.target = target
        self.cfg = cfg
        self.log = log_ or log

    async def _map(self, x: float, y: float, shot: Shot) -> tuple[int, int]:
        """Screenshot coordinates -> current target viewport coordinates."""
        vw, vh = await self.target.viewport_size()
        return scale_point(x, y, shot.width, shot.height, vw, vh)

    async def probe(self, action: Action, shot: Shot) -> dict[str, Any] | None:
        """Describe the element a click/key action would affect (for the risk guard)."""
        try:
            if action.action == ActionName.CLICK and action.x is not None and action.y is not None:
                px, py = await self._map(action.x, action.y, shot)
                return await self.target.probe_point(px, py)
            if action.action == ActionName.KEY:
                return await self.target.probe_focused()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("probe failed: %s", exc)
        return None

    async def execute(self, action: Action, shot: Shot) -> ExecutionResult:
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(self._dispatch(action, shot), timeout=self.cfg.action_timeout_s)
        except UnsupportedTargetAction as exc:
            return ExecutionResult(ok=False, detail=f"Action '{action.action.value}' could not be executed", error=str(exc))
        except asyncio.TimeoutError:
            return ExecutionResult(ok=False, detail=f"Action '{action.action.value}' timed out", error=f"no completion within {self.cfg.action_timeout_s:.0f}s")
        except TargetError as exc:
            return ExecutionResult(ok=False, detail=f"Action '{action.action.value}' failed", error=str(exc))
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            return ExecutionResult(ok=False, detail=f"Action '{action.action.value}' failed", error=msg[:300])
        result.detail = f"{result.detail} ({time.monotonic() - started:.2f}s)"
        return result

    async def _dispatch(self, action: Action, shot: Shot) -> ExecutionResult:
        a = action.action
        t = self.target

        if a == ActionName.CLICK:
            px, py = await self._map(action.x, action.y, shot)  # type: ignore[arg-type]
            await t.click(px, py, button=action.button or "left", clicks=action.clicks or 1)
            verb = {1: "clicked", 2: "double-clicked", 3: "triple-clicked"}.get(action.clicks or 1, "clicked")
            return ExecutionResult(ok=True, detail=f"{verb} ({'left' if not action.button else action.button} button) at viewport ({px}, {py}) [screenshot ({action.x}, {action.y})]")

        if a == ActionName.MOVE:
            px, py = await self._map(action.x, action.y, shot)  # type: ignore[arg-type]
            await t.move(px, py)
            return ExecutionResult(ok=True, detail=f"moved pointer to viewport ({px}, {py})")

        if a == ActionName.TYPE:
            await t.type_text(action.text or "")
            n = len(action.text or "")
            return ExecutionResult(ok=True, detail=f"typed {n} characters into the focused field")

        if a == ActionName.KEY:
            await t.press_key(action.key or "")
            return ExecutionResult(ok=True, detail=f"pressed key {action.key}")

        if a == ActionName.SCROLL:
            await t.scroll(action.direction or "down", int(action.amount or 400))
            return ExecutionResult(ok=True, detail=f"scrolled {action.direction} by {action.amount or 400} pixels at the current pointer position")

        if a == ActionName.DRAG:
            fx, fy = await self._map(action.from_x, action.from_y, shot)  # type: ignore[arg-type]
            tx, ty = await self._map(action.to_x, action.to_y, shot)  # type: ignore[arg-type]
            await t.drag(fx, fy, tx, ty)
            return ExecutionResult(ok=True, detail=f"dragged from ({fx}, {fy}) to ({tx}, {ty})")

        if a == ActionName.WAIT:
            await asyncio.sleep(float(action.seconds or 0))
            return ExecutionResult(ok=True, detail=f"waited {float(action.seconds or 0):.2f}s")

        if a == ActionName.NAVIGATE:
            msg = await t.navigate(action.url or "")
            return ExecutionResult(ok=True, detail=msg)

        if a == ActionName.BACK:
            msg = await t.back()
            return ExecutionResult(ok=True, detail=msg)

        if a == ActionName.NEW_TAB:
            msg = await t.new_tab()
            return ExecutionResult(ok=True, detail=msg)

        return ExecutionResult(ok=False, detail=f"action '{a.value}' is not executable", error="unsupported action")
