"""Shared pytest fixtures: isolated config, local HTTP site, Playwright driver."""

from __future__ import annotations

import functools
import http.server
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from computer_agent.config import Config  # noqa: E402


def make_cfg(tmp_path: Path, **overrides) -> Config:
    cfg = Config(
        base_dir=tmp_path,
        profiles_dir=tmp_path / "profiles",
        screenshots_dir=tmp_path / "screenshots",
        logs_dir=tmp_path / "logs",
        downloads_dir=tmp_path / "downloads",
        headless=True,
        stability_ms=350,
        settle_ms=40,
        poll_ms=40,
        response_timeout_s=15.0,
        human_wait_s=15.0,
        action_timeout_s=10.0,
        max_screenshot_dim=4000,
        stop_file=tmp_path / "STOP",
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    cfg.ensure_dirs()
    return cfg


def png_bytes(color=(240, 240, 240), size=(1280, 720), fmt="PNG") -> bytes:
    import io

    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D102
        pass


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


@pytest.fixture
def site(tmp_path):
    """A local static HTTP site whose directory tests can write into."""
    root = tmp_path / "site"
    root.mkdir()
    handler = functools.partial(_QuietHandler, directory=str(root))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield SimpleNamespace(dir=root, url=base, port=srv.server_address[1])
    srv.shutdown()
    srv.server_close()


@pytest.fixture
async def pw():
    from playwright.async_api import async_playwright

    p = await async_playwright().start()
    yield p
    await p.stop()
