"""Windows clipboard helpers (pure ctypes) for the real-browser brain.

Used to hand a prompt and a PNG screenshot to the real DeepSeek browser window:
the brain puts the data on the clipboard, then presses Ctrl+V with real OS
keyboard input in the focused browser composer.

Supported formats:
  * CF_UNICODETEXT  - plain text prompts
  * CF_DIB          - uncompressed 32-bit bitmap (what browsers paste as an image)
  * "PNG"           - the registered PNG clipboard format (Chromium also reads it)
"""

from __future__ import annotations

import ctypes
import io
import struct
import sys
import time
from ctypes import wintypes
from typing import Any

IS_WINDOWS = sys.platform == "win32"

CF_DIB = 8
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

if IS_WINDOWS:  # pragma: no branch - platform specific
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = wintypes.HANDLE
    _user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    _user32.RegisterClipboardFormatW.restype = wintypes.UINT
    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalFree.restype = wintypes.HGLOBAL
else:  # pragma: no cover - imported on non-Windows only for type checks/tests
    _user32 = None
    _kernel32 = None


def _require_windows() -> None:
    if not IS_WINDOWS:
        raise OSError("the Windows clipboard helper is only available on Windows")


def _open_clipboard(retries: int = 25, delay: float = 0.04) -> bool:
    _require_windows()
    for _ in range(retries):
        if _user32.OpenClipboard(None):
            return True
        time.sleep(delay)
    return False


def _alloc_global(data: bytes) -> int:
    handle = _kernel32.GlobalAlloc(GMEM_MOVEABLE, max(1, len(data)))
    if not handle:
        raise OSError("GlobalAlloc failed")
    ptr = _kernel32.GlobalLock(handle)
    if not ptr:
        _kernel32.GlobalFree(handle)
        raise OSError("GlobalLock failed")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        _kernel32.GlobalUnlock(handle)
    return handle


def _write_formats(formats: list[tuple[int, bytes]]) -> None:
    """Atomically replace the clipboard with the given (format, bytes) entries."""
    if not _open_clipboard():
        raise OSError("could not open the Windows clipboard (it is busy)")
    try:
        _user32.EmptyClipboard()
        for fmt, data in formats:
            handle = _alloc_global(data)
            if not _user32.SetClipboardData(fmt, handle):
                _kernel32.GlobalFree(handle)
                raise OSError(f"SetClipboardData failed for format {fmt}")
    finally:
        _user32.CloseClipboard()


def _text_bytes(text: str) -> bytes:
    return text.encode("utf-16-le") + b"\x00\x00"


def dib_bytes(image: Any) -> bytes:
    """Serialize a Pillow image as a bottom-up 32-bit BI_RGB DIB (BITMAPINFOHEADER + pixels)."""
    rgba = image.convert("RGBA")
    w, h = rgba.size
    bgra = rgba.tobytes("raw", "BGRA")
    stride = w * 4
    rows = [bgra[y * stride:(y + 1) * stride] for y in range(h - 1, -1, -1)]
    pixels = b"".join(rows)
    header = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    return header + pixels


def set_clipboard_text(text: str) -> None:
    _write_formats([(CF_UNICODETEXT, _text_bytes(text))])


def set_clipboard_image(png_bytes: bytes) -> None:
    """Put a PNG screenshot on the clipboard as CF_DIB + PNG so browsers paste it as an image."""
    _require_windows()
    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as im:
        im.load()
        dib = dib_bytes(im)
    png_format = _user32.RegisterClipboardFormatW("PNG")
    formats: list[tuple[int, bytes]] = [(CF_DIB, dib)]
    if png_format:
        formats.append((int(png_format), png_bytes))
    _write_formats(formats)


def get_clipboard_text() -> str:
    _require_windows()
    if not _open_clipboard():
        return ""
    try:
        if not _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        _user32.CloseClipboard()
