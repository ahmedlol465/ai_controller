"""Windows desktop target tests: shortcut parsing, wheel deltas, labels, capture."""

from __future__ import annotations

import asyncio
import sys

import pytest

from computer_agent.ai.prompt_builder import build_turn_prompt
from computer_agent.automation.errors import TargetError
from computer_agent.config import Config
from computer_agent.vision.image_processor import png_size

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop target is Windows-only")


def test_parse_shortcut_modifiers_named_keys_and_extended_keys():
    from computer_agent.automation.windows_desktop import VK_CODES, parse_shortcut

    mods, vk, ext = parse_shortcut("Control+a")
    assert mods == [VK_CODES["Control"]] and vk == ord("A") and ext is False

    mods, vk, ext = parse_shortcut("Enter")
    assert mods == [] and vk == 0x0D and ext is False

    mods, vk, ext = parse_shortcut("Meta")
    assert vk == VK_CODES["Meta"] and ext is True

    mods, vk, ext = parse_shortcut("Shift+ArrowDown")
    assert mods == [VK_CODES["Shift"]] and vk == 0x28 and ext is True

    mods, vk, ext = parse_shortcut("Control+Shift+Escape")
    assert mods == [VK_CODES["Control"], VK_CODES["Shift"]] and vk == VK_CODES["Escape"]

    mods, vk, ext = parse_shortcut("F5")
    assert vk == VK_CODES["F5"] and ext is False

    with pytest.raises(TargetError):
        parse_shortcut("NotAKey")


def test_wheel_deltas_map_direction_to_notches():
    from computer_agent.automation.windows_desktop import (
        MOUSEEVENTF_HWHEEL,
        MOUSEEVENTF_WHEEL,
        wheel_deltas,
    )

    assert wheel_deltas("down", 400) == [(MOUSEEVENTF_WHEEL, -120)] * 4
    assert wheel_deltas("up", 50) == [(MOUSEEVENTF_WHEEL, 120)]
    assert wheel_deltas("left", 200) == [(MOUSEEVENTF_HWHEEL, -120)] * 2
    assert wheel_deltas("right", 250) == [(MOUSEEVENTF_HWHEEL, 120)] * 2
    assert len(wheel_deltas("down", 5000)) <= 30
    with pytest.raises(TargetError):
        wheel_deltas("diagonal", 100)


def test_desktop_turn_prompt_explains_labels_and_start_menu():
    p = build_turn_prompt(task="Open Telegram", status="", width=1366, height=768, desktop=True)
    assert "real Windows desktop" in p
    assert "L1, L2" in p
    assert "Start button" in p
    assert "navigate" not in p.split("INSTRUCTIONS:")[1]
    # Browser-mode prompts keep the blank-page navigate guidance.
    browser_p = build_turn_prompt(task="Open site", status="", width=1280, height=720, desktop=False)
    assert 'use "navigate"' in browser_p
    assert "real Windows desktop" not in browser_p


def test_desktop_capture_is_labelled_png_without_moving_the_cursor():
    from computer_agent.automation.windows_desktop import WindowsDesktopTarget, _cursor_pos, _screen_size

    async def run():
        cfg = Config()
        cfg.max_screenshot_dim = 1600
        target = WindowsDesktopTarget(cfg)
        before = _cursor_pos()
        await target.start()
        png = await target.screenshot_png()
        state = await target.state()
        after = _cursor_pos()
        return target, png, state, before, after

    target, png, state, before, after = asyncio.run(run())
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    sw, sh = _screen_size()
    w, h = png_size(png)
    if max(sw, sh) > 1600:
        assert max(w, h) == 1600
    else:
        assert (w, h) == (sw, sh)
    assert before == after  # capture must not move the real pointer
    assert state["screen"] == {"width": sw, "height": sh}
    assert isinstance(state["labels"], list)
    assert state["labels"] is not target._last_labels  # defensive copy
    for lb in state["labels"]:
        x1, y1, x2, y2 = lb["box"]
        assert 0 <= x1 < x2 < w and 0 <= y1 < y2 < h
        assert lb["id"].startswith("L")
        assert lb["name"]
        assert isinstance(lb.get("app", ""), str)
    for lb in state["labels"]:
        assert "deepseek" not in lb["name"].lower()  # chat window is never a target label
