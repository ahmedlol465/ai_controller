"""Orchestrator tests with a fake target and scripted brain (no browser needed)."""

from __future__ import annotations

import asyncio
import json

import pytest

from computer_agent.ai.brain import CallableBrain, ScriptedBrain
from computer_agent.ai.deepseek_browser import DeepSeekHumanActionNeeded
from computer_agent.core.orchestrator import Orchestrator
from computer_agent.models.action import ActionName
from computer_agent.safety.approval import ApprovalManager
from computer_agent.automation.errors import TargetError
from conftest import png_bytes

SAFE_PROBE = {"label": "Search", "role": "button", "tag": "BUTTON", "placeholder": ""}


class FakeTarget:
    kind = "fake"

    def __init__(self, probe=None, viewport=(1280, 720), change_on_action=True, fail_click=False):
        self.viewport = viewport
        self.frame = png_bytes((30, 40, 50), viewport)
        self.probe = probe if probe is not None else dict(SAFE_PROBE)
        self.info = {"url": "https://example.test/", "title": "Example", "tabs": 1, "dialog": None, "popup": None}
        self.calls: list[tuple] = []
        self.probe_calls: list[tuple] = []
        self.change_on_action = change_on_action
        self.fail_click = fail_click
        self._toggle = False

    async def start(self, playwright=None):
        return None

    async def close(self):
        return None

    async def ensure_started(self, playwright=None):
        return None

    def _change(self):
        if not self.change_on_action:
            return
        self._toggle = not self._toggle
        self.frame = png_bytes((200, 210, 220) if self._toggle else (30, 40, 50), self.viewport)

    async def screenshot_png(self):
        return self.frame

    async def viewport_size(self):
        return self.viewport

    async def click(self, x, y, button="left", clicks=1):
        if self.fail_click:
            raise TargetError("simulated click failure")
        self.calls.append(("click", x, y, button, clicks))
        self._change()

    async def move(self, x, y):
        self.calls.append(("move", x, y))

    async def type_text(self, text):
        self.calls.append(("type", text))
        self._change()

    async def press_key(self, key):
        self.calls.append(("key", key))
        self._change()

    async def scroll(self, direction, amount):
        self.calls.append(("scroll", direction, amount))
        self._change()

    async def drag(self, fx, fy, tx, ty):
        self.calls.append(("drag", fx, fy, tx, ty))
        self._change()

    async def navigate(self, url):
        self.calls.append(("navigate", url))
        self.info["url"] = url
        self._change()
        return f"navigated to {url}"

    async def back(self):
        self.calls.append(("back",))
        self._change()
        return "went back"

    async def new_tab(self):
        self.calls.append(("new_tab",))
        self.info["tabs"] = self.info.get("tabs", 1) + 1
        return "opened new tab"

    async def state(self):
        return dict(self.info)

    async def _next_probe(self):
        p = self.probe
        if isinstance(p, list):
            return dict(p.pop(0)) if p else None
        return dict(p) if p else None

    async def probe_point(self, x, y):
        self.probe_calls.append(("point", x, y))
        return await self._next_probe()

    async def probe_focused(self):
        self.probe_calls.append(("focused",))
        return await self._next_probe()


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
    kw.setdefault("summary", "test action")
    return json.dumps(kw)


def make_orch(cfg, target, brain, approver: ApprovalRecorder | None = None, events: list | None = None):
    events = events if events is not None else []
    approval = (approver or ApprovalRecorder()).manager()
    orch = Orchestrator(cfg, brain=brain, target=target, approval=approval, notify=events.append)
    return orch, events


# ---------------------------------------------------------------------------


async def test_initial_prompt_and_done(cfg, tmp_path):
    target = FakeTarget()
    brain = ScriptedBrain([j(action="done", summary="All finished.")])
    events: list[str] = []
    orch, events = make_orch(cfg, target, brain, events=events)
    outcome = await orch.run("Open example.com and report the heading")
    assert outcome.status == "completed" and outcome.message == "All finished."
    assert outcome.steps == 1
    prompt = brain.prompts[0]
    assert "Open example.com and report the heading" in prompt
    assert "SCREEN RESOLUTION:\n1280x720" in prompt
    assert "Initial step: no action has been executed yet" in prompt
    assert "https://example.test/" in prompt
    shot = brain.screenshots[0]
    assert shot and tmp_path.joinpath("screenshots").exists()
    from PIL import Image

    with Image.open(shot) as im:
        assert im.size == (1280, 720)
    assert any("Task received" in e for e in events)
    assert any("JSON received and validated" in e for e in events)
    assert target.calls == []


async def test_click_then_done_flow_and_logs(cfg):
    target = FakeTarget()
    brain = ScriptedBrain([j(action="click", x=10, y=20, summary="Click search"), j(action="done")])
    orch, events = make_orch(cfg, target, brain)
    outcome = await orch.run("click then finish")
    assert outcome.status == "completed"
    assert target.calls == [("click", 10, 20, "left", 1)]
    assert len(brain.screenshots) == 2
    second = brain.prompts[1]
    assert "clicked" in second and "screen_changed=yes" in second and "url=https://example.test/" in second
    # history + logs on disk
    assert outcome.log_path and outcome.log_path.exists()
    lines = [json.loads(l) for l in outcome.log_path.read_text().splitlines() if l.strip()]
    assert len(lines) == 2 and lines[0]["action"]["action"] == "click" and lines[1]["action"]["action"] == "done"
    summary = cfg.logs_dir / f"{outcome.run_id}_summary.json"
    assert summary.exists()
    assert json.loads(summary.read_text())["outcome"] == "completed"
    assert any("Capturing screenshot" in e for e in events)
    assert any("Executing browser action" in e for e in events)
    assert any("Capturing updated screenshot" in e for e in events)


async def test_no_visible_change_reported(cfg):
    target = FakeTarget(change_on_action=False)
    brain = ScriptedBrain([j(action="move", x=5, y=5), j(action="done")])
    orch, _ = make_orch(cfg, target, brain)
    await orch.run("move only")
    assert "screen_changed=no" in brain.prompts[1]


async def test_error_action_stops_with_reason(cfg):
    target = FakeTarget()
    brain = ScriptedBrain([j(action="error", summary="Blocked", reason="Login wall cannot be passed")])
    orch, _ = make_orch(cfg, target, brain)
    outcome = await orch.run("do something")
    assert outcome.status == "error" and "Login wall" in outcome.message
    assert target.calls == []


async def test_empty_task_rejected(cfg):
    brain = ScriptedBrain([])
    orch, _ = make_orch(cfg, FakeTarget(), brain)
    outcome = await orch.run("   ")
    assert outcome.status == "error" and brain.prompts == []


async def test_invalid_json_is_repaired_without_new_screenshot(cfg):
    target = FakeTarget()
    brain = ScriptedBrain(["I think we should click the button.", j(action="done", summary="ok now")])
    orch, _ = make_orch(cfg, target, brain)
    outcome = await orch.run("task")
    assert outcome.status == "completed" and outcome.steps == 1
    assert len(brain.prompts) == 2
    assert "VALIDATION ERROR" in brain.prompts[1] and "no valid JSON object" in brain.prompts[1]
    assert brain.screenshots[1] is None  # repair turn reuses the screenshot already in the chat


async def test_out_of_bounds_coordinates_trigger_repair(cfg):
    brain = ScriptedBrain([j(action="click", x=5000, y=10), j(action="done")])
    orch, _ = make_orch(cfg, FakeTarget(), brain)
    await orch.run("task")
    assert "outside the screenshot bounds 1280x720" in brain.prompts[1]


async def test_repairs_exhausted_then_consecutive_failures_stop(cfg):
    cfg.max_repairs_per_step = 1
    cfg.max_consecutive_errors = 2
    brain = CallableBrain(lambda prompt, shot: "still not json")
    orch, _ = make_orch(cfg, FakeTarget(), brain)
    outcome = await orch.run("task")
    assert outcome.status == "error"
    assert "consecutive" in outcome.message.lower()
    assert outcome.steps == 2
    assert len(brain.prompts) == 4  # 2 steps x (turn + 1 repair)


async def test_approval_required_approved_then_pending_action_executes_without_second_prompt(cfg):
    target = FakeTarget(probe={"label": "Publish", "role": "button", "placeholder": ""})
    brain = ScriptedBrain([
        j(action="approval_required", summary="Publish the post", approval_reason="The next action will publish a public post."),
        j(action="click", x=100, y=200, summary="Click Publish"),
        j(action="done", summary="Published."),
    ])
    approver = ApprovalRecorder(["1"])
    orch, events = make_orch(cfg, target, brain, approver)
    outcome = await orch.run("prepare and publish a post")
    assert outcome.status == "completed"
    assert approver.requests == 1
    assert "The next action will publish a public post." in approver.text
    assert "Pending action: Publish the post" in approver.text
    assert target.calls == [("click", 100, 200, "left", 1)]
    # prompt after approval tells the model the action is approved
    assert "APPROVED" in brain.prompts[1] and "perform the approved action now" in brain.prompts[1]
    assert outcome.history[0].approval == "granted" and outcome.history[1].approval == "granted"
    # screenshot is not recaptured between approval and the pending action
    assert brain.screenshots[0] == brain.screenshots[1]


async def test_approval_required_rejected_stops_without_executing(cfg):
    target = FakeTarget(probe={"label": "Publish", "placeholder": ""})
    brain = ScriptedBrain([
        j(action="approval_required", summary="Publish the post", approval_reason="Publishing is public."),
        j(action="click", x=100, y=200, summary="Click Publish"),
    ])
    approver = ApprovalRecorder(["2"])
    orch, events = make_orch(cfg, target, brain, approver)
    outcome = await orch.run("publish")
    assert outcome.status == "rejected"
    assert target.calls == []
    assert len(brain.prompts) == 1
    assert outcome.history[-1].approval == "rejected"


async def test_risk_guard_asks_even_if_ai_forgets_approval_and_honours_rejection(cfg):
    for answer, expected in (("1", "completed"), ("2", "rejected")):
        target = FakeTarget(probe={"label": "Delete post", "role": "button", "placeholder": ""})
        brain = ScriptedBrain([j(action="click", x=30, y=40, summary="Click delete"), j(action="done")])
        approver = ApprovalRecorder([answer])
        orch, _ = make_orch(cfg, target, brain, approver)
        outcome = await orch.run("remove my old post")
        assert approver.requests == 1
        assert "Delete post" in approver.text and '"delete"' in approver.text
        if answer == "1":
            assert outcome.status == expected and target.calls == [("click", 30, 40, "left", 1)]
        else:
            assert outcome.status == expected and target.calls == [] and len(brain.prompts) == 1


async def test_safe_click_does_not_ask(cfg):
    target = FakeTarget(probe={"label": "Search", "role": "button", "placeholder": ""})
    approver = ApprovalRecorder(["1"])
    brain = ScriptedBrain([j(action="click", x=30, y=40), j(action="done")])
    orch, _ = make_orch(cfg, target, brain, approver)
    outcome = await orch.run("search")
    assert outcome.status == "completed" and approver.requests == 0


async def test_enter_in_message_field_requires_approval(cfg):
    target = FakeTarget(probe={"label": "", "placeholder": "Write a comment...", "role": "textbox"})
    approver = ApprovalRecorder(["2"])
    brain = ScriptedBrain([j(action="key", key="Enter", summary="Submit comment"), j(action="done")])
    orch, _ = make_orch(cfg, target, brain, approver)
    outcome = await orch.run("comment on the post")
    assert approver.requests == 1 and "message/comment field" in approver.text
    assert outcome.status == "rejected" and target.calls == []


async def test_pending_approval_is_not_reused_for_a_later_unrelated_action(cfg):
    # probe sequence: step 2 lands on a safe element, step 3 on a "Publish" button.
    target = FakeTarget(probe=[dict(SAFE_PROBE), {"label": "Publish", "role": "button", "placeholder": ""}])
    brain = ScriptedBrain([
        j(action="approval_required", summary="Publish the post", approval_reason="Public post."),
        j(action="click", x=10, y=10, summary="safe click"),      # not the pending action -> pending dropped
        j(action="click", x=20, y=20, summary="publish click"),   # risky -> requires a NEW approval
        j(action="done"),
    ])
    approver = ApprovalRecorder(["1", "1"])
    orch, _ = make_orch(cfg, target, brain, approver)
    outcome = await orch.run("publish")
    # approval_required -> approved; the safe click is not the approved pending action, so the
    # pending approval is dropped; the third action is risky and must ask again.
    assert approver.requests == 2
    assert outcome.status == "completed"
    assert [c[:3] for c in target.calls] == [("click", 10, 10), ("click", 20, 20)]


async def test_max_actions_limit(cfg):
    cfg.max_actions = 3
    target = FakeTarget()
    brain = CallableBrain(lambda prompt, shot: j(action="click", x=10, y=10, summary="same click"))
    orch, _ = make_orch(cfg, target, brain)
    outcome = await orch.run("loop forever")
    assert outcome.status == "limit" and "maximum action count reached (3)" in outcome.message
    assert outcome.steps == 3 and len(target.calls) == 3
    assert len(brain.prompts) == 3


async def test_max_duration_limit(cfg):
    cfg.max_duration_s = 0.25
    cfg.settle_ms = 5
    brain = CallableBrain(lambda prompt, shot: j(action="wait", seconds=0.2, summary="wait"))
    orch, _ = make_orch(cfg, FakeTarget(), brain)
    outcome = await orch.run("slow task")
    assert outcome.status == "limit" and "maximum task duration" in outcome.message
    assert outcome.steps >= 1


async def test_consecutive_action_failures_stop(cfg):
    cfg.max_consecutive_errors = 2
    cfg.settle_ms = 5
    brain = CallableBrain(lambda prompt, shot: j(action="click", x=10, y=10))
    orch, _ = make_orch(cfg, FakeTarget(fail_click=True), brain)
    outcome = await orch.run("failing clicks")
    assert outcome.status == "error" and "consecutive action failures" in outcome.message
    assert "simulated click failure" in outcome.message
    assert outcome.steps == 2 and len(brain.prompts) == 2
    assert "FAILED" in brain.prompts[1]


async def test_brain_failure_triggers_recovery_then_succeeds(cfg):
    brain = ScriptedBrain([j(action="done", summary="recovered")], fail_times=1)
    orch, events = make_orch(cfg, FakeTarget(), brain)
    outcome = await orch.run("task")
    assert outcome.status == "completed"
    assert brain.recoveries == 1
    assert any("Recovering the chat session" in e for e in events)


async def test_brain_unavailable_stops_without_api_fallback(cfg):
    cfg.max_brain_recoveries = 2
    brain = ScriptedBrain([], fail_times=99)
    orch, _ = make_orch(cfg, FakeTarget(), brain)
    outcome = await orch.run("task")
    assert outcome.status == "error"
    assert "DeepSeek web chat did not respond" in outcome.message
    assert "instead of switching to an API" in outcome.message
    assert brain.recoveries == 2
    assert len(brain.prompts) == 3


async def test_human_action_needed_is_not_recovered_automatically(cfg):
    class CaptchaBrain(ScriptedBrain):
        async def send(self, prompt, screenshot_path, timeout=None):
            self.prompts.append(prompt)
            raise DeepSeekHumanActionNeeded("DeepSeek is showing a CAPTCHA")

    brain = CaptchaBrain([])
    orch, _ = make_orch(cfg, FakeTarget(), brain)
    outcome = await orch.run("task")
    assert outcome.status == "error" and "CAPTCHA" in outcome.message
    assert brain.recoveries == 0


async def test_repeated_unchanged_action_produces_warning(cfg):
    target = FakeTarget(change_on_action=False)
    responses = [j(action="click", x=10, y=10, summary="same")] * 3 + [j(action="done")]
    brain = ScriptedBrain(responses)
    orch, _ = make_orch(cfg, target, brain)
    outcome = await orch.run("stuck task")
    assert outcome.status == "completed"
    assert "WARNING" not in brain.prompts[1] or "did not visibly change" not in brain.prompts[1]
    assert "WARNING: You have executed this exact action 2 times" in brain.prompts[2]
    assert "did not visibly change" in brain.prompts[2]
    assert "WARNING: You have executed this exact action 3 times" in brain.prompts[3]


async def test_cancel_during_wait_for_brain(cfg):
    target = FakeTarget()
    holder: dict = {}

    async def fn(prompt, shot):
        if len(holder["brain"].prompts) == 1:
            return j(action="click", x=10, y=10)
        holder["orch"].cancel()
        await asyncio.sleep(30)
        return j(action="done")

    brain = CallableBrain(fn)
    orch, _ = make_orch(cfg, target, brain)
    holder.update(brain=brain, orch=orch)
    outcome = await asyncio.wait_for(orch.run("cancel me"), timeout=10)
    assert outcome.status == "cancelled"
    assert "cancelled" in outcome.message.lower()
    assert len(target.calls) == 1


async def test_stop_file_cancels_between_steps(cfg):
    target = FakeTarget()

    def fn(prompt, shot):
        cfg.stop_file.write_text("stop")
        return j(action="click", x=10, y=10)

    brain = CallableBrain(fn)
    orch, _ = make_orch(cfg, target, brain)
    outcome = await orch.run("stop file")
    assert outcome.status == "cancelled"
    # The stop request was noticed before the pending click was executed.
    assert len(brain.prompts) == 1 and target.calls == []


async def test_stale_stop_file_is_ignored(cfg):
    import os
    import time

    cfg.stop_file.write_text("old")
    old = time.time() - 3600
    os.utime(cfg.stop_file, (old, old))
    brain = ScriptedBrain([j(action="done")])
    orch, _ = make_orch(cfg, FakeTarget(), brain)
    outcome = await orch.run("fresh task")
    assert outcome.status == "completed"


async def test_downscaled_screenshot_coordinates_are_scaled_back(tmp_path):
    from conftest import make_cfg

    cfg = make_cfg(tmp_path, max_screenshot_dim=640)
    target = FakeTarget(viewport=(1280, 720))
    brain = ScriptedBrain([j(action="click", x=100, y=90), j(action="done")])
    orch, _ = make_orch(cfg, target, brain)
    outcome = await orch.run("click something")
    assert outcome.status == "completed"
    assert "SCREEN RESOLUTION:\n640x360" in brain.prompts[0]
    assert target.calls == [("click", 200, 180, "left", 1)]
    assert target.probe_calls == [("point", 200, 180)]


async def test_all_non_terminal_actions_dispatch(cfg):
    target = FakeTarget()
    brain = ScriptedBrain([
        j(action="navigate", url="https://example.com/", summary="go to site"),
        j(action="new_tab", summary="new tab"),
        j(action="back", summary="back"),
        j(action="scroll", direction="down", amount=500, summary="scroll"),
        j(action="drag", from_x=10, from_y=20, to_x=100, to_y=120, summary="drag"),
        j(action="type", text="hello world", summary="type"),
        j(action="key", key="ctrl+a", summary="select all"),
        j(action="move", x=7, y=8, summary="hover"),
        j(action="wait", seconds=0.05, summary="wait"),
        j(action="done", summary="all done"),
    ])
    orch, _ = make_orch(cfg, target, brain)
    outcome = await orch.run("do everything")
    assert outcome.status == "completed"
    assert target.calls == [
        ("navigate", "https://example.com/"),
        ("new_tab",),
        ("back",),
        ("scroll", "down", 500),
        ("drag", 10, 20, 100, 120),
        ("type", "hello world"),
        ("key", "Control+a"),
        ("move", 7, 8),
    ]
    # new tab warning surfaces on the following turn
    assert "2 tabs are open" in brain.prompts[2]
    assert "navigated to https://example.com/" in brain.prompts[1]


class RecoveringTarget(FakeTarget):
    """Target whose screenshot fails a given number of times, then recovers."""

    def __init__(self, failures=1, repair=True):
        super().__init__()
        self.fail_captures = failures
        self.repair = repair
        self.recoveries = 0

    async def ensure_started(self, playwright=None):
        self.recoveries += 1
        if self.repair:
            self.fail_captures = 0

    async def screenshot_png(self):
        if self.fail_captures > 0:
            self.fail_captures -= 1
            raise TargetError("target window is gone")
        return await super().screenshot_png()


async def test_target_capture_failure_is_recovered(cfg):
    target = RecoveringTarget(failures=1)
    brain = ScriptedBrain([j(action="click", x=10, y=10), j(action="done")])
    orch, events = make_orch(cfg, target, brain)
    outcome = await orch.run("click after recovery")
    assert outcome.status == "completed"
    assert target.recoveries == 1
    assert target.calls == [("click", 10, 10, "left", 1)]
    assert any("recover" in e.lower() for e in events)


async def test_target_capture_failure_during_action_recovers(cfg):
    target = RecoveringTarget(failures=1)
    brain = ScriptedBrain([j(action="click", x=10, y=10), j(action="done")])
    orch, events = make_orch(cfg, target, brain)
    # First capture succeeds (initial), second capture (post-click) fails once.
    target.fail_captures = 0
    orig = target.screenshot_png
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 2:
            raise TargetError("target window is gone")
        return await orig()

    target.screenshot_png = flaky  # type: ignore[method-assign]
    outcome = await orch.run("click through a flaky capture")
    assert outcome.status == "completed"
    assert target.recoveries == 1
    assert target.calls == [("click", 10, 10, "left", 1)]


async def test_target_capture_permanent_failure_stops_with_error(cfg):
    target = RecoveringTarget(failures=99, repair=False)
    brain = ScriptedBrain([j(action="click", x=10, y=10)])
    orch, _ = make_orch(cfg, target, brain)
    outcome = await orch.run("cannot capture")
    assert outcome.status == "error"
    assert target.recoveries == 1
    assert target.calls == [] and len(brain.prompts) == 0
