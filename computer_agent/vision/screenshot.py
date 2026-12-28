"""Screenshot capture store for the TARGET environment.

Screenshots always come from the target adapter (target browser page or the
Sway desktop region), never from the DeepSeek chat window.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Protocol

from ..config import Config
from ..models.task import Shot
from .image_processor import prepare_png


class CaptureSource(Protocol):
    kind: str

    async def screenshot_png(self) -> bytes: ...


class ScreenshotStore:
    def __init__(self, cfg: Config, run_id: str):
        self.cfg = cfg
        self.dir = cfg.screenshots_dir / run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self._counter = 0

    def next_path(self, label: str = "step") -> Path:
        self._counter += 1
        return self.dir / f"{self._counter:04d}_{label}.png"

    async def capture(self, source: CaptureSource, label: str = "step") -> Shot:
        raw = await source.screenshot_png()
        png, w, h = prepare_png(raw, self.cfg.max_screenshot_dim)
        path = self.next_path(label)
        tmp = path.with_suffix(".png.tmp")
        tmp.write_bytes(png)
        tmp.replace(path)
        return Shot(path=path, width=w, height=h, ts=time.time(), source=getattr(source, "kind", "unknown"))
