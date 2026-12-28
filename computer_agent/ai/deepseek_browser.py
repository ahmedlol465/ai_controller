"""DeepSeek web chat automation (chat.deepseek.com through the normal browser UI).

No API, no API key, no direct model endpoint. The module drives a visible,
persistent Playwright Firefox profile:

  * reuses the authenticated session stored in ``profiles/deepseek``;
  * never asks for or stores credentials - the human signs in manually;
  * stops for CAPTCHA / human-verification pages and waits for the human to
    solve them in the visible window (it never tries to bypass them);
  * attaches screenshots through the site's file input (with a drag-drop
    fallback), types the prompt, submits it, detects streaming completion by
    text stability, and extracts the last assistant message;
  * recovers from DOM changes by trying several selector strategies and by
    starting a fresh chat when the session state is lost.

Because the DeepSeek front-end is a closed-source SPA whose DOM can change at
any time, selectors are centralised in this module and ``--probe-deepseek``
prints what was detected so the mapping can be verified in a live session.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from enum import Enum
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from ..automation.browser_launcher import launch_firefox_context
from ..config import Config
from .prompt_builder import SYSTEM_PROMPT, build_system_ack_prompt

log = logging.getLogger(__name__)


class DeepSeekError(RuntimeError):
    """Base class for DeepSeek web UI failures."""


class DeepSeekTimeout(DeepSeekError):
    pass


class DeepSeekResponseError(DeepSeekError):
    pass


class DeepSeekUploadError(DeepSeekError):
    pass


class DeepSeekHumanActionNeeded(DeepSeekError):
    """A login wall or human-verification challenge is blocking the chat."""


class PageState(str, Enum):
    READY = "ready"
    LOGIN = "login"
    CHALLENGE = "challenge"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# In-page JavaScript helpers (centralised so DOM changes are easy to patch)
# ---------------------------------------------------------------------------

_JS_HELPERS = r"""
const __cuaVis = (el) => {
  if (!el) return false;
  const r = el.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return false;
  const s = getComputedStyle(el);
  return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
};
const __cuaInputSelectors = [
  'textarea#chat-input',
  'textarea[placeholder*="Message DeepSeek"]',
  'textarea[placeholder*="Ask" i]',
  'textarea[placeholder*="Send" i]',
  'div[contenteditable="true"]',
  '[role="textbox"]',
  'textarea',
];
const __cuaFindInput = () => {
  for (const sel of __cuaInputSelectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (!__cuaVis(el)) continue;
      if (el.disabled || el.readOnly) continue;
      const r = el.getBoundingClientRect();
      if (r.width < 40 || r.height < 10) continue;
      if (el.tagName === 'TEXTAREA' && r.height < 14) continue;
      return el;
    }
  }
  return null;
};
const __cuaMarkInput = () => {
  const el = __cuaFindInput();
  document.querySelectorAll('[data-cua-input]').forEach(n => n.removeAttribute('data-cua-input'));
  if (el) el.setAttribute('data-cua-input', '1');
  return el;
};
const __cuaMessages = () => {
  const sels = ['.ds-markdown', '[class*="ds-markdown"]', '[class*="markdown"]'];
  let nodes = [];
  for (const sel of sels) {
    const found = [...document.querySelectorAll(sel)].filter(__cuaVis).filter(el => (el.innerText || '').trim().length > 0);
    if (found.length) { nodes = found; break; }
  }
  const outer = nodes.filter(n => !nodes.some(o => o !== n && o.contains(n)));
  return outer.map(n => (n.innerText || '').trim());
};
"""

_JS_CLASSIFY = "() => {" + _JS_HELPERS + r"""
  const text = (document.body && document.body.innerText) ? document.body.innerText.slice(0, 8000) : '';
  const title = document.title || '';
  const url = location.href || '';
  const input = __cuaFindInput();
  const offset = document.querySelector('#errorPageContainer, .neterror');
  const offline = !!offset || url.startsWith('about:neterror') || /problem loading page|unable to connect|server not found/i.test(title);
  const captchaSel = '#amzn-captcha-verify-button, .amzn-captcha-verify-button, iframe[src*="captcha" i], iframe[title*="captcha" i], iframe[src*="challenges" i], [id*="captcha" i], [class*="captcha" i]';
  const captchaEl = !!document.querySelector(captchaSel);
  const challengeText = /confirm you are human|complete the security check|verify you are (a )?human|are you a robot|i'?m not a robot|unusual traffic|checking your browser|just a moment\.\.\.|human verification/i.test(title + '\n' + text);
  const password = [...document.querySelectorAll('input[type="password"]')].some(__cuaVis);
  const loginBtn = [...document.querySelectorAll('button, a, [role="button"]')].filter(__cuaVis).some(el => {
    const t = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')).trim();
    return /^(log ?in|sign ?in|登录|注册|log in\/sign up)$/i.test(t);
  });
  const messages = __cuaMessages().length;
  return {
    url, title, hasInput: !!input, hasPassword: password, loginButton: loginBtn, messages,
    offline, challenge: captchaEl || challengeText, captchaEl,
    sample: text.slice(0, 600),
  };
}"""

_JS_ATTACHMENT_SCORE = "() => {" + _JS_HELPERS + r"""
  const input = document.querySelector('[data-cua-input="1"]') || __cuaFindInput();
  if (!input) return 0;
  let root = input;
  for (let i = 0; i < 6 && root.parentElement; i++) root = root.parentElement;
  let score = 0;
  for (const img of root.querySelectorAll('img')) {
    if (!__cuaVis(img)) continue;
    const src = img.currentSrc || img.src || '';
    if (/^(blob:|data:image)/i.test(src)) score++;
  }
  for (const el of root.querySelectorAll('*')) {
    if (el === input) continue;
    if (!__cuaVis(el)) continue;
    const bg = getComputedStyle(el).backgroundImage || '';
    if (/blob:|data:image/i.test(bg)) score++;
    const cls = (typeof el.className === 'string') ? el.className : '';
    if (/(attachment|file-?item|file-?card|file-?preview|upload-?item|upload-?preview|image-?preview|img-?preview)/i.test(cls)) score++;
  }
  return score;
}"""

_JS_SEND_BUTTON = "() => {" + _JS_HELPERS + r"""
  const input = document.querySelector('[data-cua-input="1"]') || __cuaFindInput();
  if (!input) return null;
  document.querySelectorAll('[data-cua-send]').forEach(n => n.removeAttribute('data-cua-send'));
  const root = input.closest('form') || input.parentElement?.parentElement || input.parentElement || document.body;
  const cands = [...root.querySelectorAll('button, [role="button"]')].filter(__cuaVis).filter(el => !el.closest('[data-cua-disabled]'));
  const labelled = cands.find(el => /send|submit|发送|提交/i.test(((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '') + ' ' + (el.innerText || '')).trim()));
  if (labelled) { labelled.setAttribute('data-cua-send', '1'); return {how: 'label', text: (labelled.innerText || labelled.getAttribute('aria-label') || '').slice(0, 60)}; }
  const inRoot = cands.filter(el => { const t = (el.innerText || '').trim(); return t.length === 0 || /send|发送/i.test(t); });
  if (inRoot.length) { const b = inRoot[inRoot.length - 1]; b.setAttribute('data-cua-send', '1'); return {how: 'last-button-in-composer', text: (b.innerText || '').slice(0, 60)}; }
  return null;
}"""

_JS_SNAPSHOT = "() => {" + _JS_HELPERS + r"""
  const responses = __cuaMessages();
  const streaming = [...document.querySelectorAll('button, [role="button"], [class*="stop" i]')].filter(__cuaVis).some(el => {
    const cls = (el.className && typeof el.className === 'string') ? el.className : '';
    const s = (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '') + ' ' + cls + ' ' + (el.innerText || '');
    return /\b(stop|stop generating|stop streaming|abort|停止生成|停止回答)\b/i.test(s);
  });
  const text = (document.body && document.body.innerText) ? document.body.innerText : '';
  const m = text.match(/the server is busy[^\n]{0,80}|server is busy[^\n]{0,60}|network error[^\n]{0,60}|something went wrong[^\n]{0,60}|too many requests[^\n]{0,60}|failed to respond[^\n]{0,60}|服务器繁忙[^\n]{0,20}/i);
  return { responses, streaming, banner: m ? m[0] : null };
}"""

_JS_INPUT_TEXT = "() => {" + _JS_HELPERS + r"""
  const el = document.querySelector('[data-cua-input="1"]') || __cuaFindInput();
  if (!el) return null;
  return (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') ? (el.value || '') : (el.innerText || '');
}"""

_JS_DROP_FALLBACK = r"""
async ([b64, name]) => {
  const sel = ['textarea#chat-input', 'div[contenteditable="true"]', '[role="textbox"]', 'textarea'];
  let input = null;
  for (const s of sel) { const el = document.querySelector(s); if (el) { input = el; break; } }
  if (!input) return false;
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const file = new File([bytes], name, { type: 'image/png' });
  const dt = new DataTransfer();
  dt.items.add(file);
  // Dispatch on the input itself with bubbling enabled: the page's drop handler
  // normally lives on a composer wrapper and receives the bubbled event.
  for (const type of ['dragenter', 'dragover', 'drop']) {
    const ev = new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt });
    input.dispatchEvent(ev);
  }
  return true;
}
"""


def _norm(text: str) -> str:
    return " ".join((text or "").split())


class DeepSeekBrowser:
    """Implements the :class:`~computer_agent.ai.brain.Brain` protocol via the DeepSeek website."""

    def __init__(self, cfg: Config, *, notify: Callable[[str], None] | None = None, log_: logging.Logger | None = None):
        self.cfg = cfg
        self.log = log_ or log
        self.notify = notify or (lambda msg: print(msg, flush=True))
        self._pw: Any = None
        self.ctx: Any = None
        self._system_sent = False
        self.last_state: PageState | None = None
        self.last_turn_prompt: str | None = None
        self._nav_error: str | None = None

    # ------------------------------------------------------------------ context
    def _page(self) -> Any:
        if self.ctx is None:
            raise DeepSeekError("DeepSeek browser is not running")
        pages = [p for p in self.ctx.pages if not p.is_closed()]
        if not pages:
            raise DeepSeekError("DeepSeek browser has no open tab")
        # Prefer the tab on the configured DeepSeek host so a lingering OAuth/popup
        # tab can never hijack the conversation.
        host = urlparse(self.cfg.deepseek_url).hostname or ""
        if host:
            for p in reversed(pages):
                try:
                    if urlparse(p.url).hostname == host:
                        return p
                except Exception:  # noqa: BLE001
                    continue
        return pages[-1]

    async def _launch(self, playwright: Any = None) -> None:
        if self.ctx is not None:
            return
        if playwright is None:
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
            playwright = self._pw
        self.ctx = await launch_firefox_context(
            playwright, self.cfg.deepseek_profile, self.cfg.brain_viewport, cfg=self.cfg
        )
        for page in self.ctx.pages:
            self._dismiss_dialogs(page)
        self.ctx.on("page", self._dismiss_dialogs)

    def _dismiss_dialogs(self, page: Any) -> None:
        def _on_dialog(dialog: Any) -> None:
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

    async def start(self, playwright: Any = None) -> None:
        """Launch the browser, open DeepSeek, wait for human sign-in if needed, start a chat."""
        await self._launch(playwright)
        await self._goto_home()
        await self.wait_until_ready()
        await self.start_session()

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

    # ------------------------------------------------------------------ state detection
    async def _goto_home(self) -> None:
        page = self._page()
        try:
            await page.goto(self.cfg.deepseek_url, wait_until="domcontentloaded", timeout=60000)
            self._nav_error = None
        except Exception as exc:  # noqa: BLE001
            self._nav_error = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
            self.log.warning("DeepSeek navigation warning: %s", self._nav_error)
        await asyncio.sleep(1.5)

    async def classify(self) -> dict[str, Any]:
        """Return page state info; never raises for closed pages (returns unknown)."""
        try:
            page = self._page()
            info = await page.evaluate(_JS_CLASSIFY) or {}
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)[:200], "url": None, "title": None, "hasInput": False, "challenge": False, "loginButton": False, "hasPassword": False, "offline": True}
        # Navigation failed and no page loaded: the site is unreachable.
        if self._nav_error and not info.get("hasInput") and (not info.get("url") or str(info.get("url")).startswith("about:")):
            info["offline"] = True
            info["nav_error"] = self._nav_error
        return info

    def state_from_info(self, info: dict[str, Any]) -> PageState:
        if info.get("offline") and not info.get("hasInput"):
            return PageState.OFFLINE
        if info.get("challenge"):
            return PageState.CHALLENGE
        if info.get("loginButton") or info.get("hasPassword"):
            return PageState.LOGIN
        if info.get("hasInput"):
            return PageState.READY
        return PageState.UNKNOWN

    async def page_state(self) -> PageState:
        info = await self.classify()
        self.last_state = self.state_from_info(info)
        return self.last_state

    async def wait_until_ready(self, timeout: float | None = None) -> None:
        """Wait for the chat UI; pause for the human on login / CAPTCHA pages."""
        timeout = self.cfg.human_wait_s if timeout is None else timeout
        deadline = time.monotonic() + timeout
        notified_for: PageState | None = None
        last_state: PageState | None = None
        while True:
            info = await self.classify()
            state = self.state_from_info(info)
            self.last_state = state
            if state == PageState.READY:
                if notified_for is not None:
                    self.notify("[INFO] DeepSeek is ready again. Continuing.")
                return
            if state != last_state:
                self.log.info("DeepSeek page state: %s (url=%s title=%r)", state.value, info.get("url"), info.get("title"))
                last_state = state
            if state in (PageState.LOGIN, PageState.CHALLENGE) and notified_for != state:
                notified_for = state
                try:
                    await self._page().bring_to_front()
                except Exception:  # noqa: BLE001
                    pass
                if state == PageState.CHALLENGE:
                    self.notify(
                        "[ACTION NEEDED] DeepSeek is showing a human-verification / CAPTCHA page. "
                        "The agent will not bypass it. Please complete the challenge manually in the "
                        "DeepSeek browser window; the agent is waiting and will continue automatically."
                    )
                else:
                    self.notify(
                        "[ACTION NEEDED] DeepSeek requires you to sign in. Please sign in manually in the "
                        "DeepSeek browser window (credentials are never requested or stored by this app). "
                        "The session is saved in the browser profile and reused next time. Waiting..."
                    )
            if time.monotonic() > deadline:
                if state == PageState.CHALLENGE:
                    raise DeepSeekHumanActionNeeded(
                        "DeepSeek is still showing a human-verification challenge and it was not completed in time. "
                        "Run `python -m computer_agent.main --setup`, solve the challenge and sign in once, then retry."
                    )
                if state == PageState.LOGIN:
                    raise DeepSeekHumanActionNeeded(
                        "DeepSeek is still waiting for a manual sign-in. Run `python -m computer_agent.main --setup` "
                        "to open the browser, sign in once (the persistent profile is reused afterwards), then retry."
                    )
                if state == PageState.OFFLINE:
                    raise DeepSeekError(
                        "DeepSeek website is unreachable from this browser (network/offline error page). "
                        "The agent does not fall back to any API; check connectivity and retry."
                    )
                raise DeepSeekError(
                    f"DeepSeek chat page did not become ready within {timeout:.0f}s (state={state.value}). "
                    f"url={info.get('url')!r} title={info.get('title')!r}. Run --probe-deepseek for details."
                )
            await asyncio.sleep(1.5)

    # ------------------------------------------------------------------ chat management
    async def start_session(self) -> None:
        """Start a fresh chat and send the persistent system instruction."""
        self._system_sent = False
        await self.new_chat()
        combined = SYSTEM_PROMPT + "\n" + build_system_ack_prompt()
        reply = await self.send(combined, None, timeout=min(self.cfg.response_timeout_s, 120.0))
        if not reply.strip():
            raise DeepSeekResponseError("DeepSeek did not acknowledge the system instruction")
        self._system_sent = True
        self.log.info("DeepSeek session initialized (system instruction acknowledged)")

    async def new_chat(self) -> None:
        await self._goto_home()
        await self.wait_until_ready()
        info = await self.classify()
        if info.get("messages", 0) > 0:
            # SPA kept the old conversation: try an explicit "New chat" control.
            if not await self._click_new_chat():
                await self._goto_home()
            await asyncio.sleep(0.8)
        await self._mark_input()
        self._system_sent = False

    async def _click_new_chat(self) -> bool:
        page = self._page()
        try:
            hit = await page.evaluate(
                r"""() => {
                  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
                  const cands = [...document.querySelectorAll('button, a, [role="button"], div, span')].filter(vis);
                  const el = cands.find(e => /^(new chat|new conversation|新对话|开启新对话)$/i.test(((e.innerText || '') + ' ' + (e.getAttribute('aria-label') || '')).trim()));
                  if (!el) return false;
                  el.click();
                  return true;
                }"""
            )
            return bool(hit)
        except Exception:  # noqa: BLE001
            return False

    async def _mark_input(self) -> bool:
        try:
            page = self._page()
            marked = await page.evaluate(
                "() => {" + _JS_HELPERS + r"""
                  const el = __cuaMarkInput();
                  return el ? {tag: el.tagName, id: el.id || '', ph: el.getAttribute('placeholder') || ''} : null;
                }"""
            )
            return bool(marked)
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ sending
    async def send(self, prompt: str, screenshot_path: str | None, *, timeout: float | None = None) -> str:
        """Attach screenshot (if any), enter prompt, submit, return the assistant's reply text."""
        page = self._page()
        if not await self._mark_input():
            # Session may have reset or navigated away; try to recover once.
            log.warning("DeepSeek chat input not found; reloading page")
            await self._goto_home()
            await self.wait_until_ready()
            if not await self._mark_input():
                raise DeepSeekError("DeepSeek chat input could not be located after reloading the page")

        pre = await self._responses()
        self.last_turn_prompt = prompt

        if screenshot_path:
            await self._attach_image(Path(screenshot_path))

        await self._fill_prompt(prompt)
        await self._submit(prompt)
        reply = await self._wait_for_response(prompt, pre_count=len(pre), pre_last=pre[-1] if pre else "", timeout=timeout)
        return reply

    async def _responses(self) -> list[str]:
        try:
            data = await self._page().evaluate(_JS_SNAPSHOT)
            return list(data.get("responses") or [])
        except Exception:  # noqa: BLE001
            return []

    async def _attachment_score(self) -> int:
        try:
            return int(await self._page().evaluate(_JS_ATTACHMENT_SCORE) or 0)
        except Exception:  # noqa: BLE001
            return 0

    async def _attach_image(self, path: Path) -> None:
        if not path.is_file():
            raise DeepSeekUploadError(f"screenshot file does not exist: {path}")
        page = self._page()
        before = await self._attachment_score()
        uploaded = False
        try:
            file_inputs = page.locator('input[type="file"]')
            count = await file_inputs.count()
            if count > 0:
                # Prefer an input that accepts images.
                chosen = None
                for i in range(min(count, 6)):
                    acc = (await file_inputs.nth(i).get_attribute("accept")) or ""
                    if not acc or "image" in acc.lower() or "*" in acc:
                        chosen = file_inputs.nth(i)
                        break
                chosen = chosen or file_inputs.first
                await chosen.set_input_files(str(path), timeout=15000)
                uploaded = True
                self.log.info("Screenshot attached through <input type=file>")
        except Exception as exc:  # noqa: BLE001
            self.log.warning("File input upload failed (%s); trying drag-drop fallback", str(exc).splitlines()[0])

        if not uploaded:
            try:
                b64 = base64.b64encode(path.read_bytes()).decode("ascii")
                ok = await page.evaluate(_JS_DROP_FALLBACK, [b64, path.name])
                uploaded = bool(ok)
                self.log.info("Screenshot attached through drag-drop fallback: %s", uploaded)
            except Exception as exc:  # noqa: BLE001
                raise DeepSeekUploadError(f"could not attach screenshot to DeepSeek chat: {exc}") from exc

        if not uploaded:
            raise DeepSeekUploadError(
                "DeepSeek chat has no file input and the drag-drop fallback failed; cannot attach the screenshot"
            )

        # Wait for the site to process the upload (preview appears near the composer).
        deadline = time.monotonic() + 12.0
        detected = False
        while time.monotonic() < deadline:
            score = await self._attachment_score()
            if score > before:
                detected = True
                break
            await asyncio.sleep(0.3)
        if detected:
            await asyncio.sleep(0.4)  # let upload finish / React settle
            self.log.info("Screenshot upload confirmed by preview")
        else:
            self.log.warning("Upload preview not detected within 12s; continuing anyway")

    async def _fill_prompt(self, prompt: str) -> None:
        page = self._page()
        probe = " ".join(prompt.split())[:60]
        last_len = 0
        for attempt in range(1, 4):
            # The SPA re-renders the composer during navigation; re-mark the live
            # element on every attempt instead of reusing a possibly detached node.
            if not await self._mark_input():
                await asyncio.sleep(0.6)
                continue
            loc = page.locator('[data-cua-input="1"]')
            try:
                await loc.click(timeout=5000)
            except Exception:  # noqa: BLE001
                pass
            filled = False
            try:
                await loc.fill(prompt, timeout=15000)
                filled = True
            except Exception as exc:  # noqa: BLE001
                self.log.warning("fill() failed (%s); falling back to insert_text", str(exc).splitlines()[0])
            if not filled:
                try:
                    await loc.click(timeout=5000)
                    await page.keyboard.insert_text(prompt)
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("insert_text failed (%s)", str(exc).splitlines()[0])
            await asyncio.sleep(0.45)
            current = await self._input_text()
            norm = " ".join((current or "").split())
            last_len = len(norm)
            if norm and (probe in norm or len(norm) >= max(20, int(len(prompt) * 0.5))):
                return
            self.log.warning(
                "Prompt did not stick in the DeepSeek input (attempt %d/3, %d of %d chars); retrying",
                attempt, last_len, len(prompt),
            )
            await asyncio.sleep(0.7)
        raise DeepSeekError(
            f"prompt text did not appear in the DeepSeek chat input after 3 attempts (last: {last_len} chars)"
        )

    async def _input_text(self) -> str | None:
        try:
            return await self._page().evaluate(_JS_INPUT_TEXT)
        except Exception:  # noqa: BLE001
            return None

    async def _submit(self, prompt: str) -> None:
        page = self._page()
        loc = page.locator('[data-cua-input="1"]')
        submitted = False
        try:
            await loc.press("Enter")
        except Exception as exc:  # noqa: BLE001
            self.log.warning("Enter press failed: %s", str(exc).splitlines()[0])

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            cur = await self._input_text()
            if cur is not None and not cur.strip():
                submitted = True
                break
            snap = await self._safe_snapshot()
            if snap and snap.get("streaming"):
                submitted = True
                break
        if not submitted:
            self.log.info("Enter did not submit; clicking the send button")
            clicked = await self._click_send_button()
            if clicked:
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.25)
                    cur = await self._input_text()
                    snap = await self._safe_snapshot()
                    if (cur is not None and not cur.strip()) or (snap and snap.get("streaming")):
                        submitted = True
                        break
        if not submitted:
            raise DeepSeekError("could not submit the prompt to DeepSeek (Enter and send-button both failed)")

    async def _click_send_button(self) -> bool:
        page = self._page()
        try:
            found = await page.evaluate(_JS_SEND_BUTTON)
            if not found:
                return False
            btn = page.locator('[data-cua-send="1"]').first
            await btn.click(timeout=4000)
            self.log.info("Clicked DeepSeek send button (%s)", found.get("how"))
            return True
        except Exception as exc:  # noqa: BLE001
            self.log.warning("Send button click failed: %s", str(exc).splitlines()[0])
            return False

    async def _safe_snapshot(self) -> dict[str, Any] | None:
        try:
            return await self._page().evaluate(_JS_SNAPSHOT)
        except Exception:  # noqa: BLE001
            return None

    async def _wait_for_response(self, prompt: str, *, pre_count: int, pre_last: str, timeout: float | None = None) -> str:
        timeout = self.cfg.response_timeout_s if timeout is None else timeout
        prompt_norm = _norm(prompt)
        start = time.monotonic()
        last_text: str | None = None
        last_change = start
        seen_new = False
        streaming_seen = False
        banner: str | None = None
        banner_since: float | None = None
        polls = 0

        while time.monotonic() - start < timeout:
            snap = await self._safe_snapshot()
            polls += 1
            now = time.monotonic()
            if snap:
                texts = [t for t in (snap.get("responses") or []) if _norm(t) and _norm(t) != prompt_norm]
                streaming = bool(snap.get("streaming"))
                streaming_seen = streaming_seen or streaming
                cur = texts[-1] if texts else ""
                if cur and (len(texts) > pre_count or cur != pre_last or cur == last_text):
                    if cur != last_text:
                        last_text = cur
                        last_change = now
                    seen_new = True
                if not seen_new and snap.get("banner"):
                    if banner_since is None:
                        banner = snap["banner"]
                        banner_since = now
                    elif now - banner_since > 4.0:
                        # No answer started streaming after the error banner appeared.
                        raise DeepSeekResponseError(f"DeepSeek reported an error: {banner}")
                elif seen_new:
                    banner = None
                    banner_since = None
            if seen_new and last_text:
                stable_ms = (now - last_change) * 1000.0
                # If the stop button still appears after the text has settled, give it
                # a little longer, then trust the text-stability signal (the indicator
                # selector can be stale across DOM versions).
                if (not streaming and stable_ms >= self.cfg.stability_ms) or stable_ms >= self.cfg.stability_ms * 2:
                    return last_text.strip()
            await asyncio.sleep(self.cfg.poll_ms / 1000.0)

        if banner and not seen_new:
            raise DeepSeekResponseError(f"DeepSeek reported an error: {banner}")
        raise DeepSeekTimeout(
            f"no completed DeepSeek response within {timeout:.0f}s "
            f"(new_text_seen={seen_new}, streaming_seen={streaming_seen}, polls={polls})"
        )

    # ------------------------------------------------------------------ recovery / diagnostics
    async def recover(self) -> None:
        """Recover after a failed turn: reload, wait for human if needed, start a new chat."""
        self.log.warning("Recovering DeepSeek session (reload -> readiness -> new chat)")
        try:
            page = self._page()
            if page.is_closed():
                raise DeepSeekError("page closed")
        except Exception:  # noqa: BLE001
            await self.close()
            await self._launch()
        await self._goto_home()
        await self.wait_until_ready()
        await self.start_session()

    async def ensure_session(self) -> None:
        """Make sure the system instruction is active in the current chat."""
        state = await self.page_state()
        if state != PageState.READY:
            await self.wait_until_ready()
        info = await self.classify()
        if not self._system_sent or info.get("messages", 0) == 0:
            await self.start_session()

    async def probe(self) -> dict[str, Any]:
        """Diagnostic snapshot for ``--probe-deepseek`` and tests."""
        info = await self.classify()
        state = self.state_from_info(info)
        try:
            page = self._page()
            dom = await page.evaluate(
                "() => {" + _JS_HELPERS + r"""
                  const vis = __cuaVis;
                  const desc = el => ({
                    tag: el.tagName, id: el.id || null, role: el.getAttribute('role'),
                    aria: el.getAttribute('aria-label'), ph: el.getAttribute('placeholder'),
                    cls: (typeof el.className === 'string' ? el.className : '').slice(0, 100),
                    text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 80),
                  });
                  const pick = s => [...document.querySelectorAll(s)].filter(vis).slice(0, 10).map(desc);
                  const input = __cuaFindInput();
                  return {
                    inputs: pick(__cuaInputSelectors.join(',')).slice(0, 8),
                    inputFound: !!input,
                    fileInputs: document.querySelectorAll('input[type="file"]').length,
                    buttons: pick('button, [role="button"]').slice(0, 20),
                    messageNodes: __cuaMessages().length,
                    lastMessagePreview: (__cuaMessages().slice(-1)[0] || '').slice(0, 160),
                  };
                }"""
            )
        except Exception as exc:  # noqa: BLE001
            dom = {"error": str(exc)[:200]}
        return {"state": state.value, "info": info, "dom": dom}
