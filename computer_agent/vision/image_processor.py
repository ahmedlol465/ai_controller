"""Image helpers: lossless PNG handling, coordinate scaling, change detection."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageChops, ImageStat


def png_size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as im:
        return im.size


def prepare_png(raw_png: bytes, max_dim: int | None = None) -> tuple[bytes, int, int]:
    """Return PNG bytes at the display resolution (lossless), optionally downscaled.

    Downscaling only happens when the image exceeds ``max_dim``; the caller
    records the resulting dimensions so AI coordinates can be scaled back.
    """
    with Image.open(io.BytesIO(raw_png)) as im:
        im.load()
        w, h = im.size
        if max_dim and max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            new_size = (max(1, int(w * scale)), max(1, int(h * scale)))
            resized = im.convert("RGB").resize(new_size, Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            resized.save(buf, format="PNG", optimize=False, compress_level=6)
            return buf.getvalue(), new_size[0], new_size[1]
        if im.format == "PNG":
            return raw_png, w, h
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=False, compress_level=6)
        return buf.getvalue(), w, h


def crop_png(raw_png: bytes, box: tuple[int, int, int, int]) -> bytes:
    """Crop (left, top, right, bottom) and return PNG bytes."""
    with Image.open(io.BytesIO(raw_png)) as im:
        cropped = im.crop(box)
        buf = io.BytesIO()
        cropped.save(buf, format="PNG")
        return buf.getvalue()


def scale_point(
    x: float,
    y: float,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> tuple[int, int]:
    """Map a point from screenshot space into current viewport/desktop space."""
    if src_w <= 0 or src_h <= 0:
        raise ValueError("source dimensions must be positive")
    if (src_w, src_h) == (dst_w, dst_h):
        nx, ny = int(round(x)), int(round(y))
    else:
        sx = dst_w / float(src_w)
        sy = dst_h / float(src_h)
        nx = int(round(x * sx))
        ny = int(round(y * sy))
    nx = max(0, min(dst_w - 1, nx))
    ny = max(0, min(dst_h - 1, ny))
    return nx, ny


def _thumb(path: str | Path, size: tuple[int, int] = (96, 96)) -> Image.Image:
    with Image.open(path) as im:
        return im.convert("L").resize(size, Image.Resampling.BILINEAR)


def changed_pixel_ratio(
    before: str | Path,
    after: str | Path,
    *,
    pixel_threshold: int = 14,
    size: tuple[int, int] = (96, 96),
) -> float:
    """Fraction of thumbnail pixels that changed noticeably between two screenshots.

    Used as an objective hint for the agent's status line ("screen_changed=yes/no"),
    not as proof that an action had the intended effect. A tiny 1-pixel cursor
    move stays below the threshold noise floor.
    """
    a = _thumb(before, size)
    b = _thumb(after, size)
    diff = ImageChops.difference(a, b)
    stat = ImageStat.Stat(diff)
    mean = stat.mean[0]
    # Count per-pixel differences above the threshold.
    hist = diff.histogram()
    total = size[0] * size[1]
    changed = sum(hist[pixel_threshold + 1 :])
    ratio = changed / float(total)
    if ratio == 0.0 and mean > pixel_threshold * 0.35:
        ratio = mean / 255.0
    return float(min(1.0, max(0.0, ratio)))


def format_dims(dims: Iterable[tuple[int, int]]) -> str:
    return ", ".join(f"{w}x{h}" for w, h in dims)
