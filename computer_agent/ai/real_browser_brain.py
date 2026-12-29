"""Real installed browser (Chrome / Edge / Brave) as the DeepSeek brain on Windows.

The older :class:`DeepSeekBrowser` drives Playwright's bundled Firefox with a saved
Playwright profile and DOM automation.  This variant instead opens the user's real
installed Chromium browser (Chrome by default) in its own agent profile, which by default
is copied once from the user's normal profile (so their cookies/logins/extensions are
there), or starts clean under ``profiles/`` when ``CUA_DEEPSEEK_REAL_PROFILE=0``:

  * **Real OS input** - the visible cursor glides to DeepSeek's message box, clicks it,
    screenshots are pasted from the Windows clipboard with a real ``Ctrl+V``, prompts
    are pasted with real ``Ctrl+V`` in chunks under 1400 chars (DeepSeek turns one
    long paste above ~2000 chars into attachment cards), and ``Enter`` is a real key press.
  * **Read-only sensing** - a loopback DevTools connection is attached only to read the
    page state, the assistant's reply text and the screen position of UI elements.
    Nothing is clicked or typed through the browser automation layer.
  * **Window etiquette** - the DeepSeek window is brought to the front for each turn
    and minimised again once the reply is read, so the desktop target is unobstructed
    for screenshots.  Hotkeys such as new tab / address bar use the real keyboard.
  * **Account switching** - a fresh sign-in page is shown whenever the dedicated profile
    has no session (see ``--reset-account`` in the CLI).  Signing in is always manual;
    the agent never asks for credentials or bypasses verification.

Windows-only; selected automatically on Windows unless ``CUA_DEEPSEEK_BROWSER=playwright``.
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..automation.win_clipboard import set_clipboard_image, set_clipboard_text
from ..config import Config
from .deepseek_browser import (
    _JS_HELPERS,
    DeepSeekBrowser,
    DeepSeekError,
    DeepSeekUploadError,
    PageState,
)

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

SW_MINIMIZE = 6
SW_RESTORE = 9
WM_CLOSE = 0x0010

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Placeholder names are lower-case because environment variable lookup below is
# case-insensitive (Windows stores them upper-case, tests/POSIX may not).
BROWSER_PATHS: dict[str, list[str]] = {
    "chrome": [
        r"{programfiles}\Google\Chrome\Application\chrome.exe",
        r"{programfiles(x86)}\Google\Chrome\Application\chrome.exe",
        r"{localappdata}\Google\Chrome\Application\chrome.exe",
    ],
    "edge": [
        r"{programfiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        r"{programfiles}\Microsoft\Edge\Application\msedge.exe",
        r"{localappdata}\Microsoft\Edge\Application\msedge.exe",
    ],
    "brave": [
        r"{programfiles}\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"{programfiles(x86)}\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"{localappdata}\BraveSoftware\Brave-Browser\Application\brave.exe",
    ],
}

_APP_EXE = {"chrome": "chrome", "edge": "msedge", "brave": "brave"}

# The user's normal browser user-data directory (profile with their logins / cookies).
DEFAULT_USER_DATA_DIRS: dict[str, str] = {
    "chrome": r"{localappdata}\Google\Chrome\User Data",
    "edge": r"{localappdata}\Microsoft\Edge\User Data",
    "brave": r"{localappdata}\BraveSoftware\Brave-Browser\User Data",
}

# Rebuildable caches inside the normal "Default" profile that are skipped when copying.
# Everything else (cookies, logins, preferences, bookmarks, extensions, IndexedDB, local
# storage, history) is copied so the agent browser behaves like the user's normal browser.
_PROFILE_SKIP_DIRS = {
    "Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
    "GrShaderCache", "GraphiteDawnCache", "ShaderCache", "Service Worker", "File System",
    "Shared Dictionary", "Storage", "blob_storage", "Crashpad", "component_crx_cache",
    "extensions_crx_cache", "optimization_guide_model_store", "Safe Browsing", "Streaming",
    "Segmentation Platform",
}
_NESTED_CACHE_DIRS = {"Cache", "Code Cache", "GPUCache", "DawnCache", "DawnWebGPUCache", "GrShaderCache", "ShaderCache"}
# Marker written inside the agent profile after copying the user's normal profile.
_PROFILE_MARKER = ".cua-profile-source"

if IS_WINDOWS:  # pragma: no branch - Windows-only module
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetFocus.argtypes = [wintypes.HWND]
    user32.SetFocus.restype = wintypes.HWND
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
else:  # pragma: no cover - imported on non-Windows only for type checks/tests
    user32 = None
    kernel32 = None

# Centre of the DeepSeek composer (or any marked element), in CSS pixels plus the
# window metrics needed to convert to physical screen coordinates for SendInput.
_JS_ELEMENT_POINT = "(sel) => {" + _JS_HELPERS + r"""
  const el = document.querySelector(sel);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return null;
  return {
    x: r.left + r.width * 0.5, y: r.top + r.height * 0.5,
    sx: window.screenX, sy: window.screenY,
    ow: window.outerWidth, oh: window.outerHeight,
    iw: window.innerWidth, ih: window.innerHeight,
    dpr: window.devicePixelRatio || 1, w: r.width, h: r.height,
  };
}"""

_JS_VISIBILITY = "() => document.visibilityState"


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable)
# ---------------------------------------------------------------------------


def find_browser(preference: str = "auto") -> tuple[str, str] | None:
    """Return ``(executable_path, browser_name)`` for an installed Chromium browser.

    ``preference`` is ``auto``, ``chrome``, ``edge`` or ``brave`` (case-insensitive).
    Returns ``None`` when nothing suitable is installed.
    """
    pref = (preference or "auto").strip().lower()
    if pref in ("", "auto", "default"):
        order = ["chrome", "edge", "brave"]
    elif pref in BROWSER_PATHS:
        order = [pref]
    else:
        return None
    fmt_env = _env_paths()
    for name in order:
        for template in BROWSER_PATHS[name]:
            try:
                raw = template.format(**fmt_env)
            except KeyError:
                continue
            p = Path(raw)
            if p.is_file():
                return str(p), name
    return None


def _env_paths() -> dict[str, str]:
    """Case-insensitive environment lookup for path templates (Windows stores keys upper-case)."""
    fmt_env = {k.lower(): v for k, v in os.environ.items()}
    fmt_env.setdefault("programfiles", r"C:\Program Files")
    fmt_env.setdefault("programfiles(x86)", r"C:\Program Files (x86)")
    fmt_env.setdefault("localappdata", str(Path.home() / "AppData" / "Local"))
    return fmt_env


def find_default_user_data_dir(browser: str) -> Path | None:
    """Return the normal user-data dir of ``browser`` when it has a ``Default`` profile."""
    template = DEFAULT_USER_DATA_DIRS.get((browser or "").strip().lower())
    if not template:
        return None
    try:
        raw = template.format(**_env_paths())
    except KeyError:
        return None
    p = Path(raw)
    return p if (p / "Default").is_dir() else None


def import_real_profile(user_data_dir: Path, profile_dir: Path) -> list[str]:
    """Copy the user's normal browser profile (``Default`` + ``Local State``) into ``profile_dir``.

    ``Local State`` is needed to decrypt the copied cookies/passwords (DPAPI, same Windows
    user), so copying it together with ``Default`` keeps the user signed in everywhere.
    Returns a list of copy errors (empty when every file was copied).
    """
    src_default = user_data_dir / "Default"
    if not src_default.is_dir():
        raise FileNotFoundError(f"no Default profile in {user_data_dir}")
    errors: list[str] = []
    profile_dir.mkdir(parents=True, exist_ok=True)
    for child in list(profile_dir.iterdir()):
        try:
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        except OSError as exc:
            errors.append(f"could not clear old {child.name}: {exc}")
    state = user_data_dir / "Local State"
    if state.is_file():
        try:
            shutil.copy2(state, profile_dir / "Local State")
        except OSError as exc:
            errors.append(f"Local State: {exc}")
    dst_default = profile_dir / "Default"
    for root, dirs, files in os.walk(src_default):
        rel = Path(root).relative_to(src_default)
        if rel == Path("."):
            dirs[:] = [d for d in dirs if d not in _PROFILE_SKIP_DIRS]
        else:
            dirs[:] = [d for d in dirs if d not in _NESTED_CACHE_DIRS]
        target_dir = dst_default / rel
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
            dirs[:] = []
            continue
        for fname in files:
            try:
                shutil.copy2(Path(root) / fname, target_dir / fname)
            except OSError as exc:
                errors.append(f"{rel / fname}: {exc}")
    (profile_dir / _PROFILE_MARKER).write_text(
        json.dumps({"source": str(user_data_dir), "imported_at": time.strftime("%Y-%m-%d %H:%M:%S")}),
        encoding="utf-8",
    )
    return errors


def profile_imported(profile_dir: Path) -> bool:
    """True when the agent profile was already copied from the user's normal browser profile."""
    return (profile_dir / _PROFILE_MARKER).is_file()


def resolve_profile_dir(cfg: Config, browser: str) -> tuple[Path, bool]:
    """Return ``(agent_profile_dir, will_copy_normal_profile)`` for the given browser.

    The browser is always launched with ``--user-data-dir=<agent profile>`` (Chrome 136+
    ignores ``--remote-debugging-port`` on its default user-data directory).  By default
    (``deepseek_use_real_profile=True``) the agent profile is filled once by copying the
    user's normal ``Default`` profile + ``Local State`` (cookies, logins, extensions).
    """
    profile = cfg.profiles_dir / profile_dir_name(browser)
    copies = bool(getattr(cfg, "deepseek_use_real_profile", True)) and find_default_user_data_dir(browser) is not None
    return profile, copies


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_for_port(host: str, port: int, timeout: float = 25.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, int(port)), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def endpoint_url(host: str, port: int) -> str:
    """Build the loopback DevTools endpoint without a hard-coded URL literal."""
    return "http://" + f"{host}:{int(port)}"


def css_to_screen(point: dict[str, Any]) -> tuple[int, int]:
    """Convert a viewport CSS-pixel point + window metrics to physical screen pixels."""
    dpr = float(point.get("dpr") or 1.0)
    sx = float(point.get("sx") or 0.0)
    sy = float(point.get("sy") or 0.0)
    ow = float(point.get("ow") or 0.0)
    oh = float(point.get("oh") or 0.0)
    iw = float(point.get("iw") or 0.0)
    ih = float(point.get("ih") or 0.0)
    x = sx + (ow - iw) / 2.0 + float(point.get("x") or 0.0)
    y = sy + (oh - ih) + float(point.get("y") or 0.0)
    return int(round(x * dpr)), int(round(y * dpr))


def profile_dir_name(browser: str) -> str:
    return f"deepseek-{browser}"


# ---------------------------------------------------------------------------
# Brain
# ---------------------------------------------------------------------------


class RealBrowserBrain(DeepSeekBrowser):
    """DeepSeek web chat in a real installed browser, controlled with the real mouse/keyboard."""

    def __init__(
        self,
        cfg: Config,
        *,
        browser: str = "auto",
        notify: Any = None,
        log_: logging.Logger | None = None,
        target: Any = None,
    ):
        super().__init__(cfg, notify=notify, log_=log_)
        self.browser_choice = browser
        self._target = target
        self._browser: Any = None  # Playwright Browser over CDP (sensor only)
        self._own_pw: Any = None
        self._proc: subprocess.Popen | None = None
        self._port: int | None = None
        self._hwnd: int | None = None
        self._browser_name: str = "chrome"
        self._profile_dir: Path | None = None
        self._using_real_profile: bool = False
        self._active_page: Any = None
        self._input: Any = None

    # ------------------------------------------------------------------ browser lifecycle
    def _run_powershell(self, script: str, timeout: float = 20.0) -> str:
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=timeout, creationflags=_CREATE_NO_WINDOW,
            )
            return res.stdout or ""
        except Exception as exc:  # noqa: BLE001
            self.log.debug("powershell helper failed: %s", exc)
            return ""

    def _stop_profile_browsers(self) -> None:
        """Stop stale agent-launched browsers using our profile (never the user's normal windows).

        Only processes whose command line has our dedicated agent profile directory are
        stopped, so a normally opened Chrome/Edge/Brave window (including the user's real
        profile) is never touched.
        """
        if self._profile_dir is None:
            return
        exe = _APP_EXE.get(self._browser_name, self._browser_name)
        needle = str(self._profile_dir).replace("'", "''")
        script = (
            f"$procs = Get-CimInstance Win32_Process -Filter \"Name='{exe}.exe'\" | Where-Object {{ "
            f"$_.CommandLine -and $_.CommandLine -like '*{needle}*' }}; "
            "foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        self._run_powershell(script, timeout=20.0)

    def _normal_browser_running(self) -> bool:
        """True when the user's normal (default-profile) browser of this kind is open."""
        exe = _APP_EXE.get(self._browser_name, self._browser_name)
        script = (
            f"$p = Get-CimInstance Win32_Process -Filter \"Name='{exe}.exe'\" | Where-Object {{ "
            "$_.CommandLine -and $_.CommandLine -notmatch '--user-data-dir' -and $_.CommandLine -notmatch '--type=' }; "
            "Write-Output @($p).Count"
        )
        out = self._run_powershell(script, timeout=15.0)
        nums = [int(t) for t in out.split() if t.isdigit()]
        return bool(nums and nums[-1] > 0)

    def _prepare_profile(self) -> None:
        """Make the dedicated agent profile contain the user's normal browser logins.

        The browser is launched with ``--user-data-dir=<agent profile>`` (newer Chrome refuses
        remote debugging on the default directory), so the normal profile's cookies, logins and
        extensions are copied into it once.  Set ``CUA_DEEPSEEK_REAL_PROFILE=0`` for a clean profile.
        """
        if self._profile_dir is None:
            return
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        if not getattr(self.cfg, "deepseek_use_real_profile", True):
            self._using_real_profile = False
            return
        if profile_imported(self._profile_dir):
            self._using_real_profile = True
            return
        name = self._browser_name
        cap = name.capitalize()
        src = find_default_user_data_dir(name)
        if src is None:
            self._using_real_profile = False
            self.notify(
                f"[INFO] No normal {cap} profile was found to copy; using a clean agent profile. "
                "Sign in once with --setup."
            )
            return
        if self._normal_browser_running():
            raise DeepSeekError(
                f"Your normal {cap} browser is open. Close all {cap} windows (the agent copies your normal "
                "profile's cookies and logins into its own profile so DeepSeek is already signed in), "
                "then run the command again."
            )
        self.notify(
            f"[INFO] Copying your normal {cap} profile (logins, cookies, extensions) into the agent profile "
            "(takes a few seconds)..."
        )
        errors = import_real_profile(src, self._profile_dir)
        cookies = self._profile_dir / "Default" / "Network" / "Cookies"
        if not cookies.is_file():
            detail = "; ".join(errors[:2]) or "Cookies file missing"
            raise DeepSeekError(
                f"Could not copy your normal {cap} cookies ({detail}). Close all {cap} windows and run again."
            )
        if errors:
            self.log.warning(
                "Profile copy finished with %d skipped/locked file(s): %s", len(errors), "; ".join(errors[:5])
            )
        self._using_real_profile = True
        self.notify(
            f"[OK] Using your normal {cap} logins in the agent browser (profile: profiles/{self._profile_dir.name})."
        )

    async def _launch(self, playwright: Any = None) -> None:
        if self._browser is not None:
            return
        if not IS_WINDOWS:
            raise DeepSeekError("the real-browser brain is only available on Windows")
        found = find_browser(self.browser_choice)
        if not found:
            raise DeepSeekError(
                "no real Chromium browser (Chrome, Edge or Brave) was found for the real-browser brain"
            )
        exe, name = found
        self._browser_name = name
        self._profile_dir, _ = resolve_profile_dir(self.cfg, name)

        if self._input is None:
            from ..automation.windows_desktop import WindowsDesktopTarget

            self._input = WindowsDesktopTarget(self.cfg)
            await self._input.start()

        if playwright is None:
            from playwright.async_api import async_playwright

            self._own_pw = await async_playwright().start()
            playwright = self._own_pw

        await asyncio.to_thread(self._stop_profile_browsers)
        await asyncio.to_thread(self._prepare_profile)
        port = free_port()
        self._port = port
        args = [
            exe,
            f"--remote-debugging-port={int(port)}",
            f"--user-data-dir={self._profile_dir}",
            "--profile-directory=Default",
            "--start-maximized",
            "--no-first-run",
            "--no-default-browser-check",
            "--hide-crash-restore-bubble",
            "--disable-features=Translate,msEdgeTranslate",
            "--new-window",
            self.cfg.deepseek_url,
        ]
        self._proc = subprocess.Popen(args)  # noqa: S603 - fixed local executable

        up = await asyncio.to_thread(wait_for_port, "127.0.0.1", port, 30.0)
        if not up:
            # Do not leave a half-started browser behind to block the next run.
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(self._proc.pid), "/T", "/F"],
                    capture_output=True, timeout=10, creationflags=_CREATE_NO_WINDOW,
                )
            except Exception:  # noqa: BLE001
                pass
            self._proc = None
            raise DeepSeekError(f"{name} did not expose its local DevTools port in time")
        try:
            self._browser = await playwright.chromium.connect_over_cdp(endpoint_url("127.0.0.1", port))
        except Exception as exc:  # noqa: BLE001
            raise DeepSeekError(f"could not attach the read-only sensor to {name}: {exc}") from exc

        for _ in range(40):
            self._hwnd = self._find_browser_hwnd()
            if self._hwnd:
                break
            await asyncio.sleep(0.25)
        self._register_chat_window()
        if self._using_real_profile:
            self.notify(
                f"[INFO] DeepSeek is opening in real {name.capitalize()} with your normal logins "
                f"(profile: profiles/{self._profile_dir.name}); the agent drives it with the real mouse and keyboard."
            )
        else:
            self.notify(
                f"[INFO] DeepSeek is opening in a real {name.capitalize()} window "
                f"(clean profile: profiles/{self._profile_dir.name}); the agent drives it with the real mouse and keyboard."
            )

    def _register_chat_window(self) -> None:
        if self._target is None:
            return
        register = getattr(self._target, "register_chat_pid", None)
        if register is None:
            return
        pids: set[int] = set()
        if self._proc is not None:
            pids.add(int(self._proc.pid))
        if self._hwnd and IS_WINDOWS:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(self._hwnd, ctypes.byref(pid))
            if pid.value:
                pids.add(int(pid.value))
        for pid in pids:
            try:
                register(pid)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("could not register chat pid %s: %s", pid, exc)

    async def close(self) -> None:
        hwnd = self._hwnd or self._find_browser_hwnd()
        browser = self._browser
        self._browser = None
        self._active_page = None
        if browser is not None:
            try:
                # For a CDP connection this only detaches the sensor; the window is closed below.
                await asyncio.wait_for(browser.close(), timeout=3.0)
            except Exception:  # noqa: BLE001
                pass
        try:
            if self._own_pw is not None:
                await self._own_pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._own_pw = None
        # Close the real browser window we launched (graceful WM_CLOSE, then terminate our process).
        try:
            if IS_WINDOWS and hwnd and user32.IsWindow(hwnd):
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        except Exception:  # noqa: BLE001
            pass
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                await asyncio.to_thread(proc.wait, 6.0)
            except Exception:  # noqa: BLE001
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True, timeout=10, creationflags=_CREATE_NO_WINDOW,
                    )
                except Exception:  # noqa: BLE001
                    pass
        self._hwnd = None
        self._active_page = None
        self.ctx = None

    # ------------------------------------------------------------------ pages
    def _pages(self) -> list[Any]:
        if self._browser is None:
            return []
        out: list[Any] = []
        try:
            for ctx in self._browser.contexts:
                out.extend(p for p in ctx.pages if not p.is_closed())
        except Exception:  # noqa: BLE001
            return []
        return out

    def _page(self) -> Any:
        if self._browser is None:
            raise DeepSeekError("DeepSeek real browser is not running")
        pages = self._pages()
        if not pages:
            raise DeepSeekError("DeepSeek real browser has no open tab")
        if self._active_page is not None and self._active_page in pages:
            return self._active_page
        host = urlparse(self.cfg.deepseek_url).hostname or ""
        matching = []
        for p in pages:
            try:
                if urlparse(p.url).hostname == host:
                    matching.append(p)
            except Exception:  # noqa: BLE001
                continue
        return matching[-1] if matching else pages[-1]

    async def _visible_page(self) -> Any:
        """The tab that is currently visible in the real browser window, if any."""
        visible: list[Any] = []
        for p in self._pages():
            try:
                vis = await asyncio.wait_for(p.evaluate(_JS_VISIBILITY), timeout=2.0)
            except Exception:  # noqa: BLE001
                continue
            if vis == "visible":
                visible.append(p)
        return visible[-1] if visible else None

    async def _refresh_active_page(self) -> Any:
        pages = self._pages()
        if not pages:
            self._active_page = None
            return None
        host = urlparse(self.cfg.deepseek_url).hostname or ""
        visible: list[Any] = []
        for p in pages:
            try:
                vis = await asyncio.wait_for(p.evaluate(_JS_VISIBILITY), timeout=2.0)
            except Exception:  # noqa: BLE001
                continue
            if vis == "visible":
                visible.append(p)

        def _on_host(p: Any) -> bool:
            try:
                return urlparse(p.url).hostname == host
            except Exception:  # noqa: BLE001
                return False

        pool = visible or pages
        host_match = [p for p in pool if _on_host(p)]
        if host_match:
            self._active_page = host_match[-1]
        elif visible:
            self._active_page = visible[-1]
        else:
            all_host = [p for p in pages if _on_host(p)]
            self._active_page = all_host[-1] if all_host else pages[-1]
        return self._active_page

    async def classify(self) -> dict[str, Any]:
        await self._refresh_active_page()
        return await super().classify()

    # ------------------------------------------------------------------ window management
    def _find_browser_hwnd(self) -> int | None:
        if not IS_WINDOWS or self._browser is None:
            return None
        my_pid = int(self._proc.pid) if self._proc is not None else 0
        want_app = _APP_EXE.get(self._browser_name, "")
        found: list[tuple[int, int, str]] = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd: int, _lparam: int) -> bool:
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                cls_buf = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls_buf, 64)
                if "Chrome_WidgetWin" not in (cls_buf.value or ""):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                if rect.right - rect.left < 200 or rect.bottom - rect.top < 150:
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                found.append((int(hwnd), int(pid.value), buf.value or ""))
            except Exception:  # noqa: BLE001
                pass
            return True

        try:
            user32.EnumWindows(enum_proc(_callback), 0)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("EnumWindows failed: %s", exc)
        if not found:
            return None
        for hwnd, pid, title in found:
            if pid == my_pid and "deepseek" in title.lower():
                return hwnd
        for hwnd, pid, _title in found:
            if pid == my_pid:
                return hwnd
        if want_app:
            for hwnd, pid, title in found:
                if "deepseek" in title.lower():
                    from ..automation.windows_desktop import _process_app_name

                    if _process_app_name(pid).lower() == want_app:
                        return hwnd
        return None

    async def _activate(self) -> None:
        hwnd = self._find_browser_hwnd() or self._hwnd
        if not hwnd or not user32.IsWindow(hwnd):
            self._hwnd = self._find_browser_hwnd()
            hwnd = self._hwnd
        if not hwnd:
            raise DeepSeekError("the DeepSeek browser window is not open (was it closed?)")
        self._hwnd = hwnd
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
            await asyncio.sleep(0.7)
        if user32.GetForegroundWindow() != hwnd:
            _force_foreground(hwnd)
            await asyncio.sleep(0.35)
        if user32.GetForegroundWindow() != hwnd and self._input is not None:
            # Last resort: a real click on the empty part of the tab strip activates the window.
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            cx = int(rect.left + (rect.right - rect.left) * 0.6)
            cy = int(rect.top + 16)
            await self._input.click(cx, cy)
            await asyncio.sleep(0.3)
        if user32.GetForegroundWindow() != hwnd:
            self.log.warning("DeepSeek browser window could not be confirmed as the foreground window")

    async def _minimise_self(self) -> None:
        hwnd = self._hwnd or self._find_browser_hwnd()
        if not hwnd or not user32.IsWindow(hwnd):
            return
        try:
            user32.ShowWindow(hwnd, SW_MINIMIZE)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("could not minimise DeepSeek browser: %s", exc)
        await asyncio.sleep(0.6)

    # ------------------------------------------------------------------ real keyboard navigation
    async def _press(self, key: str) -> None:
        await self._input.press_key(key)

    async def _paste_text(self, text: str) -> None:
        set_clipboard_text(text)
        await asyncio.sleep(0.08)
        await self._press("Control+v")

    async def _type_prompt(self, text: str) -> None:
        """Type text with real key presses (fallback when a paste becomes an attachment card)."""
        if hasattr(self._input, "type_text_fast"):
            await self._input.type_text_fast(text)
        else:  # pragma: no cover - other input backends
            await self._input.type_text(text)

    # DeepSeek's web composer turns one Ctrl+V paste above ~2000 chars into pasted-text
    # attachment cards and leaves the text box empty.  Pasting in balanced chunks (at most
    # 1800 chars each, ~1400 for the ~4200-char system prompt) inserts normal editable text
    # quickly while still using only real Ctrl+V presses.
    _PROMPT_PASTE_CHUNK = 1800

    async def _paste_prompt(self, prompt: str) -> None:
        size = self._PROMPT_PASTE_CHUNK
        if len(prompt) <= size:
            await self._paste_text(prompt)
            return
        # Balance the chunks so the last one is never a tiny tail (a few trailing chars
        # can be dropped by the composer after a very long paste).
        count = (len(prompt) + size - 1) // size
        size = (len(prompt) + count - 1) // count
        expected = 0
        for start in range(0, len(prompt), size):
            part = prompt[start:start + size]
            expected += len(part)
            ok = False
            got = -1
            for _try in range(2):
                await self._paste_text(part)
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.25)
                    cur = await self._input_text()
                    got = len(cur) if cur is not None else -1
                    if got >= expected - 2:
                        ok = True
                        break
                if ok:
                    break
                # The paste was dropped (composer busy); paste the same chunk again only
                # when the text box is still shorter than expected, so no text is duplicated.
                await asyncio.sleep(0.4)
            if not ok:
                raise DeepSeekError(
                    f"pasted prompt chunk {start + 1}-{start + len(part)} did not reach the composer "
                    f"({got} of {expected} chars)"
                )
            await asyncio.sleep(1.0)

    async def _goto_home(self) -> None:
        """Navigate the current tab to the DeepSeek site using the real address bar."""
        if self._browser is None:
            raise DeepSeekError("DeepSeek real browser is not running")
        await self._activate()
        await self._press("Control+l")
        await asyncio.sleep(0.25)
        await self._paste_text(self.cfg.deepseek_url)
        await asyncio.sleep(0.25)
        await self._press("Enter")
        self._nav_error = None
        await asyncio.sleep(1.5)
        await self._refresh_active_page()

    async def _open_new_tab_home(self) -> None:
        """Open a fresh tab via Ctrl+T / Ctrl+L and wait until the DeepSeek page is visible there."""
        await self._activate()
        await self._press("Control+t")
        await asyncio.sleep(0.8)
        await self._press("Control+l")
        await asyncio.sleep(0.25)
        await self._paste_text(self.cfg.deepseek_url)
        await asyncio.sleep(0.25)
        await self._press("Enter")
        host = urlparse(self.cfg.deepseek_url).hostname or ""
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.8)
            page = await self._visible_page()
            if page is None:
                continue
            try:
                if urlparse(page.url).hostname != host:
                    continue
                await asyncio.wait_for(page.wait_for_load_state("domcontentloaded"), timeout=5.0)
            except Exception:  # noqa: BLE001
                continue
            self._active_page = page
            await asyncio.sleep(1.2)
            return
        raise DeepSeekError("the new real-browser tab did not reach the DeepSeek website")

    async def _focus_composer(self) -> None:
        """Put the real cursor on DeepSeek's message box and click it."""
        if not await self._mark_input():
            await asyncio.sleep(0.5)
            if not await self._mark_input():
                raise DeepSeekError("DeepSeek's message box was not found on the page")
        point = await self._page().evaluate(_JS_ELEMENT_POINT, '[data-cua-input="1"]')
        if not point:
            raise DeepSeekError("could not measure DeepSeek's message box position")
        x, y = css_to_screen(point)
        await self._input.click(x, y)
        await asyncio.sleep(0.15)

    async def _real_click_selector(self, selector: str) -> bool:
        point = await self._page().evaluate(_JS_ELEMENT_POINT, selector)
        if not point:
            return False
        x, y = css_to_screen(point)
        await self._input.click(x, y)
        return True

    # ------------------------------------------------------------------ chat flow
    async def start(self, playwright: Any = None) -> None:
        await self._launch(playwright)
        await self.wait_until_ready()
        await self.start_session()

    async def new_chat(self) -> None:
        await self._refresh_active_page()
        info = await self.classify()
        host = urlparse(self.cfg.deepseek_url).hostname or ""
        on_host = False
        try:
            on_host = urlparse(str(info.get("url") or "")).hostname == host
        except Exception:  # noqa: BLE001
            on_host = False
        if not on_host or int(info.get("messages", 0) or 0) > 0:
            await self._open_new_tab_home()
            await self.wait_until_ready()
        await self._mark_input()
        self._system_sent = False

    async def send(self, prompt: str, screenshot_path: str | None = None, *, timeout: float | None = None) -> str:
        if self._browser is None:
            await self._launch()
        if not await self._mark_input():
            await self._goto_home()
            await self.wait_until_ready()
            if not await self._mark_input():
                raise DeepSeekError("DeepSeek's message box could not be located after navigating to the site")

        pre = await self._responses()
        self.last_turn_prompt = prompt
        try:
            await self._activate()
            await self._focus_composer()
            if screenshot_path:
                await self._attach_image(Path(screenshot_path))
            await self._fill_prompt(prompt)
            await self._submit(prompt)
            reply = await self._wait_for_response(
                prompt, pre_count=len(pre), pre_last=pre[-1] if pre else "", timeout=timeout
            )
        finally:
            await self._minimise_self()
        return reply

    async def _attach_image(self, path: Path) -> None:
        """Paste the screenshot into DeepSeek's composer with a real Ctrl+V."""
        if not path.is_file():
            raise DeepSeekUploadError(f"screenshot file does not exist: {path}")
        before = await self._attachment_score()
        try:
            set_clipboard_image(path.read_bytes())
        except Exception as exc:  # noqa: BLE001
            raise DeepSeekUploadError(f"could not put the screenshot on the Windows clipboard: {exc}") from exc
        await self._press("Control+v")
        deadline = time.monotonic() + 8.0
        detected = False
        while time.monotonic() < deadline:
            if await self._attachment_score() > before:
                detected = True
                break
            await asyncio.sleep(0.3)
        if detected:
            await asyncio.sleep(0.5)
            self.log.info("Screenshot attached by pasting it from the clipboard (real Ctrl+V)")
            return
        self.log.warning("Real paste produced no visible attachment preview; falling back to the page's file input")
        await super()._attach_image(path)

    async def _fill_prompt(self, prompt: str) -> None:
        probe = " ".join(prompt.split())[:60]
        expected = len(" ".join(prompt.split()))
        last_len = 0
        for attempt in range(1, 4):
            if not await self._mark_input():
                await asyncio.sleep(0.6)
                continue
            await self._focus_composer()
            await asyncio.sleep(0.25)
            try:
                await self._paste_prompt(prompt)
            except Exception as exc:  # noqa: BLE001
                self.log.warning("clipboard paste failed (%s); retrying", str(exc).splitlines()[0])
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                current = await self._input_text()
                norm = " ".join((current or "").split())
                last_len = len(norm)
                if norm and probe in norm and len(norm) >= max(20, int(expected * 0.98)):
                    return
                await asyncio.sleep(0.4)
            self.log.warning(
                "Prompt did not stick in the DeepSeek composer (attempt %d/3, %d of %d chars); retrying",
                attempt, last_len, len(prompt),
            )
            await self._press("Control+a")
            await self._press("Delete")
            await asyncio.sleep(0.6)
        raise DeepSeekError(
            f"prompt text did not appear in DeepSeek's composer after 3 attempts (last: {last_len} chars)"
        )

    async def _submit(self, prompt: str) -> None:
        await self._press("Enter")
        submitted = False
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
            self.log.info("Enter did not submit; clicking DeepSeek's send button with the real mouse")
            try:
                found = await self._page().evaluate(
                    "() => {" + _JS_HELPERS + r"""
                      const input = document.querySelector('[data-cua-input="1"]') || __cuaFindInput();
                      if (!input) return null;
                      document.querySelectorAll('[data-cua-send]').forEach(n => n.removeAttribute('data-cua-send'));
                      const root = input.closest('form') || input.parentElement?.parentElement || input.parentElement || document.body;
                      const cands = [...root.querySelectorAll('button, [role="button"]')].filter(__cuaVis);
                      const labelled = cands.find(el => /send|submit|发送|提交/i.test(((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '') + ' ' + (el.innerText || '')).trim()));
                      const btn = labelled || cands[cands.length - 1];
                      if (!btn) return null;
                      btn.setAttribute('data-cua-send', '1');
                      return true;
                    }"""
                )
                if found:
                    await self._real_click_selector('[data-cua-send="1"]')
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline:
                        await asyncio.sleep(0.25)
                        cur = await self._input_text()
                        snap = await self._safe_snapshot()
                        if (cur is not None and not cur.strip()) or (snap and snap.get("streaming")):
                            submitted = True
                            break
            except Exception as exc:  # noqa: BLE001
                self.log.warning("Send-button click failed: %s", str(exc).splitlines()[0])
        if not submitted:
            raise DeepSeekError("could not submit the prompt to DeepSeek (Enter and send-button both failed)")

    async def recover(self) -> None:
        """Recover after a failed turn: fresh tab (or relaunch), wait for human if needed, new chat."""
        self.log.warning("Recovering DeepSeek real-browser session (fresh tab -> readiness -> new chat)")
        try:
            if self._browser is None or not self._pages():
                raise DeepSeekError("browser closed")
            await self._open_new_tab_home()
        except Exception:  # noqa: BLE001
            await self.close()
            await self._launch()
        await self.wait_until_ready()
        await self.start_session()


# ---------------------------------------------------------------------------
# Win32 helpers
# ---------------------------------------------------------------------------


def _force_foreground(hwnd: int) -> None:
    """Best-effort foreground activation using the AttachThreadInput + topmost trick."""
    if not IS_WINDOWS:
        return
    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    cur_tid = kernel32.GetCurrentThreadId()
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
    try:
        hwnd_topmost = wintypes.HWND(-1)
        hwnd_notopmost = wintypes.HWND(-2)
        flags = 0x0002 | 0x0001 | 0x0040  # SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
        user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, flags)
        user32.SetWindowPos(hwnd, hwnd_notopmost, 0, 0, 0, 0, flags)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_tid, False)


def create_brain(cfg: Config, *, notify: Any = None, target: Any = None) -> DeepSeekBrowser:
    """Return the configured DeepSeek brain.

    On Windows the default is :class:`RealBrowserBrain` (real installed Chrome/Edge/Brave driven by
    the real mouse and keyboard).  Set ``CUA_DEEPSEEK_BROWSER=playwright`` to use the older
    Playwright Firefox brain, or ``chrome`` / ``edge`` / ``brave`` to pick a specific real browser.
    Falls back to the Playwright brain when no real Chromium browser is installed.
    """
    if IS_WINDOWS:
        choice = (getattr(cfg, "deepseek_browser", "auto") or "auto").strip().lower()
        if choice not in ("playwright", "firefox", "off", "0", "false"):
            if find_browser(choice):
                return RealBrowserBrain(cfg, browser=choice, notify=notify, target=target)
            logging.getLogger(__name__).warning(
                "No real Chromium browser found for CUA_DEEPSEEK_BROWSER=%r; falling back to the Playwright Firefox brain",
                choice,
            )
    return DeepSeekBrowser(cfg, notify=notify)


def uses_real_browser(cfg: Config) -> bool:
    if not IS_WINDOWS:
        return False
    choice = (getattr(cfg, "deepseek_browser", "auto") or "auto").strip().lower()
    if choice in ("playwright", "firefox", "off", "0", "false"):
        return False
    return find_browser(choice) is not None
