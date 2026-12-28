"""Sway/Wayland desktop target (secondary mode).

What works on this machine without root:
  * screenshots of a chosen target window via ``grim -g ... -`` (pure Wayland),
  * focusing the target window and moving the pointer via ``swaymsg``,
  * window geometry tracking so screenshot coordinates map back to the desktop.

What does NOT work: synthetic clicks / key presses / scrolling. Sway has no IPC
command for pointer buttons or keyboard events, ``/dev/uinput`` is root-only and
neither ``ydotool`` nor ``wtype`` is installed. Those actions raise a clear
``UnsupportedTargetAction`` instead of failing silently. The default and fully
supported target is the Playwright-controlled browser (``target_mode="browser"``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from typing import Any

from ..config import Config
from ..models.action import Action, ActionName
from ..models.task import ExecutionResult
from .errors import TargetError, UnsupportedTargetAction

log = logging.getLogger(__name__)

_TERMINAL_APP_IDS = {"foot", "alacritty", "kitty", "org.wezfurlong.wezterm", "kgx", "gnome-terminal-server", "xterm"}
_AGENT_WINDOW_HINTS = ("deepseek",)
_DESKTOP_UNSUPPORTED = (
    "Desktop input injection is unavailable in this environment: Sway has no pointer/keyboard IPC, "
    "/dev/uinput is root-only and ydotool/wtype are not installed. Use the browser target mode "
    "(CUA_TARGET_MODE=browser, the default) which supports clicks, typing, scrolling and dragging."
)


class DesktopTarget:
    kind = "desktop"

    def __init__(self, cfg: Config, *, window_id: int | None = None, log_: logging.Logger | None = None):
        self.cfg = cfg
        self.log = log_ or log
        self.window_id = window_id
        self.window_name: str = ""
        self.origin: tuple[int, int] = (0, 0)
        self.size: tuple[int, int] = tuple(cfg.target_viewport)  # type: ignore[assignment]

    # ------------------------------------------------------------------ helpers
    async def _run(self, *cmd: str, timeout: float = 15.0) -> tuple[int, bytes, bytes]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
        except FileNotFoundError as exc:
            raise TargetError(f"required tool not found: {cmd[0]}") from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise TargetError(f"command timed out: {' '.join(cmd)}") from exc
        return proc.returncode or 0, out, err

    async def _tree(self) -> dict[str, Any]:
        rc, out, err = await self._run("swaymsg", "-t", "get_tree")
        if rc != 0:
            raise TargetError(f"swaymsg get_tree failed: {err.decode(errors='replace')[:200]}")
        try:
            return json.loads(out.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise TargetError(f"cannot parse sway tree: {exc}") from exc

    @staticmethod
    def _windows(node: dict[str, Any], out: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if node.get("type") == "con" and node.get("pid") and node.get("rect", {}).get("width", 0) > 0:
            if node.get("app_id") or node.get("window") is not None:
                out.append(node)
        for child in list(node.get("nodes", [])) + list(node.get("floating_nodes", [])):
            DesktopTarget._windows(child, out)
        return out

    async def _find_window(self) -> dict[str, Any] | None:
        tree = await self._tree()
        wins = self._windows(tree, [])
        if self.window_id is not None:
            for w in wins:
                if int(w.get("id", -1)) == int(self.window_id):
                    return w
        return None

    def _auto_candidates(self, wins: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cands = []
        for w in wins:
            app_id = (w.get("app_id") or "").lower()
            name = (w.get("name") or "").lower()
            if app_id in _TERMINAL_APP_IDS:
                continue
            if any(h in name for h in _AGENT_WINDOW_HINTS) or "deepseek" in app_id:
                continue  # never treat the AI chat window as the target
            if not w.get("visible", True):
                continue
            cands.append(w)
        return cands

    # ------------------------------------------------------------------ lifecycle
    async def start(self, playwright: Any = None) -> None:  # noqa: ARG002
        for tool in ("swaymsg", "grim"):
            if shutil.which(tool) is None:
                raise TargetError(f"desktop target requires '{tool}' on PATH")
        wins = self._windows(await self._tree(), [])
        win = await self._find_window()
        if win is None:
            cands = self._auto_candidates(wins)
            if len(cands) == 1:
                win = cands[0]
                self.window_id = int(win["id"])
            else:
                listing = "; ".join(
                    f"con_id={w.get('id')} app_id={w.get('app_id')} title={(w.get('name') or '')[:50]!r}" for w in wins
                )
                raise TargetError(
                    "Cannot determine the target desktop window automatically. "
                    "Set CUA_DESKTOP_WINDOW_ID to the Sway con_id of the window to control "
                    f"(excluding terminals and the DeepSeek window). Windows: {listing}"
                )
        self.window_name = win.get("name") or ""
        self.log.info("Desktop target window: con_id=%s title=%r", self.window_id, self.window_name[:60])

    async def close(self) -> None:
        return None

    async def ensure_started(self, playwright: Any = None) -> None:
        if self.window_id is None:
            await self.start(playwright)
        elif await self._find_window() is None:
            raise TargetError(f"target window con_id={self.window_id} no longer exists")

    # ------------------------------------------------------------------ capture / state
    async def screenshot_png(self) -> bytes:
        if self.window_id is None:
            raise TargetError("desktop target window not selected")
        await self._run("swaymsg", f"[con_id={self.window_id}]", "focus")
        await asyncio.sleep(0.2)
        win = await self._find_window()
        if win is None:
            raise TargetError("target window disappeared")
        rect = win["rect"]
        self.origin = (int(rect["x"]), int(rect["y"]))
        self.size = (int(rect["width"]), int(rect["height"]))
        geometry = f"{self.origin[0]},{self.origin[1]} {self.size[0]}x{self.size[1]}"
        rc, out, err = await self._run("grim", "-g", geometry, "-", timeout=20.0)
        if rc != 0 or not out:
            raise TargetError(f"grim capture failed: {err.decode(errors='replace')[:200]}")
        return out

    async def viewport_size(self) -> tuple[int, int]:
        win = await self._find_window()
        if win is not None:
            rect = win["rect"]
            self.origin = (int(rect["x"]), int(rect["y"]))
            self.size = (int(rect["width"]), int(rect["height"]))
        return self.size

    async def state(self) -> dict[str, Any]:
        win = await self._find_window()
        return {"url": None, "title": (win or {}).get("name"), "tabs": 1, "dialog": None, "popup": None}

    async def probe_point(self, x: int, y: int) -> dict[str, Any] | None:
        return None

    async def probe_focused(self) -> dict[str, Any] | None:
        return None

    # ------------------------------------------------------------------ input
    async def move(self, x: int, y: int) -> None:
        sx, sy = self.origin[0] + x, self.origin[1] + y
        rc, _out, err = await self._run("swaymsg", "seat", "-", "cursor", "set", str(sx), str(sy))
        if rc != 0:
            raise TargetError(f"swaymsg cursor set failed: {err.decode(errors='replace')[:200]}")

    async def _unsupported(self, action: str) -> None:
        raise UnsupportedTargetAction(f"Action '{action}' is not supported by the desktop target. {_DESKTOP_UNSUPPORTED}")

    async def click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> None:
        await self._unsupported("click")

    async def drag(self, fx: int, fy: int, tx: int, ty: int) -> None:
        await self._unsupported("drag")

    async def scroll(self, direction: str, amount: int) -> None:
        await self._unsupported("scroll")

    async def type_text(self, text: str) -> None:
        await self._unsupported("type")

    async def press_key(self, key: str) -> None:
        await self._unsupported("key")

    async def navigate(self, url: str) -> str:
        await self._unsupported("navigate")
        return ""

    async def back(self) -> str:
        await self._unsupported("back")
        return ""

    async def new_tab(self) -> str:
        await self._unsupported("new_tab")
        return ""
