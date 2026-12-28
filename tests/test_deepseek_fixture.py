"""DeepSeekBrowser tests against a local page that mimics DeepSeek's chat DOM.

The real chat.deepseek.com requires a manual sign-in and (on a fresh profile) a
human-verification challenge, so these tests exercise the same automation code
paths - upload, prompt entry, Enter-to-submit, streaming completion detection,
answer extraction, error banners, login/CAPTCHA pausing, reload recovery -
against a faithful local fixture.
"""

from __future__ import annotations

import asyncio
import socket
import time
from pathlib import Path

import pytest

from computer_agent.ai.brain import ScriptedBrain
from computer_agent.ai.deepseek_browser import (
    DeepSeekBrowser,
    DeepSeekError,
    DeepSeekHumanActionNeeded,
    DeepSeekResponseError,
    DeepSeekTimeout,
    PageState,
)
from computer_agent.ai.prompt_builder import SYSTEM_PROMPT, build_system_ack_prompt
from conftest import make_cfg, png_bytes
from fake_pages import write_challenge_and_login, write_chat_site


@pytest.fixture
def ds_cfg(cfg, site):
    cfg.deepseek_url = f"{site.url}/chat.html"
    cfg.stability_ms = 300
    cfg.poll_ms = 40
    return cfg


@pytest.fixture
async def brain_factory(ds_cfg, pw):
    brains: list[DeepSeekBrowser] = []

    def make(notify=None) -> DeepSeekBrowser:
        b = DeepSeekBrowser(ds_cfg, notify=notify or (lambda m: None))
        brains.append(b)
        return b

    yield make
    for b in brains:
        await b.close()


def shot_file(tmp_path: Path, size=(400, 300)) -> Path:
    p = tmp_path / "shot.png"
    p.write_bytes(png_bytes((90, 130, 200), size))
    return p


# ---------------------------------------------------------------------------


async def test_start_sends_persistent_system_prompt_and_gets_ready(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY"])
    events: list[str] = []
    brain = brain_factory(events.append)
    await brain.start()
    assert brain._system_sent is True
    assert brain.last_state == PageState.READY
    sent = await brain._page().evaluate("window.__sent")
    assert len(sent) == 1
    assert sent[0] == SYSTEM_PROMPT + "\n" + build_system_ack_prompt()
    assert "You are a visual computer-use agent." in sent[0]
    assert events == []  # no human action was needed


async def test_send_uploads_screenshot_enters_prompt_and_extracts_json(ds_cfg, site, tmp_path, brain_factory):
    answer = '{"action": "click", "x": 10, "y": 20, "summary": "ok"}'
    write_chat_site(site.dir, ["READY", answer])
    brain = brain_factory()
    await brain.start()
    shot = shot_file(tmp_path)
    reply = await brain.send("TURN PROMPT", str(shot))
    assert reply == answer
    page = brain._page()
    sent = await page.evaluate("window.__sent")
    assert sent[1] == "TURN PROMPT"
    assert await page.evaluate("document.querySelectorAll('#preview img').length") == 1  # upload preview appeared
    assert await page.evaluate("document.querySelectorAll('.ds-markdown').length") == 2
    # the assistant's replies are extracted, the user's prompts never are
    responses = await brain._responses()
    assert responses == ["READY", answer]


async def test_multi_turn_reuses_same_chat(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY", "first reply", '{"action":"wait","seconds":1,"summary":"w"}', "third reply"])
    brain = brain_factory()
    await brain.start()
    assert await brain.send("turn one", None) == "first reply"
    assert await brain.send("turn two", None) == '{"action":"wait","seconds":1,"summary":"w"}'
    assert await brain.send("turn three", None) == "third reply"
    sent = await brain._page().evaluate("window.__sent")
    assert len(sent) == 4  # system + 3 turns in ONE chat (history preserved)


async def test_streamed_answer_is_returned_complete(ds_cfg, site, brain_factory):
    long_answer = '{"action":"type","text":"' + ("abcdefghij" * 18) + '","summary":"long"}'
    write_chat_site(site.dir, ["READY", long_answer])
    brain = brain_factory()
    await brain.start()
    reply = await brain.send("type the long text", None)
    assert reply == long_answer


async def test_timeout_when_stream_never_finishes(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY", {"stall": True}])
    brain = brain_factory()
    await brain.start()
    t0 = time.monotonic()
    with pytest.raises(DeepSeekTimeout) as ei:
        await brain.send("stalled question", None, timeout=1.2)
    assert "no completed DeepSeek response within" in str(ei.value)
    assert time.monotonic() - t0 < 6


async def test_error_banner_raises_promptly(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY", {"banner": "The server is busy. Please try again later."}])
    brain = brain_factory()
    await brain.start()
    t0 = time.monotonic()
    with pytest.raises(DeepSeekResponseError) as ei:
        await brain.send("hello", None, timeout=15)
    assert "server is busy" in str(ei.value).lower()
    assert time.monotonic() - t0 < 8


async def test_upload_via_drag_drop_when_no_file_input(ds_cfg, site, tmp_path, brain_factory):
    answer = '{"action":"done","summary":"ok"}'
    write_chat_site(site.dir, ["READY", answer], include_file_input=False)
    brain = brain_factory()
    await brain.start()
    shot = shot_file(tmp_path)
    reply = await brain.send("look at this", str(shot))
    assert reply == answer
    assert await brain._page().evaluate("document.querySelectorAll('#preview img').length") == 1


async def test_missing_screenshot_file_raises_before_sending(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY"])
    brain = brain_factory()
    await brain.start()
    from computer_agent.ai.deepseek_browser import DeepSeekUploadError

    with pytest.raises(DeepSeekUploadError):
        await brain.send("turn", "/nonexistent/shot.png")
    assert await brain._page().evaluate("window.__sent.length") == 1


async def test_challenge_page_is_detected_and_waits_for_human(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY"])
    write_challenge_and_login(site.dir)
    ds_cfg.deepseek_url = f"{site.url}/challenge.html"
    events: list[str] = []
    brain = brain_factory(events.append)
    await brain._launch()
    await brain._goto_home()
    info = await brain.classify()
    assert info["challenge"] is True
    assert brain.state_from_info(info) == PageState.CHALLENGE

    async def human_solves_it():
        await asyncio.sleep(1.2)
        page = brain._page()
        # The agent must still be waiting on the challenge page; nothing was bypassed.
        assert "challenge.html" in page.url
        await page.click("#amzn-captcha-verify-button")

    helper = asyncio.create_task(human_solves_it())
    await brain.wait_until_ready(timeout=20)
    await helper
    assert brain.last_state == PageState.READY
    assert any("human-verification" in e and "will not bypass" in e for e in events)
    assert any("ready again" in e for e in events)


async def test_login_page_is_detected_and_waits_for_human(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY"])
    write_challenge_and_login(site.dir)
    ds_cfg.deepseek_url = f"{site.url}/login.html"
    events: list[str] = []
    brain = brain_factory(events.append)
    await brain._launch()
    await brain._goto_home()
    info = await brain.classify()
    assert info["hasPassword"] is True
    assert brain.state_from_info(info) == PageState.LOGIN

    async def human_signs_in():
        await asyncio.sleep(1.2)
        assert "login.html" in brain._page().url
        await brain._page().click("#login")

    helper = asyncio.create_task(human_signs_in())
    await brain.wait_until_ready(timeout=20)
    await helper
    assert any("sign in" in e.lower() for e in events)


async def test_unfinished_challenge_times_out_with_clear_guidance(ds_cfg, site, brain_factory):
    write_challenge_and_login(site.dir)
    ds_cfg.deepseek_url = f"{site.url}/challenge.html"
    ds_cfg.human_wait_s = 1.5
    brain = brain_factory()
    await brain._launch()
    await brain._goto_home()
    with pytest.raises(DeepSeekHumanActionNeeded) as ei:
        await brain.wait_until_ready()
    assert "--setup" in str(ei.value) and "human-verification" in str(ei.value)


async def test_offline_site_reports_error_and_never_falls_back_to_api(ds_cfg, site, brain_factory):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    ds_cfg.deepseek_url = f"http://127.0.0.1:{port}/"
    ds_cfg.human_wait_s = 1.5
    brain = brain_factory()
    await brain._launch()
    await brain._goto_home()
    with pytest.raises(DeepSeekError) as ei:
        await brain.wait_until_ready()
    assert "unreachable" in str(ei.value)
    assert "does not fall back to any API" in str(ei.value)


async def test_send_after_navigation_away_reloads_and_recovers(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY", "second response"])
    brain = brain_factory()
    await brain.start()
    await brain._page().goto("about:blank")
    reply = await brain.send("turn after crash", None)
    assert reply == "second response"


async def test_recover_starts_new_chat_and_resends_system_prompt(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY", "answer one", "READY", "answer two"])
    brain = brain_factory()
    await brain.start()
    assert await brain.send("q1", None) == "answer one"
    await brain.recover()
    assert brain._system_sent is True
    assert await brain.send("q2", None) == "answer two"
    sent = await brain._page().evaluate("window.__sent")
    # after recovery the old history is gone: system prompt + q2 only
    assert len(sent) == 2 and sent[0].startswith("You are a visual computer-use agent.") and sent[1] == "q2"


async def test_new_chat_clears_conversation(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY", "answer one"])
    brain = brain_factory()
    await brain.start()
    await brain.send("q1", None)
    assert await brain._page().evaluate("document.querySelectorAll('.ds-markdown').length") == 2
    await brain.new_chat()
    assert await brain._page().evaluate("document.querySelectorAll('.ds-markdown').length") == 0
    assert brain._system_sent is False


async def test_probe_reports_dom_diagnostics(ds_cfg, site, brain_factory):
    write_chat_site(site.dir, ["READY"])
    brain = brain_factory()
    await brain.start()
    data = await brain.probe()
    assert data["state"] == "ready"
    assert data["info"]["hasInput"] is True
    assert data["dom"]["inputFound"] is True
    assert data["dom"]["fileInputs"] == 1
    assert isinstance(data["dom"]["buttons"], list) and data["dom"]["buttons"]
