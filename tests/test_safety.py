"""Safety tests: deterministic risk guard and approval manager."""

from __future__ import annotations

import pytest

from computer_agent.models.action import parse_action
from computer_agent.safety.approval import ApprovalDecision, ApprovalManager
from computer_agent.safety.risk_guard import assess_action, risky_match


def click(x=10, y=10, summary="s"):
    return parse_action({"action": "click", "x": x, "y": y, "summary": summary})


def key(k, summary="s"):
    return parse_action({"action": "key", "key": k, "summary": summary})


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Publish", "publish"),
        ("Post", "post"),
        ("Send", "send"),
        ("Delete post", "delete"),
        ("Buy now", "buy"),
        ("Place order", "place order"),
        ("Log out", "log out"),
        ("付款", "付款"),
        ("立即支付", "支付"),
        ("发布帖子", "发布"),
    ],
)
def test_risky_labels_detected(label, expected):
    assert risky_match(label) == expected


@pytest.mark.parametrize("label", ["Search", "Next", "Cancel", "Close", "Back", "Followers", "Posts", "Messages", "Compose", "Order history", "Settings", "Home"])
def test_safe_labels_not_flagged(label):
    assert risky_match(label) is None


def test_click_on_risky_element_requires_approval():
    a = assess_action(click(), {"label": "Publish", "role": "button", "tag": "BUTTON", "placeholder": ""})
    assert a.requires_approval and a.matched == "publish"
    assert "Publish" in a.reason


def test_click_on_safe_element_does_not():
    a = assess_action(click(), {"label": "Search", "role": "button", "tag": "BUTTON", "placeholder": ""})
    assert not a.requires_approval


def test_enter_in_message_field_requires_approval():
    a = assess_action(key("Enter"), {"label": "", "placeholder": "What's on your mind?", "tag": "DIV", "role": "textbox"})
    assert a.requires_approval
    a = assess_action(key("Enter"), {"label": "Write a comment...", "placeholder": "", "tag": "DIV", "role": "textbox"})
    assert a.requires_approval


def test_enter_in_search_field_is_fine():
    a = assess_action(key("Enter"), {"label": "", "placeholder": "Search", "tag": "INPUT", "role": None})
    assert not a.requires_approval


def test_non_enter_keys_and_non_click_actions_ignored_by_guard():
    probe = {"label": "Publish", "placeholder": "Message", "tag": "BUTTON", "role": "button"}
    assert not assess_action(key("Tab"), probe).requires_approval
    assert not assess_action(key("Control+a"), probe).requires_approval
    t = parse_action({"action": "type", "text": "hello", "summary": "s"})
    assert not assess_action(t, probe).requires_approval
    w = parse_action({"action": "wait", "seconds": 1, "summary": "s"})
    assert not assess_action(w, probe).requires_approval


def test_guard_disabled_or_missing_probe():
    probe = {"label": "Publish", "placeholder": ""}
    assert not assess_action(click(), probe, enabled=False).requires_approval
    assert not assess_action(click(), None, enabled=True).requires_approval


async def test_approval_manager_user_approves_and_rejects():
    answers = iter(["1"])
    mgr = ApprovalManager(ask=lambda _p: next(answers), print_fn=lambda m: None)
    assert await mgr.request(reason="Publish the post") == ApprovalDecision.APPROVED
    answers = iter(["2"])
    mgr = ApprovalManager(ask=lambda _p: next(answers), print_fn=lambda m: None)
    assert await mgr.request(reason="Delete the file") == ApprovalDecision.REJECTED


async def test_approval_manager_retries_invalid_input_then_accepts():
    answers = iter(["maybe", "dunno", "1"])
    out: list[str] = []
    mgr = ApprovalManager(ask=lambda _p: next(answers), print_fn=out.append)
    assert await mgr.request(reason="Buy item") == ApprovalDecision.APPROVED
    joined = "\n".join(out)
    assert "[APPROVAL REQUIRED]" in joined and "1. Approve" in joined and "2. Reject" in joined
    assert "Please enter 1 (Approve) or 2 (Reject)." in joined


async def test_approval_manager_gives_up_after_three_invalid_answers():
    answers = iter(["huh", "maybe", "what", "1"])
    mgr = ApprovalManager(ask=lambda _p: next(answers), print_fn=lambda m: None)
    assert await mgr.request(reason="r") == ApprovalDecision.REJECTED


async def test_approval_manager_eof_or_interrupt_rejects():
    def boom(_p):
        raise EOFError

    mgr = ApprovalManager(ask=boom, print_fn=lambda m: None)
    assert await mgr.request(reason="r") == ApprovalDecision.REJECTED


async def test_approval_manager_async_ask_and_auto_modes():
    async def ask(_p):
        return "1"

    assert await ApprovalManager(ask=ask, print_fn=lambda m: None).request(reason="r") == ApprovalDecision.APPROVED
    assert await ApprovalManager(auto=True, print_fn=lambda m: None).request(reason="r") == ApprovalDecision.APPROVED
    assert await ApprovalManager(auto=False, print_fn=lambda m: None).request(reason="r") == ApprovalDecision.REJECTED
