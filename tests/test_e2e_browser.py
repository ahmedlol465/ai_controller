"""End-to-end loop tests: real Playwright target browser + real orchestrator.

Nothing here touches the internet or posts anything: pages are local fixtures.
The final test runs the complete pipeline with the real DeepSeekBrowser UI
automation against the local fake chat page and the real target browser.
"""

from __future__ import annotations

import json

import pytest

from computer_agent.ai.brain import ScriptedBrain
from computer_agent.ai.deepseek_browser import DeepSeekBrowser
from computer_agent.ai.prompt_builder import SYSTEM_PROMPT
from computer_agent.automation.target_browser import BrowserTarget
from computer_agent.core.orchestrator import Orchestrator
from computer_agent.safety.approval import ApprovalManager
from conftest import make_cfg
from fake_pages import write_chat_site

FORM_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>E2E Form</title>
<style>
 body{margin:0;font-family:sans-serif}
 #name{position:absolute;left:60px;top:80px;width:300px;height:36px;font-size:16px}
 #greet{position:absolute;left:60px;top:140px;width:120px;height:40px}
 #result{position:absolute;left:60px;top:200px}
 #go{position:absolute;left:60px;top:260px}
</style></head><body>
<input id="name" placeholder="Your name">
<button id="greet" onclick="document.getElementById('result').textContent='Hello '+document.getElementById('name').value">Greet</button>
<div id="result">EMPTY</div>
<a id="go" href="/page2.html">Go to page 2</a>
</body></html>
"""

POST_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>E2E Social</title>
<style>
 body{margin:0;font-family:sans-serif}
 #compose{position:absolute;left:60px;top:80px;width:420px;height:120px;border:1px solid #999;padding:8px;font-size:16px}
 #publish{position:absolute;left:60px;top:230px;width:120px;height:40px}
 #status{position:absolute;left:220px;top:240px}
</style></head><body>
<div id="compose" contenteditable="true" role="textbox" aria-label="What's on your mind?"></div>
<button id="publish" onclick="document.getElementById('status').textContent='PUBLISHED'">Publish</button>
<div id="status">DRAFT</div>
</body></html>
"""

PAGE2_HTML = "<!doctype html><html><head><meta charset='utf-8'><title>Page Two</title></head><body><h1>Page Two</h1></body></html>"


class ApprovalRecorder:
    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.messages: list[str] = []
        self.ask_prompts: list[str] = []

    def print(self, msg):
        self.messages.append(str(msg))

    def ask(self, prompt):
        self.ask_prompts.append(prompt)
        return self.answers.pop(0) if self.answers else "2"

    @property
    def requests(self) -> int:
        return sum(1 for m in self.messages if "[APPROVAL REQUIRED]" in m)

    @property
    def text(self) -> str:
        return "\n".join(self.messages)

    def manager(self) -> ApprovalManager:
        return ApprovalManager(ask=self.ask, print_fn=self.print)


def j(**kw) -> str:
    kw.setdefault("summary", "step")
    return json.dumps(kw)


@pytest.fixture
def pages(site):
    (site.dir / "form.html").write_text(FORM_HTML, encoding="utf-8")
    (site.dir / "post.html").write_text(POST_HTML, encoding="utf-8")
    (site.dir / "page2.html").write_text(PAGE2_HTML, encoding="utf-8")
    return site


@pytest.fixture
async def target(pages, tmp_path, pw):
    cfg = make_cfg(tmp_path, target_start_url=f"{pages.url}/form.html", settle_ms=150)
    t = BrowserTarget(cfg)
    await t.start(pw)
    yield t, cfg
    await t.close()


def make_orch(cfg, target, brain, approver: ApprovalRecorder | None = None, events: list | None = None):
    events = events if events is not None else []
    approval = (approver or ApprovalRecorder()).manager()
    orch = Orchestrator(cfg, brain=brain, target=target, approval=approval, notify=events.append)
    return orch, events


# ---------------------------------------------------------------------------


async def test_phase4_new_tab_navigate_and_done(target, pages):
    t, cfg = target
    brain = ScriptedBrain([
        j(action="new_tab", summary="Open a new tab"),
        j(action="navigate", url=f"{pages.url}/page2.html", summary="Go to page 2"),
        j(action="done", summary="Page Two is open in the new tab."),
    ])
    approver = ApprovalRecorder()
    orch, events = make_orch(cfg, t, brain, approver)
    outcome = await orch.run("Open a new browser tab and navigate to the second page.")
    assert outcome.status == "completed", outcome.message
    page = t.active_page()
    assert page.url == f"{pages.url}/page2.html"
    assert await page.title() == "Page Two"
    assert len(t.live_pages()) == 2
    assert "SCREEN RESOLUTION:\n1280x720" in brain.prompts[0]
    assert "opened new tab" in brain.prompts[1]
    assert f"url={pages.url}/page2.html" in brain.prompts[2] and "Page Two" in brain.prompts[2]
    assert approver.requests == 0
    # every screenshot sent to the AI exists and has the viewport resolution
    from PIL import Image

    assert len(brain.screenshots) == 3
    for s in brain.screenshots:
        assert s and Image.open(s).size == (1280, 720)
    assert any("Capturing updated screenshot" in e for e in events)


async def test_multistep_form_fill_and_greet(target):
    t, cfg = target
    brain = ScriptedBrain([
        j(action="click", x=210, y=98, summary="Click the name field"),
        j(action="type", text="Ada Lovelace", summary="Type the name"),
        j(action="click", x=120, y=160, summary="Click Greet"),
        j(action="done", summary="The greeting is shown."),
    ])
    approver = ApprovalRecorder()
    orch, events = make_orch(cfg, t, brain, approver)
    outcome = await orch.run("Type Ada Lovelace into the form and press Greet.")
    assert outcome.status == "completed", outcome.message
    page = t.active_page()
    assert (await page.text_content("#result")) == "Hello Ada Lovelace"
    assert await page.input_value("#name") == "Ada Lovelace"
    assert "clicked (left button) at viewport (210, 98)" in brain.prompts[1]
    assert "screen_changed=yes" in brain.prompts[1]
    assert "typed 12 characters" in brain.prompts[2] and "screen_changed=yes" in brain.prompts[2]
    assert "clicked (left button) at viewport (120, 160)" in brain.prompts[3] and "screen_changed=yes" in brain.prompts[3]
    assert approver.requests == 0
    assert outcome.steps == 4 and len(brain.screenshots) == 4
    assert any("Result: OK" in e for e in events)


async def _run_publish(pages, tmp_path, pw, actions: list[dict], answers: list[str]):
    cfg = make_cfg(tmp_path, target_start_url=f"{pages.url}/post.html", settle_ms=150)
    t = BrowserTarget(cfg)
    await t.start(pw)
    try:
        brain = ScriptedBrain([j(**a) for a in actions])
        approver = ApprovalRecorder(answers)
        orch, events = make_orch(cfg, t, brain, approver)
        outcome = await orch.run("Prepare a post about my new AI project and publish it.")
        status = await t.active_page().text_content("#status")
        draft = await t.active_page().text_content("#compose")
        prompts = list(brain.prompts)
        history = outcome.history
    finally:
        await t.close()
    return outcome, status, draft, approver, prompts, history


DRAFT_ACTIONS = [
    {"action": "click", "x": 270, "y": 140, "summary": "Click the post composer"},
    {"action": "type", "text": "My new AI project is live!", "summary": "Type the post text"},
]


async def test_approval_required_approved_publishes_on_local_fixture(pages, tmp_path, pw):
    actions = DRAFT_ACTIONS + [
        {"action": "approval_required", "summary": "Publish the post", "approval_reason": "The next action will publish a public post."},
        {"action": "click", "x": 120, "y": 250, "summary": "Click Publish"},
        {"action": "done", "summary": "The post is published."},
    ]
    outcome, status, draft, approver, prompts, history = await _run_publish(pages, tmp_path, pw, actions, ["1"])
    assert outcome.status == "completed", outcome.message
    assert approver.requests == 1
    assert "The next action will publish a public post." in approver.text
    assert "Pending action: Publish the post" in approver.text
    assert status == "PUBLISHED"
    assert draft == "My new AI project is live!"
    assert "APPROVED" in prompts[3]  # the prompt after approval carries it
    assert history[2].approval == "granted" and history[3].approval == "granted"
    assert history[3].action.action.value == "click"


async def test_approval_required_rejected_does_not_publish(pages, tmp_path, pw):
    actions = DRAFT_ACTIONS + [
        {"action": "approval_required", "summary": "Publish the post", "approval_reason": "The next action will publish a public post."},
        {"action": "click", "x": 120, "y": 250, "summary": "Click Publish"},
        {"action": "done"},
    ]
    outcome, status, draft, approver, prompts, history = await _run_publish(pages, tmp_path, pw, actions, ["2"])
    assert outcome.status == "rejected"
    assert status == "DRAFT"  # nothing was published
    assert draft == "My new AI project is live!"  # the draft is still there
    assert approver.requests == 1
    assert len(prompts) == 3  # AI was never asked again after the rejection
    assert history[-1].approval == "rejected"


async def test_risk_guard_pauses_on_real_publish_button_even_without_ai_approval(pages, tmp_path, pw):
    actions = DRAFT_ACTIONS + [
        {"action": "click", "x": 120, "y": 250, "summary": "Click Publish"},
        {"action": "done"},
    ]
    # Approved -> executes once the user confirms, on the real DOM element label "Publish".
    outcome, status, draft, approver, prompts, history = await _run_publish(pages, tmp_path, pw, actions, ["1"])
    assert approver.requests == 1
    assert "Publish" in approver.text and '"publish"' in approver.text
    assert "Pending action: Click Publish" in approver.text
    assert outcome.status == "completed" and status == "PUBLISHED"
    assert history[2].approval == "granted"

    # Rejected -> publish button never clicked.
    outcome2, status2, draft2, approver2, prompts2, history2 = await _run_publish(pages, tmp_path, pw, actions, ["2"])
    assert approver2.requests == 1
    assert outcome2.status == "rejected" and status2 == "DRAFT"
    assert len(prompts2) == 3 and history2[-1].approval == "rejected"


async def test_full_pipeline_real_deepseek_browser_real_target_browser(pages, site, tmp_path, pw):
    """DeepSeekBrowser (fake chat DOM) <-> Orchestrator <-> BrowserTarget, both real browsers."""
    scripted = [
        "READY",
        j(action="click", x=210, y=98, summary="Click the name field"),
        j(action="type", text="Grace Hopper", summary="Type the name"),
        j(action="click", x=120, y=160, summary="Click Greet"),
        j(action="done", summary="The greeting is displayed."),
    ]
    write_chat_site(site.dir, scripted)

    cfg = make_cfg(
        tmp_path,
        target_start_url=f"{pages.url}/form.html",
        deepseek_url=f"{site.url}/chat.html",
        settle_ms=150,
        stability_ms=300,
        poll_ms=40,
        response_timeout_s=20.0,
    )
    # The two environments must never share a browser profile.
    assert cfg.deepseek_profile != cfg.target_profile

    target = BrowserTarget(cfg)
    events: list[str] = []
    brain = DeepSeekBrowser(cfg, notify=events.append)
    await target.start(pw)
    try:
        await brain.start(pw)  # opens fake DeepSeek chat, sends system prompt, gets READY
        approver = ApprovalRecorder()
        orch = Orchestrator(cfg, brain=brain, target=target, approval=approver.manager(), notify=events.append)
        outcome = await orch.run("Type Grace Hopper into the name field and press Greet.")
        assert outcome.status == "completed", outcome.message
        assert (await target.active_page().text_content("#result")) == "Hello Grace Hopper"
        assert approver.requests == 0  # "Greet" is not a sensitive action

        chat = brain._page()
        sent = await chat.evaluate("window.__sent")
        assert len(sent) == 5  # system instruction + 4 turns
        assert sent[0].startswith("You are a visual computer-use agent.")
        assert "TASK GOAL:\nType Grace Hopper into the name field and press Greet." in sent[1]
        assert "SCREEN RESOLUTION:\n1280x720" in sent[1]
        # every turn posted a screenshot into the DeepSeek chat
        assert await chat.evaluate("document.querySelectorAll('#preview img').length") == 4
        # the scripted answers were streamed in and parsed each time
        assert outcome.steps == 4
        assert any("JSON received and validated" in e for e in events)
        assert any("DeepSeek" in e and "Sending screenshot" in e for e in events)
        # the screenshots kept on disk are the target screenshots (1280x720)
        from PIL import Image

        shots = sorted((cfg.screenshots_dir).glob("*/0*.png"))
        assert len(shots) == 4
        for s in shots:
            assert Image.open(s).size == (1280, 720)
        assert SYSTEM_PROMPT[:40] in sent[0]
    finally:
        await brain.close()
        await target.close()
