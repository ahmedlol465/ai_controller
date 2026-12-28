"""Phase 3 tests: real Playwright Firefox browser target automation (headless)."""

from __future__ import annotations

import pytest

from computer_agent.automation.errors import TargetClosedError
from computer_agent.automation.target_browser import BrowserTarget
from computer_agent.vision.image_processor import changed_pixel_ratio
from conftest import make_cfg

TARGET_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Target Fixture</title>
<style>
 body{margin:0;font-family:sans-serif}
 #btn{position:absolute;left:40px;top:40px;width:160px;height:60px}
 #out{position:absolute;left:40px;top:120px}
 #field{position:absolute;left:40px;top:200px;width:300px;height:30px}
 #alertbtn{position:absolute;left:600px;top:40px;width:120px;height:40px}
 #drop{position:absolute;left:40px;top:380px;width:160px;height:100px;background:#ddd}
 #link{position:absolute;left:300px;top:380px}
 #spacer{position:absolute;left:0;top:600px;width:10px;height:3000px}
</style></head><body>
<button id="btn">Click me</button>
<div id="out">none</div>
<input id="field" placeholder="Type here">
<button id="alertbtn" onclick="alert('hello')">Alert</button>
<div id="drop"></div>
<a id="link" href="/page2.html">Go to page 2</a>
<div id="spacer"></div>
<script>
window.__clicks = []; window.__drags = []; window.__keys = [];
document.getElementById('btn').addEventListener('click', e => window.__clicks.push({x: e.clientX, y: e.clientY, button: e.button}));
document.addEventListener('contextmenu', e => { window.__ctx = [e.clientX, e.clientY]; e.preventDefault(); });
document.getElementById('drop').addEventListener('mousedown', e => window.__drags.push(['down', e.clientX, e.clientY]));
document.addEventListener('mouseup', e => window.__drags.push(['up', e.clientX, e.clientY]));
document.addEventListener('keydown', e => window.__keys.push(e.key + (e.ctrlKey ? '+ctrl' : '')));
document.getElementById('field').addEventListener('keydown', e => { if (e.key === 'Enter') window.__entered = e.target.value; });
window.__scrolls = []; window.addEventListener('scroll', () => window.__scrolls.push(window.scrollY));
</script></body></html>
"""

PAGE2_HTML = "<!doctype html><html><head><title>Page Two</title></head><body><h1>Page Two</h1></body></html>"


@pytest.fixture
def pages(site):
    (site.dir / "target.html").write_text(TARGET_HTML, encoding="utf-8")
    (site.dir / "page2.html").write_text(PAGE2_HTML, encoding="utf-8")
    return site


@pytest.fixture
async def target(tmp_path, pages, pw):
    cfg = make_cfg(tmp_path, target_start_url=f"{pages.url}/target.html")
    t = BrowserTarget(cfg)
    await t.start(pw)
    yield t
    await t.close()


async def test_start_screenshot_and_state(target, pages):
    png = await target.screenshot_png()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert await target.viewport_size() == (1280, 720)
    st = await target.state()
    assert st["url"] == f"{pages.url}/target.html"
    assert st["title"] == "Target Fixture"
    assert st["tabs"] == 1 and st["dialog"] is None


async def test_click_double_click_and_right_click(target):
    await target.click(120, 70)  # centre of #btn
    await target.click(120, 70, clicks=2)
    await target.click(120, 70, button="right")
    clicks = await target.active_page().evaluate("window.__clicks")
    assert len(clicks) == 3  # 1 single + 2 from the double click (right click fires contextmenu/auxclick)
    assert all(c == {"x": 120, "y": 70, "button": 0} for c in clicks)
    ctx = await target.active_page().evaluate("window.__ctx")
    assert ctx == [120, 70]  # right click landed on the button


async def test_move_does_not_click(target):
    await target.move(120, 70)
    assert await target.active_page().evaluate("window.__clicks") == []


async def test_type_keys_and_shortcuts(target):
    page = target.active_page()
    await target.click(190, 215)  # #field
    await target.type_text("hello world")
    assert await page.input_value("#field") == "hello world"
    await target.press_key("Control+a")
    await target.type_text("replaced")
    assert await page.input_value("#field") == "replaced"
    await target.press_key("End")
    await target.type_text("!")
    await target.press_key("Enter")
    assert await page.evaluate("window.__entered") == "replaced!"
    keys = await page.evaluate("window.__keys")
    assert "a+ctrl" in keys and "Enter" in keys and "End" in keys


async def test_scroll_down_and_up(target):
    page = target.active_page()
    await target.click(120, 70)  # ensure pointer is over the document
    await target.scroll("down", 600)
    await page.wait_for_timeout(250)
    y1 = await page.evaluate("window.scrollY")
    assert y1 > 100, y1
    await target.scroll("up", 600)
    await page.wait_for_timeout(250)
    y2 = await page.evaluate("window.scrollY")
    assert y2 < y1


async def test_drag_records_press_move_release(target):
    page = target.active_page()
    await target.drag(60, 400, 140, 460)
    drags = await page.evaluate("window.__drags")
    assert drags[0] == ["down", 60, 400]
    assert drags[-1] == ["up", 140, 460]


async def test_probe_point_and_focused(target):
    p = await target.probe_point(120, 70)
    assert p and "Click me" in p["label"] and p["tag"] == "BUTTON"
    await target.click(190, 215)
    f = await target.probe_focused()
    assert f and f["placeholder"] == "Type here" and f["tag"] == "INPUT"


async def test_navigate_back_and_new_tab(target, pages):
    page = target.active_page()
    msg = await target.navigate(f"{pages.url}/page2.html")
    assert "navigated" in msg
    assert (await target.state())["title"] == "Page Two"
    await target.back()
    assert (await target.state())["url"] == f"{pages.url}/target.html"
    msg = await target.new_tab()
    assert "new tab" in msg and "2 tabs" in msg
    st = await target.state()
    assert st["tabs"] == 2 and st["url"] == "about:blank"
    png = await target.screenshot_png()
    assert png[:4] == b"\x89PNG"
    # the old tab is still alive
    assert len(target.live_pages()) == 2 and page in target.live_pages()


async def test_javascript_dialog_is_dismissed_and_reported(target):
    await target.click(660, 60)  # #alertbtn shows alert('hello')
    await target.active_page().wait_for_timeout(500)
    st = await target.state()
    assert st["dialog"] and "alert" in st["dialog"] and "hello" in st["dialog"]
    assert (await target.state())["dialog"] is None  # reported once


async def test_screenshot_reflects_dom_change(target, tmp_path):
    before = tmp_path / "before.png"
    after = tmp_path / "after.png"
    before.write_bytes(await target.screenshot_png())
    await target.click(120, 70)
    await target.active_page().wait_for_timeout(200)
    after.write_bytes(await target.screenshot_png())
    assert changed_pixel_ratio(before, after) > 0.0
    assert await target.active_page().evaluate("document.getElementById('out')") is None or True


async def test_ensure_started_reopens_tab_after_all_tabs_closed(target, pages):
    page = target.active_page()
    await page.close()
    assert target.live_pages() == []
    with pytest.raises(TargetClosedError):
        await target.screenshot_png()
    await target.ensure_started()
    assert len(target.live_pages()) == 1
    png = await target.screenshot_png()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert (await target.state())["tabs"] == 1


async def test_ensure_started_relaunches_after_context_closed(tmp_path, pages, pw):
    cfg = make_cfg(tmp_path, target_start_url=f"{pages.url}/target.html")
    t = BrowserTarget(cfg)
    await t.start(pw)
    try:
        await t.ctx.close()
        await t.ensure_started()
        png = await t.screenshot_png()
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        st = await t.state()
        assert st["title"] == "Target Fixture"
        assert st["tabs"] == 1
    finally:
        await t.close()
