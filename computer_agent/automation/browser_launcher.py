"""Shared Playwright/Firefox persistent-profile launcher.

One persistent profile is used for the DeepSeek chat browser and a different one
for the target browser, so the two contexts can never share cookies, tabs or
screenshots.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..config import Config


def wayland_environment() -> dict[str, str]:
    """Environment variables needed for native Wayland Firefox under Sway."""
    env = dict(os.environ)
    if env.get("WAYLAND_DISPLAY") and not env.get("DISPLAY"):
        # No XWayland: Firefox must use its Wayland backend.
        env["MOZ_ENABLE_WAYLAND"] = "1"
    env.setdefault("MOZ_CRASHREPORTER_DISABLE", "1")
    return env


def apply_wayland_env() -> None:
    """Mutate this process's environment before Playwright spawns Firefox."""
    os.environ.update({k: v for k, v in wayland_environment().items() if k in ("MOZ_ENABLE_WAYLAND", "MOZ_CRASHREPORTER_DISABLE")})


def _firefox_prefs(cfg: Config) -> dict[str, Any]:
    prefs: dict[str, Any] = {
        "browser.tabs.warnOnClose": False,
        "browser.download.folderList": 2,
        "browser.download.dir": str(cfg.downloads_dir),
        "browser.download.useDownloadDir": True,
        "browser.helperApps.neverAsk.saveToDisk": "application/octet-stream,application/pdf,text/csv,image/png",
        "browser.download.manager.showWhenStarting": False,
        "intl.accept_languages": "en-US, en",
        "layout.css.devPixelsPerPx": "1.0",
    }
    return prefs


async def launch_firefox_context(
    playwright: Any,
    profile_dir: Path,
    viewport: tuple[int, int],
    *,
    cfg: Config,
    headless: bool | None = None,
):
    """Launch Chromium-style persistent context for Firefox (Playwright build)."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    apply_wayland_env()
    w, h = viewport
    return await playwright.firefox.launch_persistent_context(
        str(profile_dir),
        headless=cfg.headless if headless is None else headless,
        viewport={"width": w, "height": h},
        args=["--no-remote"],
        firefox_user_prefs=_firefox_prefs(cfg),
        accept_downloads=True,
        locale="en-US",
        env=wayland_environment(),
    )
