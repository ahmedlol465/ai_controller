"""Vision helper tests: PNG handling, coordinate scaling, change detection."""

from __future__ import annotations

import io

from PIL import Image, ImageDraw

from computer_agent.vision.image_processor import changed_pixel_ratio, crop_png, prepare_png, scale_point
from conftest import png_bytes


def test_prepare_png_keeps_resolution_and_lossless_bytes():
    raw = png_bytes(size=(1366, 768))
    out, w, h = prepare_png(raw, max_dim=1600)
    assert (w, h) == (1366, 768)
    assert out == raw  # untouched PNG, no recompression


def test_prepare_png_downscales_only_when_larger_than_max_dim():
    raw = png_bytes(size=(2000, 1000))
    out, w, h = prepare_png(raw, max_dim=1000)
    assert (w, h) == (1000, 500)
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (1000, 500) and im.format == "PNG"


def test_prepare_png_converts_other_formats_to_png():
    raw = png_bytes(size=(300, 200), fmt="JPEG")
    out, w, h = prepare_png(raw)
    assert (w, h) == (300, 200)
    with Image.open(io.BytesIO(out)) as im:
        assert im.format == "PNG"


def test_crop_png():
    raw = png_bytes(size=(400, 300))
    out = crop_png(raw, (10, 20, 110, 120))
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (100, 100)


def test_scale_point_identity():
    assert scale_point(420, 310, 1280, 720, 1280, 720) == (420, 310)


def test_scale_point_scales_and_clamps():
    assert scale_point(100, 50, 640, 360, 1280, 720) == (200, 100)
    assert scale_point(1279, 719, 1280, 720, 640, 360) == (639, 359)
    # clamp to destination bounds
    assert scale_point(5000, 5000, 100, 100, 100, 100) == (99, 99)
    assert scale_point(-5, -5, 100, 100, 100, 100) == (0, 0)


def test_changed_pixel_ratio_identical_and_different(tmp_path):
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    c = tmp_path / "c.png"
    a.write_bytes(png_bytes((20, 20, 20), (640, 360)))
    b.write_bytes(png_bytes((20, 20, 20), (640, 360)))
    c.write_bytes(png_bytes((240, 240, 240), (640, 360)))
    assert changed_pixel_ratio(a, b) == 0.0
    assert changed_pixel_ratio(a, c) > 0.9


def test_changed_pixel_ratio_ignores_tiny_cursor_like_change(tmp_path):
    base = Image.new("RGB", (640, 360), (255, 255, 255))
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    base.save(a)
    img = base.copy()
    ImageDraw.Draw(img).rectangle([320, 180, 324, 185], fill=(0, 0, 0))
    img.save(b)
    assert changed_pixel_ratio(a, b, pixel_threshold=14) < 0.01


def test_changed_pixel_ratio_detects_localized_ui_change(tmp_path):
    base = Image.new("RGB", (640, 360), (255, 255, 255))
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    base.save(a)
    img = base.copy()
    ImageDraw.Draw(img).rectangle([40, 40, 300, 120], fill=(30, 90, 200))
    img.save(b)
    ratio = changed_pixel_ratio(a, b)
    assert 0.03 < ratio < 0.5
