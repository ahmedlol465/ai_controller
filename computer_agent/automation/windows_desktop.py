"""Windows desktop target: real mouse + keyboard + labelled full-screen screenshots.

Selected with ``--target desktop`` on Windows. It drives the actual desktop
session the user is looking at:

* **Screenshots**: full primary screen via Pillow ``ImageGrab``. Visible
  top-level application windows are outlined and tagged with labels (``L1``,
  ``L2``, ...) and the current pointer position is marked, so the AI (and the
  user) can see which named window/element is where. Label boxes are reported
  in screenshot-pixel coordinates in ``state()["labels"]``.
* **Input**: real OS input via Win32 ``SetCursorPos`` / ``SendInput``: smooth
  visible mouse glides, clicks, drag, wheel scrolling, Unicode typing and key
  shortcuts (including the Windows key, exposed as the ``Meta`` modifier).
* The DeepSeek chat browser window is minimised while capturing so it never
  covers the controlled desktop or leaks into target screenshots.

This module is only usable on Windows; the class raises ``TargetError`` on
other platforms.
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import logging
import os
import sys
import time
from ctypes import wintypes
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageGrab

from ..config import Config
from .errors import TargetError, UnsupportedTargetAction

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:  # pragma: no branch - platform specific
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    try:
        dwmapi = ctypes.windll.dwmapi
    except Exception:  # noqa: BLE001
        dwmapi = None
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
else:  # pragma: no cover - imported on non-Windows only for type checks/tests
    user32 = None
    kernel32 = None
    dwmapi = None

# ---------------------------------------------------------------------------
# Win32 constants
# ---------------------------------------------------------------------------

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_UNICODE = 0x0004

SW_MINIMIZE = 6
SW_RESTORE = 9
SW_SHOW = 5

TH32CS_SNAPPROCESS = 0x00000002

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14

# Normalised key names (see models.action.normalize_key) -> virtual-key codes.
VK_CODES: dict[str, int] = {
    "Enter": 0x0D, "Escape": 0x1B, "Tab": 0x09, "Backspace": 0x08, "Delete": 0x2E,
    "Space": 0x20, "Home": 0x24, "End": 0x23, "PageUp": 0x21, "PageDown": 0x22,
    "ArrowUp": 0x26, "ArrowDown": 0x28, "ArrowLeft": 0x25, "ArrowRight": 0x27,
    "Insert": 0x2D, "CapsLock": 0x14, "PrintScreen": 0x2C,
    "Control": 0x11, "Alt": 0x12, "Shift": 0x10, "Meta": 0x5B,
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
}
_EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable without touching the real desktop)
# ---------------------------------------------------------------------------


def parse_shortcut(key: str) -> tuple[list[int], int, bool]:
    """Split a normalised shortcut such as ``"Control+a"`` into VK presses.

    Returns ``(modifier_vks, last_vk, last_extended)``. For single printable
    characters the key is resolved with ``VkKeyScanW``; shifted symbols are
    handled by the caller via ``needs_shift`` returned as part of the VK map.
    """
    parts = [p for p in str(key).split("+") if p]
    if not parts:
        raise TargetError("empty key")
    *mods, last = parts
    mod_vks = [VK_CODES[m] for m in mods if m in VK_CODES]
    last_vk = VK_CODES.get(last)
    if last_vk is None:
        if len(last) == 1:
            last_vk = _char_vk(last)
        else:
            raise TargetError(f"unsupported key {key!r} for the Windows desktop target")
    return mod_vks, last_vk, last_vk in _EXTENDED_VKS


def _char_vk(ch: str) -> int:
    if ch.isalpha():
        return ord(ch.upper())
    if ch.isdigit():
        return ord(ch)
    if IS_WINDOWS:
        res = user32.VkKeyScanW(ord(ch))
        if res != -1 and res != 0xFFFF:
            return res & 0xFF
    raise TargetError(f"unsupported key character {ch!r}")


def _char_needs_shift(ch: str) -> bool:
    if ch.isalpha():
        return ch.isupper()
    if IS_WINDOWS:
        res = user32.VkKeyScanW(ord(ch))
        if res not in (-1, 0xFFFF):
            return bool((res >> 8) & 1)
    return False


def wheel_deltas(direction: str, amount: int, *, notch_px: int = 100) -> list[tuple[int, int]]:
    """Convert a scroll request (pixels) into individual wheel events.

    Returns a list of ``(flags, mouse_data)`` pairs. Positive wheel data means
    "up" / "right"; one notch is 120 units and roughly ``notch_px`` pixels.
    """
    notches = max(1, min(30, int(round(max(1, amount) / float(notch_px)))))
    step = 120
    out: list[tuple[int, int]] = []
    for _ in range(notches):
        if direction == "up":
            out.append((MOUSEEVENTF_WHEEL, step))
        elif direction == "down":
            out.append((MOUSEEVENTF_WHEEL, -step))
        elif direction == "right":
            out.append((MOUSEEVENTF_HWHEEL, step))
        elif direction == "left":
            out.append((MOUSEEVENTF_HWHEEL, -step))
        else:
            raise TargetError(f"unsupported scroll direction {direction!r}")
    return out


def _enable_dpi_awareness() -> None:
    if not IS_WINDOWS:
        return
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001
            pass


def _cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _screen_size() -> tuple[int, int]:
    return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


def _process_app_name(pid: int) -> str:
    """Friendly application name for a PID (executable basename, e.g. ``Telegram``)."""
    if not IS_WINDOWS or pid <= 0:
        return ""
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            base = os.path.basename(buf.value)
            if base.lower().endswith(".exe"):
                base = base[:-4]
            low = base.lower()
            if low == "applicationframehost":
                return ""
            if low == "windowsterminal":
                return "Terminal"
            return base
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            pass
    return ""


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


# Processes that mark the edge of "our own" process chain (desktop shell / system).
_CHAIN_STOP_NAMES = {
    "explorer.exe", "winlogon.exe", "userinit.exe", "services.exe", "svchost.exe",
    "lsass.exe", "smss.exe", "csrss.exe", "system", "system idle process",
}


def _ancestor_pids() -> set[int]:
    """PIDs of this agent process and its parents, stopping before the desktop shell."""
    if not IS_WINDOWS:
        return set()
    try:
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    except Exception:  # noqa: BLE001
        return set()
    if not snap or int(snap) in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return set()
    parents: dict[int, int] = {}
    names: dict[int, str] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            parents[pid] = int(entry.th32ParentProcessID)
            names[pid] = entry.szExeFile or ""
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            kernel32.CloseHandle(snap)
        except Exception:  # noqa: BLE001
            pass
    out: set[int] = set()
    pid = os.getpid()
    for _ in range(32):
        if pid <= 0 or pid == 4:
            break
        exe = (names.get(pid) or "").lower()
        if exe in _CHAIN_STOP_NAMES:
            break
        out.add(pid)
        nxt = parents.get(pid, 0)
        if nxt == pid or nxt in out:
            break
        pid = nxt
    return out


def _load_font(size: int = 14) -> Any:
    for name in ("segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(f"C:/Windows/Fonts/{name}", size)
        except Exception:  # noqa: BLE001
            continue
    try:
        return ImageFont.load_default()
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Target
# ---------------------------------------------------------------------------


class WindowsDesktopTarget:
    kind = "desktop"

    def __init__(self, cfg: Config, *, log_: logging.Logger | None = None):
        if not IS_WINDOWS:
            raise TargetError("WindowsDesktopTarget is only available on Windows; use the browser target instead")
        self.cfg = cfg
        self.log = log_ or log
        self._last_labels: list[dict[str, Any]] = []
        self._last_capture_size: tuple[int, int] = tuple(cfg.target_viewport)  # type: ignore[assignment]
        self._minimized_chat: set[int] = set()
        self._cursor_marker: tuple[int, int] | None = None
        self._glide_ms = int(os.environ.get("CUA_MOUSE_GLIDE_MS", "550"))
        self._label_windows_on = os.environ.get("CUA_DESKTOP_LABELS", "1") != "0"
        self._font = _load_font(14)
        self._chat_pids: set[int] = set()
        self._chat_pids_checked = False
        self._app_names: dict[int, str] = {}
        self._host_hwnds: list[int] = []
        self._host_discovered = False
        self._hosts_minimised = False

    # ------------------------------------------------------------------ lifecycle
    async def start(self, playwright: Any = None) -> None:  # noqa: ARG002
        _enable_dpi_awareness()
        w, h = _screen_size()
        if w <= 0 or h <= 0:
            raise TargetError("no usable primary screen detected for the desktop target")
        self.log.info("Windows desktop target ready (%dx%d physical pixels)", w, h)

    async def close(self) -> None:
        self.restore_host_windows()

    async def ensure_started(self, playwright: Any = None) -> None:  # noqa: ARG002
        _enable_dpi_awareness()
        return None

    # ------------------------------------------------------------------ housekeeping windows
    def register_chat_pid(self, pid: int) -> None:
        """Tell the target which process belongs to the agent's DeepSeek browser window."""
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return
        if pid > 0:
            self._chat_pids.add(pid)
            self._chat_pids_checked = True

    def _discover_host_hwnds(self) -> list[int]:
        """Visible windows of the shell/terminal that is running this agent (e.g. Windows Terminal)."""
        if not IS_WINDOWS:
            return []
        pids = _ancestor_pids()
        if not pids:
            return []
        out: list[int] = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd: int, _lparam: int) -> bool:
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if int(pid.value) not in pids:
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if not (buf.value or "").strip():
                    return True
                if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
                    return True
                out.append(int(hwnd))
            except Exception:  # noqa: BLE001
                pass
            return True

        try:
            user32.EnumWindows(enum_proc(_callback), 0)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("host window enumeration failed: %s", exc)
        return out

    def _minimise_host_windows(self) -> bool:
        """Minimise the terminal running this agent so it never covers the task workspace."""
        if not IS_WINDOWS:
            return False
        if not self._host_discovered:
            self._host_hwnds = self._discover_host_hwnds()
            self._host_discovered = True
        changed = False
        for hwnd in list(self._host_hwnds):
            try:
                if user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_MINIMIZE)
                    self._hosts_minimised = True
                    changed = True
            except Exception:  # noqa: BLE001
                pass
        return changed

    def restore_host_windows(self) -> None:
        """Bring the agent's terminal window back (task finished or runtime closing)."""
        if not IS_WINDOWS or not self._hosts_minimised:
            return
        self._hosts_minimised = False
        last = 0
        for hwnd in list(self._host_hwnds):
            try:
                if not user32.IsWindow(hwnd):
                    continue
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                else:
                    user32.ShowWindow(hwnd, SW_SHOW)
                last = hwnd
            except Exception:  # noqa: BLE001
                pass
        if last:
            try:
                user32.SetForegroundWindow(last)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ window enumeration / labels
    def _discover_chat_pids(self) -> set[int]:
        """PIDs of the Playwright Firefox instance started with the ``profiles\\deepseek`` profile."""
        if self._chat_pids_checked:
            return self._chat_pids
        try:
            import subprocess

            script = (
                "Get-CimInstance Win32_Process -Filter \"Name='firefox.exe'\" | "
                "Where-Object { $_.CommandLine -match 'profiles\\\\deepseek' } | "
                "ForEach-Object { $_.ProcessId }"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._chat_pids = {int(tok) for tok in res.stdout.split() if tok.strip().isdigit()}
            if self._chat_pids:
                self._chat_pids_checked = True  # keep retrying on later captures until the brain is up
        except Exception as exc:  # noqa: BLE001
            self.log.debug("chat window discovery failed: %s", exc)
        return self._chat_pids

    def _is_chat_window(self, pid: int, title: str) -> bool:
        if pid and pid in self._chat_pids:
            return True
        return "deepseek" in (title or "").lower()

    def _minimize_chat_window(self) -> bool:
        """Minimise the agent's DeepSeek browser window so it never covers the desktop."""
        self._discover_chat_pids()
        changed = False
        try:
            wins = self._enumerate_windows(include_chat=True)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("window enumeration failed: %s", exc)
            return False
        for w in wins:
            if w["hwnd"] in self._minimized_chat:
                continue
            if self._is_chat_window(w.get("pid", 0), w.get("title") or ""):
                try:
                    user32.ShowWindow(w["hwnd"], SW_MINIMIZE)
                    self._minimized_chat.add(w["hwnd"])
                    changed = True
                except Exception:  # noqa: BLE001
                    pass
        return changed

    def _enumerate_windows(self, *, include_chat: bool = False) -> list[dict[str, Any]]:
        """Visible top-level application windows in z-order (topmost first)."""
        if not IS_WINDOWS:
            return []
        sw, sh = _screen_size()
        my_pid = os.getpid()
        out: list[dict[str, Any]] = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd: int, _lparam: int) -> bool:
            try:
                if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = (buf.value or "").strip()
                if not title:
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == my_pid:
                    return True
                if not include_chat and self._is_chat_window(int(pid.value), title):
                    return True
                exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                if exstyle & WS_EX_TOOLWINDOW:
                    return True
                if dwmapi is not None:
                    cloaked = wintypes.DWORD(0)
                    try:
                        if dwmapi.DwmGetWindowAttribute(
                            wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
                        ) == 0 and cloaked.value:
                            return True
                    except Exception:  # noqa: BLE001
                        pass
                rect = wintypes.RECT()
                got = False
                if dwmapi is not None:
                    try:
                        got = dwmapi.DwmGetWindowAttribute(
                            wintypes.HWND(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
                        ) == 0
                    except Exception:  # noqa: BLE001
                        got = False
                if not got:
                    got = bool(user32.GetWindowRect(hwnd, ctypes.byref(rect)))
                if not got:
                    return True
                x1, y1 = max(0, int(rect.left)), max(0, int(rect.top))
                # Keep boxes inside the clickable pixel range (0..w-1, 0..h-1).
                x2, y2 = min(sw - 1, max(0, int(rect.right) - 1)), min(sh - 1, max(0, int(rect.bottom) - 1))
                if x2 - x1 < 60 or y2 - y1 < 40:
                    return True
                app = self._app_names.get(int(pid.value), "")
                if not app:
                    app = _process_app_name(int(pid.value))
                    self._app_names[int(pid.value)] = app
                out.append({
                    "hwnd": int(hwnd), "title": title, "app": app,
                    "rect": (x1, y1, x2, y2), "pid": int(pid.value),
                })
            except Exception:  # noqa: BLE001
                pass
            return True

        try:
            user32.EnumWindows(enum_proc(_callback), 0)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("EnumWindows failed: %s", exc)
        return out

    def _foreground_title(self) -> str | None:
        try:
            hwnd = user32.GetForegroundWindow()
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return None
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value or None
        except Exception:  # noqa: BLE001
            return None

    def _annotate(self, img: Image.Image, wins: list[dict[str, Any]], cursor: tuple[int, int]) -> tuple[Image.Image, list[dict[str, Any]]]:
        """Draw labelled window boxes + pointer marker; return image and labels (full-res coords)."""
        base = img.convert("RGB")
        overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        labels: list[dict[str, Any]] = []
        palette = [
            (0, 200, 255), (80, 220, 120), (255, 190, 60), (255, 110, 160),
            (170, 140, 255), (0, 230, 200), (255, 130, 90), (160, 220, 80),
        ]
        max_labels = 10
        if self._label_windows_on:
            for i, w in enumerate(wins[:max_labels]):
                x1, y1, x2, y2 = w["rect"]
                label_id = f"L{i + 1}"
                name = w["title"]
                app = (w.get("app") or "").strip()
                display = f"{app}: {name}" if app and app.lower() not in name.lower() else name
                short = display if len(display) <= 42 else display[:39] + "..."
                color = palette[i % len(palette)]
                draw.rectangle([x1, y1, x2, y2], outline=color + (235,), width=2)
                tag = f"{label_id} {short}"
                try:
                    tb = draw.textbbox((0, 0), tag, font=self._font)
                    tw, th = tb[2] - tb[0], tb[3] - tb[1]
                except Exception:  # noqa: BLE001
                    tw, th = 8 * len(tag), 14
                pad = 4
                tag_w, tag_h = tw + pad * 2, th + pad * 2
                tx = x1 + 2
                ty = y1 + 2 if y1 < tag_h + 2 else y1 - tag_h - 2
                ty = max(0, ty)
                draw.rectangle([tx, ty, tx + tag_w, ty + tag_h], fill=color + (225,))
                draw.text((tx + pad, ty + pad - 1), tag, fill=(10, 15, 20, 255), font=self._font)
                labels.append({
                    "id": label_id, "kind": "window", "name": name, "app": app,
                    "box": [int(x1), int(y1), int(x2), int(y2)],
                })
        # Pointer marker (ImageGrab does not include the cursor).
        cx, cy = cursor
        r = 11
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(255, 235, 60, 255), width=2)
        draw.line([cx - r - 5, cy, cx - r + 4, cy], fill=(255, 235, 60, 255), width=2)
        draw.line([cx + r - 4, cy, cx + r + 5, cy], fill=(255, 235, 60, 255), width=2)
        draw.line([cx, cy - r - 5, cx, cy - r + 4], fill=(255, 235, 60, 255), width=2)
        draw.line([cx, cy + r - 4, cx, cy + r + 5], fill=(255, 235, 60, 255), width=2)
        draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=(255, 80, 60, 255))
        out = Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")
        return out, labels

    def _visible_windows(self, wins: list[dict[str, Any]], *, min_visible: float = 0.18) -> list[dict[str, Any]]:
        """Keep only windows that are actually visible (not fully hidden behind a higher window).

        For partially covered windows the returned rect is the bounding box of the
        visible part, so the drawn label matches what can be seen on the screenshot.
        """
        kept: list[dict[str, Any]] = []
        covers: list[tuple[int, int, int, int]] = []
        for w in wins:
            x1, y1, x2, y2 = w["rect"]
            if x2 - x1 < 4 or y2 - y1 < 4:
                continue
            cols, rows = 7, 7
            step_x = (x2 - x1) / cols
            step_y = (y2 - y1) / rows
            pts = [(x1 + (i + 0.5) * step_x, y1 + (j + 0.5) * step_y) for i in range(cols) for j in range(rows)]
            vis = [
                (px, py) for px, py in pts
                if not any(a <= px <= c and b <= py <= d for (a, b, c, d) in covers)
            ]
            if len(vis) / float(len(pts)) < min_visible:
                continue
            if len(vis) == len(pts):
                rect = (x1, y1, x2, y2)
            else:
                vx1 = max(x1, int(min(p[0] for p in vis) - step_x))
                vy1 = max(y1, int(min(p[1] for p in vis) - step_y))
                vx2 = min(x2, int(max(p[0] for p in vis) + step_x))
                vy2 = min(y2, int(max(p[1] for p in vis) + step_y))
                rect = (vx1, vy1, vx2, vy2)
            item = dict(w)
            item["rect"] = rect
            kept.append(item)
            covers.append((x1, y1, x2, y2))
        return kept

    def _capture(self) -> bytes:
        changed = self._minimize_chat_window()
        if self._minimise_host_windows():
            changed = True
        time.sleep(0.32 if changed else 0.05)
        img = ImageGrab.grab()  # primary monitor, physical pixels (DPI aware)
        full_w, full_h = img.size
        cursor = _cursor_pos()
        wins = self._visible_windows(self._enumerate_windows())
        annotated, labels_full = self._annotate(img, wins, cursor)

        # Screenshot-space scaling (prepare_png in ScreenshotStore must not need to resize again).
        max_dim = int(self.cfg.max_screenshot_dim or 0)
        scale = 1.0
        if max_dim and max(full_w, full_h) > max_dim:
            scale = max_dim / float(max(full_w, full_h))

        def _sc(v: int) -> int:
            return int(round(v * scale))

        labels = [
            {
                "id": lb["id"], "kind": lb["kind"], "name": lb["name"], "app": lb.get("app", ""),
                "box": [_sc(lb["box"][0]), _sc(lb["box"][1]), _sc(lb["box"][2]), _sc(lb["box"][3])],
            }
            for lb in labels_full
        ]
        out_img = annotated
        if scale < 1.0:
            new_size = (max(1, int(full_w * scale)), max(1, int(full_h * scale)))
            out_img = annotated.resize(new_size, Image.Resampling.LANCZOS)
            labels = [
                {
                    "id": lb["id"], "kind": lb["kind"], "name": lb["name"], "app": lb.get("app", ""),
                    "box": [
                        max(0, min(new_size[0] - 1, lb["box"][0])),
                        max(0, min(new_size[1] - 1, lb["box"][1])),
                        max(0, min(new_size[0] - 1, lb["box"][2])),
                        max(0, min(new_size[1] - 1, lb["box"][3])),
                    ],
                }
                for lb in labels
            ]
        self._last_labels = labels
        self._last_capture_size = out_img.size
        self._cursor_marker = (_sc(cursor[0]), _sc(cursor[1]))
        buf = io.BytesIO()
        out_img.save(buf, format="PNG", optimize=False, compress_level=6)
        return buf.getvalue()

    # ------------------------------------------------------------------ capture / state
    async def screenshot_png(self) -> bytes:
        try:
            return await asyncio.to_thread(self._capture)
        except Exception as exc:  # noqa: BLE001
            raise TargetError(f"desktop screenshot failed: {exc}") from exc

    async def viewport_size(self) -> tuple[int, int]:
        return _screen_size()

    async def state(self) -> dict[str, Any]:
        return {
            "url": None,
            "title": self._foreground_title(),
            "tabs": 1,
            "dialog": None,
            "popup": None,
            "labels": [dict(lb) for lb in self._last_labels],
            "screen": dict(zip(("width", "height"), _screen_size())),
            "cursor": self._cursor_marker,
        }

    async def probe_point(self, x: int, y: int) -> dict[str, Any] | None:  # noqa: ARG002
        return None

    async def probe_focused(self) -> dict[str, Any] | None:
        return None

    # ------------------------------------------------------------------ raw input
    @staticmethod
    def _send_mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
        inp = _INPUT(type=INPUT_MOUSE, u=_INPUTUNION(
            mi=_MOUSEINPUT(int(dx), int(dy), ctypes.c_uint(data).value, flags, 0, 0)
        ))
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))

    @staticmethod
    def _send_key_event(vk: int = 0, scan: int = 0, flags: int = 0) -> None:
        if vk and not scan:
            try:
                scan = int(user32.MapVirtualKeyW(vk, 0))
            except Exception:  # noqa: BLE001
                scan = 0
        inp = _INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=_KEYBDINPUT(vk, scan, flags, 0, 0)))
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))

    async def _glide_to(self, x: int, y: int, duration_ms: int | None = None) -> None:
        sw, sh = _screen_size()
        x = max(0, min(sw - 1, int(x)))
        y = max(0, min(sh - 1, int(y)))
        sx, sy = _cursor_pos()
        dist = ((x - sx) ** 2 + (y - sy) ** 2) ** 0.5
        if dist < 2:
            user32.SetCursorPos(x, y)
            return
        base = self._glide_ms if duration_ms is None else duration_ms
        duration = max(120, min(1400, int(base * min(1.0, 0.35 + dist / 1200.0))))
        steps = max(10, min(90, int(duration / 15)))
        frame = duration / 1000.0 / steps
        for i in range(1, steps + 1):
            t = i / steps
            e = t * t * (3 - 2 * t)  # ease-in-out
            nx = int(round(sx + (x - sx) * e))
            ny = int(round(sy + (y - sy) * e))
            user32.SetCursorPos(nx, ny)
            await asyncio.sleep(max(0.004, frame))
        user32.SetCursorPos(x, y)

    # ------------------------------------------------------------------ input actions
    async def move(self, x: int, y: int) -> None:
        await self._glide_to(x, y)

    async def click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> None:
        down, up = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
        await self._glide_to(x, y)
        await asyncio.sleep(0.12)
        for _ in range(max(1, min(3, int(clicks or 1)))):
            self._send_mouse(down)
            await asyncio.sleep(0.05)
            self._send_mouse(up)
            await asyncio.sleep(0.09)

    async def drag(self, fx: int, fy: int, tx: int, ty: int) -> None:
        await self._glide_to(fx, fy)
        await asyncio.sleep(0.12)
        self._send_mouse(MOUSEEVENTF_LEFTDOWN)
        await asyncio.sleep(0.1)
        await self._glide_to(tx, ty, duration_ms=max(500, self._glide_ms))
        await asyncio.sleep(0.1)
        self._send_mouse(MOUSEEVENTF_LEFTUP)

    async def scroll(self, direction: str, amount: int) -> None:
        for flags, data in wheel_deltas(direction, int(amount or 400)):
            self._send_mouse(flags, data=data)
            await asyncio.sleep(0.035)

    async def type_text(self, text: str) -> None:
        for ch in str(text):
            if ch == "\n":
                self._send_key_event(0x0D)
                await asyncio.sleep(0.01)
                self._send_key_event(0x0D, flags=KEYEVENTF_KEYUP)
            elif ch == "\t":
                self._send_key_event(0x09)
                await asyncio.sleep(0.01)
                self._send_key_event(0x09, flags=KEYEVENTF_KEYUP)
            elif ch == "\r":
                continue
            else:
                data = ch.encode("utf-16-le")
                for i in range(0, len(data), 2):
                    scan = int.from_bytes(data[i:i + 2], "little")
                    self._send_key_event(scan=scan, flags=KEYEVENTF_UNICODE)
                    self._send_key_event(scan=scan, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
            await asyncio.sleep(0.03)

    @staticmethod
    def _key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> _INPUT:
        if vk and not scan:
            try:
                scan = int(user32.MapVirtualKeyW(vk, 0))
            except Exception:  # noqa: BLE001
                scan = 0
        return _INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=_KEYBDINPUT(vk, scan, flags, 0, 0)))

    async def type_text_fast(self, text: str, *, events_per_batch: int = 48, pause: float = 0.006) -> None:
        """Type a long text quickly with real Unicode key events (one SendInput call per batch).

        Newlines are sent as Shift+Enter so chat composers insert a line break instead of
        submitting, and the text stays normal editable content instead of becoming a pasted-text
        attachment card (which is what chat sites do with long Ctrl+V pastes).
        """
        events: list[_INPUT] = []
        for ch in str(text):
            if ch == "\r":
                continue
            if ch == "\n":
                events.append(self._key_input(0x10))  # Shift down
                events.append(self._key_input(0x0D))  # Enter down
                events.append(self._key_input(0x0D, flags=KEYEVENTF_KEYUP))
                events.append(self._key_input(0x10, flags=KEYEVENTF_KEYUP))
                continue
            if ch == "\t":
                events.append(self._key_input(0x09))
                events.append(self._key_input(0x09, flags=KEYEVENTF_KEYUP))
                continue
            data = ch.encode("utf-16-le")
            for i in range(0, len(data), 2):
                scan = int.from_bytes(data[i:i + 2], "little")
                events.append(self._key_input(0, scan, KEYEVENTF_UNICODE))
                events.append(self._key_input(0, scan, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        step = max(2, int(events_per_batch))
        for start in range(0, len(events), step):
            chunk = events[start:start + step]
            arr = (_INPUT * len(chunk))(*chunk)
            user32.SendInput(len(chunk), arr, ctypes.sizeof(_INPUT))
            await asyncio.sleep(pause)

    async def press_key(self, key: str) -> None:
        mods, last_vk, last_ext = parse_shortcut(key)
        last_name = str(key).split("+")[-1]
        hold_shift = False
        if last_vk not in [VK_CODES.get(n) for n in ("Enter", "Escape", "Tab", "Backspace", "Delete", "Space")]:
            if len(last_name) == 1 and _char_needs_shift(last_name):
                hold_shift = True
        pressed_mods: list[int] = []
        try:
            for mvk in mods:
                self._send_key_event(mvk, flags=KEYEVENTF_EXTENDEDKEY if mvk in _EXTENDED_VKS else 0)
                pressed_mods.append(mvk)
                await asyncio.sleep(0.02)
            if hold_shift:
                self._send_key_event(0x10)
                pressed_mods.append(0x10)
                await asyncio.sleep(0.02)
            down_flags = KEYEVENTF_EXTENDEDKEY if last_ext else 0
            self._send_key_event(last_vk, flags=down_flags)
            await asyncio.sleep(0.03)
            self._send_key_event(last_vk, flags=down_flags | KEYEVENTF_KEYUP)
            await asyncio.sleep(0.02)
        finally:
            for mvk in reversed(pressed_mods):
                flags = (KEYEVENTF_EXTENDEDKEY if mvk in _EXTENDED_VKS else 0) | KEYEVENTF_KEYUP
                self._send_key_event(mvk, flags=flags)

    # ------------------------------------------------------------------ unsupported browser actions
    async def _unsupported(self, action: str) -> None:
        raise UnsupportedTargetAction(
            f"Action '{action}' is not supported by the Windows desktop target. "
            "Use the taskbar / Start menu with click, type and key actions instead."
        )

    async def navigate(self, url: str) -> str:  # noqa: ARG002
        await self._unsupported("navigate")
        return ""

    async def back(self) -> str:
        await self._unsupported("back")
        return ""

    async def new_tab(self) -> str:
        await self._unsupported("new_tab")
        return ""
