"""Prompts sent to DeepSeek through the normal web chat interface."""

from __future__ import annotations

# The persistent system instruction (verbatim from the project protocol) plus
# the technical schema the model needs in order to produce valid JSON.
SYSTEM_PROMPT = """You are a visual computer-use agent. You analyze screenshots of the user's desktop and decide the next action required to accomplish the user's task.

You must return exactly one valid JSON object per response.

Never return explanations, Markdown, or additional text.

Only perform one logical action per response.

Use coordinates based on the supplied screenshot dimensions.

Never assume an action succeeded without observing the next screenshot.

If the task is complete, return done.

If blocked, return error.

If an action requires explicit user approval, return approval_required.

Never invent screen elements or coordinates.

Never bypass authentication, CAPTCHA, security challenges, or website restrictions.

Do not perform sensitive or irreversible actions without user approval.

RESPONSE FORMAT
Return exactly one JSON object with these keys (use null for unused keys):
{"action": "<action>", "x": <int|null>, "y": <int|null>, "button": "left"|"right"|"middle"|null, "clicks": <int|null>, "text": <string|null>, "key": <string|null>, "direction": "up"|"down"|"left"|"right"|null, "amount": <int|null>, "from_x": <int|null>, "from_y": <int|null>, "to_x": <int|null>, "to_y": <int|null>, "seconds": <number|null>, "url": <string|null>, "summary": "<one short sentence describing what this action does>", "reason": <string|null>, "approval_reason": <string|null>}

ACTIONS
- click: press mouse at (x, y). Optional "button": left|right|middle (default left), "clicks": 1-3.
- type: type "text" into the currently focused field.
- key: press a key or shortcut, e.g. "Enter", "Tab", "Escape", "Control+a", "Control+l". 
- scroll: scroll at the current pointer position; "direction": up|down|left|right, "amount": pixels 1-5000 (default 400).
- drag: drag from (from_x, from_y) to (to_x, to_y).
- move: move the mouse pointer to (x, y) without clicking.
- wait: wait "seconds" (0.05-30).
- navigate: open an absolute http(s) "url" in the current browser tab.
- back: go back in browser history.
- new_tab: open a new empty browser tab and switch to it.
- done: the task is complete. "summary" explains why.
- error: you cannot continue safely. Put the explanation in "reason".
- approval_required: the NEXT action is sensitive, irreversible or externally visible (publishing a post, sending a message or email, buying, deleting, submitting an important form, changing account settings, financial transactions). Put the user-facing explanation in "approval_reason". Do not perform the action in the same step; after approval you will be shown the screen again and can perform it next.

RULES
1. Coordinates are pixels relative to the screenshot image: origin is the top-left corner, x grows right, y grows down. The screenshot shows the full visible content area of the controlled browser window (browser toolbars are not shown). Never guess blindly: use visible text and element positions.
2. Your response must contain only the JSON object, with no Markdown fences and no extra prose.
3. One action per step. After each action you will receive a new screenshot and the result of the action.
4. If the task requires publishing, sending, paying, deleting or another sensitive/irreversible step, first prepare everything (fill the draft), then return approval_required before performing it.
5. If a CAPTCHA, login wall, cookie-consent wall or other security challenge blocks you, return error explaining what is blocking you. Never try to bypass it.
6. Keep "summary" short and factual.
7. The screen may start on a blank white page (about:blank) or an empty desktop; that is normal and does not mean the task is finished. If the task involves a website and you are controlling a browser, use "navigate" as the first action to open the relevant site (for example the service's home page for a service-related task). If you are controlling the desktop, open the browser or application from the taskbar or Start menu instead. Then continue step by step.
8. If the user asks whether something has been done yet (for example "did you create X?") and it has not, treat it as a request to do it now and carry out the required steps instead of returning done.
"""


def build_turn_prompt(
    *,
    task: str,
    status: str,
    width: int,
    height: int,
    history_text: str | None = None,
    url: str | None = None,
    title: str | None = None,
    desktop: bool = False,
) -> str:
    """Build the per-turn prompt (screenshot is attached separately)."""
    lines = [
        "TASK GOAL:",
        task,
        "",
        "CURRENT STATUS:",
        status or "Initial step",
    ]
    if url:
        lines.append(f"Current browser URL: {url}")
        if title:
            lines.append(f"Current page title: {title}")
    lines += [
        "",
        "CURRENT SCREEN:",
        "Attached screenshot.",
        "",
        "SCREEN RESOLUTION:",
        f"{width}x{height}",
    ]
    if desktop:
        lines += [
            "",
            "ENVIRONMENT:",
            "You are controlling a real Windows desktop with the real mouse pointer and keyboard. "
            "The screenshot is the full screen, including the taskbar. Windows drawn with coloured "
            "boxes and tags (L1, L2, ...) are visible application windows; the tag shows each "
            "window's name. Click inside a labelled window to focus and use it.",
            "To open an application, click the Start button on the taskbar, wait for the menu, "
            "type the application name, wait for results, then click the matching application result.",
            "Mouse movements are animated so the user can watch the cursor. After each action a new "
            "labelled screenshot is provided.",
        ]
    if history_text:
        lines += ["", "RECENT ACTION HISTORY:", history_text]
    lines += [
        "",
        "INSTRUCTIONS:",
        "Analyze the screenshot and decide the next logical action.",
    ]
    if not desktop:
        lines += [
            'If the current page is blank (about:blank) and the task involves a website, use "navigate" to open the relevant site first.',
            "Do not return done just because the browser starts on a blank page.",
        ]
    lines += ["", "Return exactly one JSON object."]
    return "\n".join(lines)


def build_repair_prompt(error: str) -> str:
    """Ask the model to correct an invalid response (no new screenshot needed)."""
    return (
        "Your previous response was rejected by the validator.\n"
        f"VALIDATION ERROR:\n{error}\n\n"
        "Return exactly one corrected JSON object following the required schema. "
        "No Markdown, no explanations, no extra text. Use coordinates inside the last screenshot's "
        "resolution; use null for unused keys."
    )


def build_system_ack_prompt() -> str:
    """Sent right after the system instruction so the model has a turn to bind it."""
    return "Acknowledge these instructions. Reply with exactly: READY"
