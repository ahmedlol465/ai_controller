"""Central configuration. Every tunable can be overridden with a ``CUA_`` env var."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return float(raw) if raw is not None else default
    except ValueError:
        return default


@dataclass
class Config:
    # --- paths -------------------------------------------------------------
    base_dir: Path = BASE_DIR
    profiles_dir: Path = field(default_factory=lambda: Path(_env_str("CUA_PROFILES_DIR", str(BASE_DIR / "profiles"))))
    screenshots_dir: Path = field(default_factory=lambda: Path(_env_str("CUA_SCREENSHOTS_DIR", str(BASE_DIR / "screenshots"))))
    logs_dir: Path = field(default_factory=lambda: Path(_env_str("CUA_LOGS_DIR", str(BASE_DIR / "logs"))))
    downloads_dir: Path = field(default_factory=lambda: Path(_env_str("CUA_DOWNLOADS_DIR", str(BASE_DIR / "downloads"))))

    # --- DeepSeek web UI -----------------------------------------------------
    deepseek_url: str = field(default_factory=lambda: _env_str("CUA_DEEPSEEK_URL", "https://chat.deepseek.com/"))
    # Windows: "auto" (real installed Chrome/Edge/Brave driven by the real mouse/keyboard),
    # or "chrome" / "edge" / "brave" to pick one, or "playwright" for the older Firefox brain.
    deepseek_browser: str = field(default_factory=lambda: _env_str("CUA_DEEPSEEK_BROWSER", "auto"))
    # Windows real-browser brain: copy the user's normal browser profile (cookies/logins/extensions)
    # into the agent profile so DeepSeek opens already signed in. Set to "0" for a clean profile.
    deepseek_use_real_profile: bool = field(
        default_factory=lambda: os.environ.get("CUA_DEEPSEEK_REAL_PROFILE", "1").strip().lower() not in ("0", "false", "no", "off")
    )
    brain_viewport: tuple[int, int] = (1280, 800)

    # --- target environment ---------------------------------------------
    # "browser"   -> Playwright-controlled Firefox window (default, fully tested)
    # "extension" -> the user's normal Firefox via the WebExtension bridge (real logins)
    # "desktop"   -> Sway/Wayland desktop capture (grim); OS input needs optional ydotool
    target_mode: str = field(default_factory=lambda: _env_str("CUA_TARGET_MODE", "browser"))
    target_viewport: tuple[int, int] = (1280, 720)
    target_start_url: str = field(default_factory=lambda: _env_str("CUA_TARGET_START_URL", "about:blank"))
    headless: bool = field(default_factory=lambda: os.environ.get("CUA_HEADLESS", "0") == "1")

    # --- loop limits ---------------------------------------------------------
    max_actions: int = field(default_factory=lambda: _env_int("CUA_MAX_ACTIONS", 40))
    max_duration_s: float = field(default_factory=lambda: _env_float("CUA_MAX_DURATION_S", 900.0))
    response_timeout_s: float = field(default_factory=lambda: _env_float("CUA_RESPONSE_TIMEOUT_S", 240.0))
    human_wait_s: float = field(default_factory=lambda: _env_float("CUA_HUMAN_WAIT_S", 900.0))
    action_timeout_s: float = field(default_factory=lambda: _env_float("CUA_ACTION_TIMEOUT_S", 30.0))
    max_consecutive_errors: int = field(default_factory=lambda: _env_int("CUA_MAX_CONSECUTIVE_ERRORS", 3))
    max_repairs_per_step: int = field(default_factory=lambda: _env_int("CUA_MAX_REPAIRS_PER_STEP", 2))
    max_brain_recoveries: int = field(default_factory=lambda: _env_int("CUA_MAX_BRAIN_RECOVERIES", 2))

    # --- timing --------------------------------------------------------------
    stability_ms: int = field(default_factory=lambda: _env_int("CUA_STABILITY_MS", 2500))
    settle_ms: int = field(default_factory=lambda: _env_int("CUA_SETTLE_MS", 500))
    poll_ms: int = field(default_factory=lambda: _env_int("CUA_POLL_MS", 250))

    # --- limits --------------------------------------------------------------
    max_text_len: int = field(default_factory=lambda: _env_int("CUA_MAX_TEXT_LEN", 4000))
    max_screenshot_dim: int = field(default_factory=lambda: _env_int("CUA_MAX_SCREENSHOT_DIM", 1600))
    wait_max_s: float = 30.0
    scroll_amount_max: int = 5000

    # --- Firefox extension target -------------------------------------------
    # Port/token defaults come from extension/config.json; the env override is for
    # automated tests only. The extension must use the same values.
    extension_connect_timeout_s: float = field(
        default_factory=lambda: _env_float("CUA_EXTENSION_CONNECT_TIMEOUT_S", 120.0)
    )

    # --- safety --------------------------------------------------------------
    # Require explicit approval for clicks/Enter presses whose element label matches
    # the risky-action vocabulary even if the AI forgot to return approval_required.
    risk_guard_enabled: bool = field(default_factory=lambda: os.environ.get("CUA_RISK_GUARD", "1") == "1")

    # --- misc ----------------------------------------------------------------
    stop_file: Path = field(default_factory=lambda: Path(_env_str("CUA_STOP_FILE", str(BASE_DIR / "STOP"))))

    def ensure_dirs(self) -> None:
        for d in (
            self.profiles_dir,
            self.screenshots_dir,
            self.logs_dir,
            self.downloads_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    @property
    def deepseek_profile(self) -> Path:
        return self.profiles_dir / "deepseek"

    @property
    def target_profile(self) -> Path:
        return self.profiles_dir / "target"
