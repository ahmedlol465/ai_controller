#!/usr/bin/env python3
"""Live verification of the extension target in a real system Firefox (ESR).

Creates a throwaway Firefox profile in /tmp/opencode, installs the built XPI
into it, serves a local test page, and drives the page through ExtensionTarget.
Your normal Firefox profile is never touched.

Usage:
    .venv/bin/python scripts/build_extension.py
    .venv/bin/python scripts/verify_extension_live.py
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from computer_agent.automation.extension_install import install_extension  # noqa: E402
from computer_agent.automation.extension_target import ExtensionTarget  # noqa: E402
from computer_agent.config import Config  # noqa: E402
from computer_agent.vision.image_processor import changed_pixel_ratio, png_size  # noqa: E402

TEST_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>EXT START</title>
<style>
 body{margin:0;font-family:sans-serif}
 #btn{position:absolute;left:40px;top:40px;width:160px;height:60px}
 #field{position:absolute;left:40px;top:120px;width:300px;height:30px}
 #log{position:absolute;left:40px;top:180px}
 #spacer{position:absolute;left:0;top:500px;width:10px;height:2000px}
</style></head><body>
<button id="btn">Publish</button>
<input id="field" placeholder="Type here">
<div id="log">none</div>
<div id="spacer"></div>
<script>
document.getElementById('btn').addEventListener('click', e => {
  document.getElementById('log').textContent = 'clicked';
  document.title = 'CLICKED';
});
document.getElementById('field').addEventListener('input', e => {
  document.getElementById('log').textContent = 'typed:' + e.target.value;
  document.title = 'TYPED:' + e.target.value;
});
document.addEventListener('keydown', e => {
  if (e.key === 'Enter') document.title = 'ENTER:' + document.getElementById('field').value;
});
window.addEventListener('scroll', () => {
  if (window.scrollY > 50) document.title = 'SCROLLED:' + Math.round(window.scrollY);
});
</script></body></html>
"""

PAGE2_HTML = "<!doctype html><html><head><title>PAGE2</title></head><body><h1>Page Two</h1></body></html>"

PREF_LINES = [
    'user_pref("browser.startup.page", 0);',
    'user_pref("browser.startup.homepage", "about:blank");',
    'user_pref("browser.shell.checkDefaultBrowser", false);',
    'user_pref("datareporting.policy.dataSubmissionEnabled", false);',
    'user_pref("datareporting.healthreport.uploadEnabled", false);',
    'user_pref("toolkit.telemetry.enabled", false);',
    'user_pref("app.update.enabled", false);',
    'user_pref("browser.aboutwelcome.enabled", false);',
    'user_pref("browser.sessionstore.resume_from_crash", false);',
    'user_pref("browser.tabs.warnOnClose", false);',
]


def port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


async def main() -> int:
    xpi = ROOT / "dist" / "computer_agent_extension.xpi"
    if not xpi.is_file():
        print("Build the extension first: .venv/bin/python scripts/build_extension.py")
        return 2
    cfg = Config()
    token, port = ExtensionTarget._read_extension_config(cfg)
    if not port_free(port):
        print(f"Port {port} is already in use; close the other agent/bridge first.")
        return 2

    site = Path(tempfile.mkdtemp(prefix="ext_site_", dir="/tmp/opencode"))
    (site / "test.html").write_text(TEST_HTML, encoding="utf-8")
    (site / "page2.html").write_text(PAGE2_HTML, encoding="utf-8")

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):  # noqa: D102
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(site)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    test_url = f"{base}/test.html"
    page2_url = f"{base}/page2.html"

    profile = Path(tempfile.mkdtemp(prefix="ext_profile_", dir="/tmp/opencode"))
    installed = install_extension(profile, ROOT)
    print("installed extension via install_extension():", installed["installed_xpi"])
    # keep the temp profile quiet and local to the test
    with (profile / "user.js").open("a", encoding="utf-8") as fh:
        fh.write("\n" + "\n".join(PREF_LINES) + "\n")

    target = ExtensionTarget(cfg, notify=lambda m: print(m, flush=True))
    firefox_log = open("/tmp/opencode/ext_firefox.log", "wb")
    proc = None
    ok = False
    try:
        await target.start_bridge()
        print(f"bridge on 127.0.0.1:{target.port}; launching system Firefox with temp profile {profile}")
        env = dict(os.environ)
        env["MOZ_ENABLE_WAYLAND"] = "1"
        proc = subprocess.Popen(
            ["/usr/bin/firefox", "-no-remote", "-profile", str(profile), test_url],
            env=env, stdout=firefox_log, stderr=subprocess.STDOUT,
        )
        await target.wait_connected(timeout=75)
        print("connected; opening a target tab")
        cfg.target_start_url = test_url
        await target.start()

        await asyncio.sleep(0.8)
        st = await target.state()
        print("state:", {k: st[k] for k in ("url", "title", "tabs")})
        assert st["title"] == "EXT START", st

        vw, vh = await target.viewport_size()
        print("viewport:", vw, vh)
        assert vw > 200 and vh > 200

        shot1 = await target.screenshot_png()
        w1, h1 = png_size(shot1)
        Path("/tmp/opencode/ext_shot_initial.png").write_bytes(shot1)
        print("screenshot:", w1, "x", h1)
        assert shot1[:8] == b"\x89PNG\r\n\x1a\n" and w1 > 200

        probe = await target.probe_point(120, 70)
        print("probe_point(120,70):", probe)
        assert probe and "Publish" in probe["label"], probe

        await target.click(120, 70)
        await asyncio.sleep(0.4)
        st = await target.state()
        print("after click:", st["title"])
        assert st["title"] == "CLICKED", st
        shot2 = await target.screenshot_png()
        Path("/tmp/opencode/ext_shot_clicked.png").write_bytes(shot2)
        ratio = changed_pixel_ratio("/tmp/opencode/ext_shot_initial.png", "/tmp/opencode/ext_shot_clicked.png")
        print("pixel change after click:", ratio)
        assert ratio > 0.0

        await target.click(190, 135)
        await asyncio.sleep(0.2)
        focused = await target.probe_focused()
        print("probe_focused:", focused)
        assert focused and focused["tag"] == "INPUT", focused
        await target.type_text("hello")
        await asyncio.sleep(0.3)
        st = await target.state()
        print("after type:", st["title"])
        assert st["title"] == "TYPED:hello", st

        await target.press_key("Enter")
        await asyncio.sleep(0.3)
        st = await target.state()
        print("after Enter:", st["title"])
        assert st["title"] == "ENTER:hello", st

        await target.scroll("down", 400)
        await asyncio.sleep(0.5)
        st = await target.state()
        print("after scroll:", st["title"])
        assert st["title"].startswith("SCROLLED:"), st

        await target.navigate(page2_url)
        st = await target.state()
        print("after navigate:", st["title"], st["url"])
        assert st["title"] == "PAGE2" and st["url"] == page2_url, st

        await target.back()
        await asyncio.sleep(0.4)
        st = await target.state()
        print("after back:", st["title"], st["url"])
        assert st["url"] == test_url, st

        msg = await target.new_tab()
        await asyncio.sleep(0.4)
        st = await target.state()
        print("after new_tab:", msg, "| tabs=", st["tabs"], "url=", st["url"])
        assert st["tabs"] >= 2 and st["url"] == "about:blank", st

        ok = True
        print("EXTENSION LIVE VERIFICATION: PASS")
        return 0
    finally:
        await target.close()
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=8)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        subprocess.run(["pkill", "-f", f"ext_profile_"], check=False)
        firefox_log.close()
        srv.shutdown()
        srv.server_close()
        if ok:
            shutil.rmtree(profile, ignore_errors=True)
            shutil.rmtree(site, ignore_errors=True)
        else:
            print("kept profile for inspection:", profile)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
