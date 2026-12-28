"""Target browser adapter: a dedicated Playwright-controlled Firefox window.

This is where the user's requested task is performed. It is completely separate
from the DeepSeek browser (different persistent profile). Screenshots come from
``page.screenshot()`` of this browser only, at the page's CSS pixel resolution
(device_scale_factor = 1), so AI coordinates map 1:1 to viewport coordinates.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from ..config import Config
from .browser_launcher import launch_firefox_context
from .errors import TargetClosedError, TargetError

log = logging.getLogger(__name__)

_PROBE_INTERACTIVE = (
    'button, a, [role="button"], [role="link"], [role="menuitem"], [role="checkbox"], '
    '[role="switch"], [role="tab"], [role="option"], input, textarea, select, '
    '[contenteditable="true"], [onclick]'
)

_PROBE_JS = """
([x, y, useFocused, interactiveSel]) => {
  let el;
  if (useFocused) {
    el = document.activeElement;
  } else {
    el = document.elementFromPoint(x, y);
  }
  if (!el) return null;
  let target = el;
  if (!useFocused && el.closest) {
    target = el.closest(interactiveSel) || el;
  }
  const parts = [];
  const push = (v) => {
    if (v === null || v === undefined) return;
    v = String(v).replace(/\\s+/g, ' ').trim();
    if (v && v.length < 300 && !parts.includes(v)) parts.push(v);
  };
  let n = target;
  for (let i = 0; i < 3 && n; i++) {
    if (n.getAttribute) {
      push(n.getAttribute('aria-label'));
      push(n.getAttribute('title'));
      push(n.getAttribute('data-placeholder'));
      push(n.getAttribute('aria-placeholder'));
    }
    n = n.parentElement;
  }
  if (target.isContentEditable) {
    const ph = target.closest('[data-placeholder], [aria-placeholder], [aria-label]');
    if (ph) { push(ph.getAttribute('data-placeholder')); push(ph.getAttribute('aria-label')); }
    for (const child of target.querySelectorAll('[data-placeholder], [aria-label], [placeholder]')) {
      push(child.getAttribute('data-placeholder')); push(child.getAttribute('aria-label')); push(child.getAttribute('placeholder'));
    }
  }
  let txt = (target.innerText || target.value || '').trim();
  if (!txt || txt.length > 300) txt = (el.innerText || el.value || '').trim();
  push(txt);
  const placeholder = (target.getAttribute && (target.getAttribute('placeholder') || target.getAttribute('aria-placeholder') || target.getAttribute('data-placeholder') || target.getAttribute('aria-label'))) || '';
  return {
    label: parts.join(' | ').slice(0, 400),
    tag: target.tagName || null,
    role: (target.getAttribute && target.getAttribute('role')) || (target.isContentEditable ? 'textbox' : null),
    placeholder: String(placeholder),
    id: target.id || '',
  };
}
"""


class BrowserTarget:
    kind = "browser"

    def __init__(self, cfg: Config, *, log_: logging.Logger | None = None):
        self.cfg = cfg
        self.log = log_ or log
        self._pw: Any = None
        self._external_pw: Any = None
        self.ctx: Any = None
        self._starting = False
        self.last_dialog: str | None = None
        self.last_popup: str | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self, playwright: Any = None) -> None:
        if self.ctx is not None:
            return
        if self._starting:
            return
        self._starting = True
        try:
            if playwright is None:
                self._pw = await __import__("playwright.async_api", fromlist=["async_playwright"]).async_playwright().start()
                playwright = self._pw
            elif playwright is not self._pw:
                self._external_pw = playwright
            self.ctx = await launch_firefox_context(playwright, self.cfg.target_profile, self.cfg.target_viewport, cfg=self.cfg)
            self.ctx.on("page", self._on_new_page)
            for p in list(self.ctx.pages):
                self._attach(p)
            page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
            start_url = self.cfg.target_start_url
            if start_url and start_url != "about:blank":
                try:
                    await page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("Target start URL failed to load (%s): %s", start_url, exc)
            self.log.info("Target browser ready (profile: %s)", self.cfg.target_profile)
        finally:
            self._starting = False

    async def close(self) -> None:
        try:
            if self.ctx is not None:
                await self.ctx.close()
        except Exception:  # noqa: BLE001
            pass
        self.ctx = None
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._pw = None

    async def ensure_started(self, playwright: Any = None) -> None:
        """Make sure a usable target browser + tab exists (recover after crash/close)."""
        pw = playwright or self._pw or self._external_pw
        if self.ctx is None:
            await self.start(pw)
            return
        try:
            pages = self.live_pages()
        except Exception:  # noqa: BLE001
            pages = []
        if pages:
            return
        try:
            page = await self.ctx.new_page()
            self._attach(page)
            self.log.info("Target browser had no tabs; opened a new one")
            return
        except Exception:  # noqa: BLE001
            pass
        # The browser process is gone: relaunch with the same persistent profile.
        self.log.warning("Target browser is not responding; relaunching it")
        old, self.ctx = self.ctx, None
        try:
            await old.close()
        except Exception:  # noqa: BLE001
            pass
        await self.start(pw)

    # ------------------------------------------------------------------ pages
    def live_pages(self) -> list[Any]:
        if self.ctx is None:
            return []
        return [p for p in self.ctx.pages if not p.is_closed()]

    def active_page(self) -> Any:
        pages = self.live_pages()
        if not pages:
            raise TargetClosedError("the target browser has no open tabs")
        return pages[-1]

    def _attach(self, page: Any) -> None:
        def _on_dialog(dialog: Any) -> None:
            self.last_dialog = f"{dialog.type}: {dialog.message[:200]}"
            self.log.info("Target dialog (%s): %s -> dismissing", dialog.type, dialog.message[:200])

            async def _dismiss() -> None:
                try:
                    await dialog.dismiss()
                except Exception:  # noqa: BLE001
                    pass

            asyncio.ensure_future(_dismiss())

        try:
            page.on("dialog", _on_dialog)
        except Exception:  # noqa: BLE001
            pass

    def _on_new_page(self, page: Any) -> None:
        self._attach(page)
        try:
            self.last_popup = page.url
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ capture / state
    async def screenshot_png(self) -> bytes:
        page = self.active_page()
        try:
            return await page.screenshot(type="png", timeout=20000)
        except Exception as exc:  # noqa: BLE001
            raise TargetError(f"screenshot failed: {exc}") from exc

    async def viewport_size(self) -> tuple[int, int]:
        page = self.active_page()
        try:
            vp = page.viewport_size
            if vp:
                return int(vp["width"]), int(vp["height"])
            size = await page.evaluate("[window.innerWidth, window.innerHeight]")
            return int(size[0]), int(size[1])
        except Exception:  # noqa: BLE001
            w, h = self.cfg.target_viewport
            return w, h

    async def state(self) -> dict[str, Any]:
        info: dict[str, Any] = {"url": None, "title": None, "tabs": 0, "dialog": None, "popup": None}
        try:
            page = self.active_page()
            info["url"] = page.url
            info["title"] = await asyncio.wait_for(page.title(), timeout=3.0)
            info["tabs"] = len(self.live_pages())
        except Exception as exc:  # noqa: BLE001
            info["error"] = str(exc)
        info["dialog"] = self.last_dialog
        info["popup"] = self.last_popup
        self.last_dialog = None
        self.last_popup = None
        return info

    async def probe_point(self, x: int, y: int) -> dict[str, Any] | None:
        try:
            page = self.active_page()
            return await page.evaluate(_PROBE_JS, [float(x), float(y), False, _PROBE_INTERACTIVE])
        except Exception as exc:  # noqa: BLE001
            self.log.debug("probe_point failed: %s", exc)
            return None

    async def probe_focused(self) -> dict[str, Any] | None:
        try:
            page = self.active_page()
            return await page.evaluate(_PROBE_JS, [0, 0, True, _PROBE_INTERACTIVE])
        except Exception as exc:  # noqa: BLE001
            self.log.debug("probe_focused failed: %s", exc)
            return None

    # ------------------------------------------------------------------ input
    async def click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> None:
        await self.active_page().mouse.click(x, y, button=button, click_count=clicks)

    async def move(self, x: int, y: int) -> None:
        await self.active_page().mouse.move(x, y)

    async def drag(self, fx: int, fy: int, tx: int, ty: int) -> None:
        mouse = self.active_page().mouse
        await mouse.move(fx, fy)
        await mouse.down()
        await mouse.move(tx, ty, steps=15)
        await mouse.up()

    async def scroll(self, direction: str, amount: int) -> None:
        dx = {"left": -1, "right": 1}.get(direction, 0) * amount
        dy = {"up": -1, "down": 1}.get(direction, 0) * amount
        await self.active_page().mouse.wheel(dx, dy)

    async def type_text(self, text: str) -> None:
        await self.active_page().keyboard.insert_text(text)

    async def press_key(self, key: str) -> None:
        await self.active_page().keyboard.press(key)

    async def navigate(self, url: str) -> str:
        page = self.active_page()
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            status = resp.status if resp is not None else None
            return f"navigated to {page.url}" + (f" (HTTP {status})" if status else "")
        except Exception as exc:  # noqa: BLE001
            # A timeout can still mean the page loaded slowly; report what we see.
            if "Timeout" in type(exc).__name__ or "Timeout" in str(exc):
                return f"navigation still loading after 30s; current url is {page.url}"
            raise TargetError(f"navigation failed: {exc}") from exc

    async def back(self) -> str:
        page = self.active_page()
        try:
            await page.go_back(wait_until="domcontentloaded", timeout=20000)
        except Exception as exc:  # noqa: BLE001
            if "Timeout" not in str(exc) and "Timeout" not in type(exc).__name__:
                raise TargetError(f"back failed: {exc}") from exc
        return f"went back to {page.url}"

    async def new_tab(self) -> str:
        if self.ctx is None:
            raise TargetClosedError("target browser is not running")
        page = await self.ctx.new_page()
        self._attach(page)
        try:
            await page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass
        return f"opened new tab ({len(self.live_pages())} tabs total)"
