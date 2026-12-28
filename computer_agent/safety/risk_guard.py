"""Deterministic safety net that does not rely on the AI's own judgement.

The AI is instructed to return ``approval_required`` before sensitive actions,
but a coordinate-only click gives us no guarantee. Before executing a click (or
an Enter press inside a message-like field) the executor inspects the element
under the pointer in the target browser and matches its accessible label
against a vocabulary of externally visible / irreversible actions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..models.action import Action, ActionName

# Word-boundary matched, case-insensitive. Keep this list focused on genuinely
# risky verbs; "Cancel", "Close", "Search", "Next", "Back" are intentionally absent.
RISKY_VERBS = (
    "publish", "post", "tweet", "share", "send", "submit", "delete", "remove",
    "discard", "buy", "purchase", "pay", "checkout", "transfer",
    "withdraw", "confirm", "approve", "accept", "decline", "reject",
    "subscribe", "unsubscribe", "follow", "unfollow", "invite", "report",
    "block", "revoke", "grant", "donate", "book", "reserve", "apply", "save",
    "update", "change", "allow", "place order", "order now", "submit order",
    "log out", "sign out",
)
RISKY_PATTERNS = [re.compile(rf"\b{re.escape(v)}\b", re.IGNORECASE) for v in RISKY_VERBS]
RISKY_CJK = ("发布", "发送", "提交", "删除", "购买", "支付", "付款", "确认", "分享", "关注", "下单", "转账", "保存", "退出登录")

# Fields in which pressing Enter commonly sends/publishes content.
MESSAGE_FIELD_HINTS = re.compile(
    r"message|comment|reply|chat|e-?mail|tweet|post|what'?s on your mind|write (a|your)|say something|"
    r"description|body|说点什么|写点什么|评论|回复|消息|发消息|动态",
    re.IGNORECASE,
)


@dataclass
class RiskAssessment:
    requires_approval: bool
    reason: str | None = None
    matched: str | None = None


def risky_match(label: str | None) -> str | None:
    """Return the risky verb found in *label*, or None.

    When several verbs match, the earliest one in the label wins (a longer match
    at the same position is preferred, so "Place order" beats a bare "order").
    """
    if not label:
        return None
    best: tuple[int, int, str] | None = None
    for pat in RISKY_PATTERNS:
        m = pat.search(label)
        if m:
            cand = (m.start(), -(m.end() - m.start()), m.group(0).lower())
            if best is None or cand[:2] < best[:2]:
                best = cand
    for word in RISKY_CJK:
        pos = label.find(word)
        if pos >= 0:
            cand = (pos, -len(word), word)
            if best is None or cand[:2] < best[:2]:
                best = cand
    return best[2] if best else None


def assess_action(action: Action, probe: dict | None, *, enabled: bool = True) -> RiskAssessment:
    """Decide whether *action* needs explicit user approval before execution.

    ``probe`` is the executor's description of the element under the pointer
    (click) or the focused element (Enter key):

        {"label": str, "role": str | None, "tag": str | None, "placeholder": str | None}

    It may be ``None`` when probing is unavailable (desktop target); in that case
    only the AI's own ``approval_required`` actions are gated.
    """
    if not enabled or probe is None:
        return RiskAssessment(False)

    label = (probe.get("label") or "").strip()
    placeholder = (probe.get("placeholder") or "").strip()

    if action.action == ActionName.CLICK:
        hit = risky_match(label)
        if hit:
            return RiskAssessment(
                True,
                reason=f'The element at ({action.x}, {action.y}) is labelled "{label[:120]}", which looks like a sensitive action ("{hit}").',
                matched=hit,
            )

    if action.action == ActionName.KEY and action.key:
        key = action.key.split("+")[-1].lower()
        if key in ("enter", "return"):
            hit = risky_match(label) or risky_match(placeholder)
            if hit or MESSAGE_FIELD_HINTS.search(f"{label} {placeholder}"):
                why = f'matching "{hit}"' if hit else "being a message/comment field"
                return RiskAssessment(
                    True,
                    reason=f'Pressing Enter here focuses "{label or placeholder}" and looks like it may send or publish content ({why}).',
                    matched=hit or "enter-in-message-field",
                )

    return RiskAssessment(False)
