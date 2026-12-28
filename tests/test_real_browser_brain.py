"""Real-browser brain tests: helpers, clipboard, brain selection, and an opt-in live run."""

from __future__ import annotations

import asyncio
import ctypes
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from computer_agent.ai.deepseek_browser import DeepSeekBrowser
from computer_agent.config import Config
from computer_agent.ai import real_browser_brain as rbb
from computer_agent.ai.real_browser_brain import (
    RealBrowserBrain,
    create_brain,
    css_to_screen,
    endpoint_url,
    find_browser,
    free_port,
    profile_dir_name,
    uses_real_browser,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="real-browser brain is Windows-only")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_find_browser_prefers_chrome_and_honours_preference(tmp_path, monkeypatch):
    chrome = tmp_path / "pf" / "Google" / "Chrome" / "Application" / "chrome.exe"
    edge = tmp_path / "pf86" / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    for p in (chrome, edge):
        p.parent.mkdir(parents=True)
        p.write_bytes(b"MZ")
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "pf86"))
    monkeypatch.setenv("LocalAppData", str(tmp_path / "lad"))
    monkeypatch.setitem(rbb.BROWSER_PATHS, "chrome", [r"{programfiles}\Google\Chrome\Application\chrome.exe"])
    monkeypatch.setitem(rbb.BROWSER_PATHS, "edge", [r"{programfiles(x86)}\Microsoft\Edge\Application\msedge.exe"])
    monkeypatch.setitem(rbb.BROWSER_PATHS, "brave", [r"{localappdata}\Brave\brave.exe"])

    assert find_browser("auto") == (str(chrome), "chrome")
    assert find_browser("edge") == (str(edge), "edge")
    assert find_browser("EDGE") == (str(edge), "edge")
    assert find_browser("brave") is None
    assert find_browser("chromium") is None


def test_css_to_screen_maps_viewport_point_to_physical_pixels():
    # Browser window at (100, 60), outer 1000x700, viewport 1000x620 -> toolbar offset 80.
    base = {"sx": 100, "sy": 60, "ow": 1000, "oh": 700, "iw": 1000, "ih": 620, "dpr": 1}
    assert css_to_screen({**base, "x": 500, "y": 300}) == (600, 440)
    # Device pixel ratio 2 scales everything (window origin + offsets + viewport point).
    assert css_to_screen({**base, "dpr": 2, "x": 10, "y": 20}) == (220, 320)
    # Window wider than viewport (vertical scrollbar / borders): horizontal inset is split evenly.
    assert css_to_screen({**base, "ow": 1016, "x": 500, "y": 0}) == (608, 140)
    # Browser chrome at the top is excluded from the viewport origin.
    assert css_to_screen({"x": 0, "y": 0, "ow": 1366, "oh": 720, "iw": 1366, "ih": 633, "sx": -8, "sy": -8}) == (-8, 79)


def test_resolve_profile_dir_copies_normal_browser_profile_into_agent_profile(tmp_path, monkeypatch):
    lad = tmp_path / "lad"
    ud = lad / "Google" / "Chrome" / "User Data"
    (ud / "Default" / "Network").mkdir(parents=True)
    (ud / "Default" / "Network" / "Cookies").write_bytes(b"cookies")
    (ud / "Default" / "Cache").mkdir()
    (ud / "Default" / "Cache" / "data.bin").write_bytes(b"cache")
    (ud / "Local State").write_text("{}")
    monkeypatch.setenv("LocalAppData", str(lad))

    assert rbb.find_default_user_data_dir("chrome") == ud
    assert rbb.find_default_user_data_dir("edge") is None
    assert rbb.find_default_user_data_dir("brave") is None

    cfg = Config(profiles_dir=tmp_path / "profiles")

    # Default: the browser uses the dedicated agent profile and copies the normal one into it.
    cfg.deepseek_use_real_profile = True
    path, copies = rbb.resolve_profile_dir(cfg, "chrome")
    assert (path, copies) == (tmp_path / "profiles" / "deepseek-chrome", True)
    assert rbb.profile_imported(path) is False

    errors = rbb.import_real_profile(ud, path)
    assert errors == []
    assert rbb.profile_imported(path) is True
    assert (path / "Default" / "Network" / "Cookies").read_bytes() == b"cookies"
    assert (path / "Local State").is_file()
    assert not (path / "Default" / "Cache").exists()

    # Clean mode (or missing normal profile): dedicated agent dir, no copy.
    cfg.deepseek_use_real_profile = False
    path, copies = rbb.resolve_profile_dir(cfg, "chrome")
    assert copies is False and path == tmp_path / "profiles" / "deepseek-chrome"

    cfg.deepseek_use_real_profile = True
    path, copies = rbb.resolve_profile_dir(cfg, "edge")
    assert copies is False and path == tmp_path / "profiles" / "deepseek-edge"


def test_endpoint_and_profile_helpers(monkeypatch):
    url = endpoint_url("127.0.0.1", 9222)
    assert url == "http://127.0.0.1:9222"
    assert profile_dir_name("chrome") == "deepseek-chrome"
    port = free_port()
    assert 1024 <= port <= 65535


def test_create_brain_selects_real_browser_only_when_installed(cfg, monkeypatch):
    monkeypatch.setattr(rbb, "IS_WINDOWS", True)
    monkeypatch.setattr(rbb, "find_browser", lambda pref="auto": (r"C:\chrome.exe", "chrome") if pref != "brave" else None)

    cfg.deepseek_browser = "auto"
    assert uses_real_browser(cfg) is True
    brain = create_brain(cfg, notify=lambda _m: None)
    assert isinstance(brain, RealBrowserBrain)
    assert brain.browser_choice == "auto"

    cfg.deepseek_browser = "playwright"
    assert uses_real_browser(cfg) is False
    assert type(create_brain(cfg)) is DeepSeekBrowser

    # Missing requested browser falls back to the old Firefox brain rather than failing later.
    cfg.deepseek_browser = "brave"
    assert uses_real_browser(cfg) is False
    assert type(create_brain(cfg)) is DeepSeekBrowser


# ---------------------------------------------------------------------------
# Clipboard helpers
# ---------------------------------------------------------------------------


def test_dib_bytes_header_and_bottom_up_rows():
    from computer_agent.automation.win_clipboard import dib_bytes

    img = Image.new("RGB", (2, 2), (255, 0, 0))
    img.putpixel((0, 0), (0, 255, 0))  # top-left pixel green
    img.putpixel((1, 1), (0, 0, 255))  # bottom-right pixel blue
    data = dib_bytes(img)
    header = data[:40]
    size, width, height, planes, bpp, compression = (
        int.from_bytes(header[0:4], "little"),
        int.from_bytes(header[4:8], "little", signed=True),
        int.from_bytes(header[8:12], "little", signed=True),
        int.from_bytes(header[12:14], "little"),
        int.from_bytes(header[14:16], "little"),
        int.from_bytes(header[16:20], "little"),
    )
    assert (size, width, height, planes, bpp, compression) == (40, 2, 2, 1, 32, 0)
    pixels = data[40:]
    assert len(pixels) == 2 * 2 * 4
    # Bottom-up: first row in the buffer is the image's bottom row; bytes are B, G, R, A.
    first_row = pixels[:8]
    assert tuple(first_row[0:4]) == (0, 0, 255, 255)  # bottom-left red -> BGR (0, 0, 255)
    assert tuple(first_row[4:8]) == (255, 0, 0, 255)  # bottom-right blue -> BGR (255, 0, 0)
    second_row = pixels[8:16]
    assert tuple(second_row[0:4]) == (0, 255, 0, 255)  # top-left green -> BGR (0, 255, 0)


def test_clipboard_text_and_image_roundtrip():
    from computer_agent.automation import win_clipboard as wc

    user32 = ctypes.windll.user32
    original = wc.get_clipboard_text()
    try:
        wc.set_clipboard_text("hello — DeepSeek ✓")
        assert wc.get_clipboard_text() == "hello — DeepSeek ✓"

        buf = io.BytesIO()
        Image.new("RGB", (40, 30), (10, 20, 30)).save(buf, format="PNG")
        wc.set_clipboard_image(buf.getvalue())
        assert user32.IsClipboardFormatAvailable(wc.CF_DIB)
        png_format = user32.RegisterClipboardFormatW("PNG")
        assert png_format and user32.IsClipboardFormatAvailable(png_format)
    finally:
        if original:
            wc.set_clipboard_text(original)


# ---------------------------------------------------------------------------
# Opt-in live integration test (real Chrome + real mouse/keyboard + CDP sensor)
# ---------------------------------------------------------------------------

_FAKE_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>DeepSeek - Into the Unknown</title>
<style>
  html,body{margin:0;height:100%;font-family:Segoe UI,Arial,sans-serif;background:#fff}
  #main{padding:24px 40px 200px}
  .ds-markdown{max-width:760px;margin:12px auto;padding:12px 16px;border:1px solid #ddd;border-radius:12px;white-space:pre-wrap}
  #composer{position:fixed;left:calc((100vw - 760px)/2);bottom:22px;width:760px;box-sizing:border-box;border:1px solid #ccc;border-radius:16px;padding:12px 14px;background:#fff}
  #previews img{width:72px;height:48px;object-fit:cover;border:1px solid #2b7fff}
  #input{min-height:44px;outline:none;white-space:pre-wrap;font-size:14px;line-height:1.4}
</style></head>
<body>
<div id="main"><div id="messages"></div></div>
<div id="composer">
  <div id="previews"></div>
  <div id="input" contenteditable="true" role="textbox" aria-label="Message DeepSeek"></div>
</div>
<script>
const input = document.getElementById('input');
const previews = document.getElementById('previews');
let pendingFiles = [];
let replyCount = 0;
input.addEventListener('paste', (e) => {
  const items = e.clipboardData ? [...(e.clipboardData.items || [])] : [];
  const imgs = items.filter(it => it.type && it.type.indexOf('image/') === 0);
  if (imgs.length) {
    e.preventDefault();
    for (const it of imgs) {
      const f = it.getAsFile();
      if (!f) continue;
      pendingFiles.push(f);
      const im = document.createElement('img');
      im.src = URL.createObjectURL(f);
      previews.appendChild(im);
    }
  }
});
function sendNow() {
  const text = (input.innerText || '').trim();
  if (!text && pendingFiles.length === 0) return;
  const fileCount = pendingFiles.length;
  window.__lastUser = { text: text, files: fileCount };
  input.innerHTML = '';
  previews.innerHTML = '';
  pendingFiles = [];
  replyCount += 1;
  const md = document.createElement('div');
  md.className = 'ds-markdown';
  document.getElementById('messages').appendChild(md);
  const reply = JSON.stringify({ action: 'done', summary: 'reply #' + replyCount + ' images=' + fileCount });
  let i = 0;
  const timer = setInterval(() => {
    i += 6;
    md.innerText = reply.slice(0, i);
    if (i >= reply.length) { clearInterval(timer); md.innerText = reply; }
  }, 40);
}
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendNow(); }
});
</script></body></html>
"""


def _serve_fake_page():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = _FAKE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # noqa: D401
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


@pytest.mark.skipif(os.environ.get("CUA_LIVE_BROWSER_TESTS") != "1", reason="set CUA_LIVE_BROWSER_TESTS=1 to drive a real browser window")
async def test_real_browser_brain_drives_chrome_with_real_input(tmp_path):
    if not find_browser("chrome"):
        pytest.skip("Chrome is not installed")
    from PIL import ImageDraw
    from playwright.async_api import async_playwright

    from computer_agent.automation.windows_desktop import WindowsDesktopTarget

    server, port = _serve_fake_page()
    base = tmp_path / "live"
    base.mkdir()
    from conftest import make_cfg

    cfg = make_cfg(
        base,
        deepseek_url=f"http://127.0.0.1:{port}/",
        deepseek_browser="chrome",
        deepseek_use_real_profile=False,
        stability_ms=600.0,
        poll_ms=80.0,
        response_timeout_s=45.0,
        human_wait_s=15.0,
    )
    shot = base / "shot.png"
    img = Image.new("RGB", (480, 300), (30, 90, 200))
    ImageDraw.Draw(img).rectangle([40, 40, 240, 160], fill=(240, 200, 40))
    img.save(shot)

    brain = RealBrowserBrain(cfg, browser="chrome", notify=lambda _m: None)
    pw = await async_playwright().start()
    clicks: list[tuple[int, int]] = []
    keys: list[str] = []
    try:
        await brain.start(pw)
        assert brain._input is not None and isinstance(brain._input, WindowsDesktopTarget)
        real_click = brain._input.click
        real_press = brain._input.press_key

        async def recording_click(x, y, *a, **kw):
            clicks.append((x, y))
            return await real_click(x, y, *a, **kw)

        async def recording_press(key, *a, **kw):
            keys.append(key)
            return await real_press(key, *a, **kw)

        brain._input.click = recording_click  # type: ignore[method-assign]
        brain._input.press_key = recording_press  # type: ignore[method-assign]

        reply = await brain.send("TURN-1: what is on the screenshot?", str(shot), timeout=45.0)
        assert "images=1" in reply, reply
        page = brain._page()
        last = await page.evaluate("() => window.__lastUser")
        assert last and last["files"] == 1, last
        assert last["text"].startswith("TURN-1")
        assert clicks, "composer was not clicked with the real mouse"
        assert "Control+v" in keys and "Enter" in keys

        reply2 = await brain.send("TURN-2 answer only", None, timeout=45.0)
        last2 = await page.evaluate("() => window.__lastUser")
        assert last2["files"] == 0, last2
        assert last2["text"].startswith("TURN-2")
        assert "images=0" in reply2
    finally:
        await brain.close()
        await pw.stop()
        server.shutdown()
        server.server_close()
        await asyncio.sleep(0.5)
