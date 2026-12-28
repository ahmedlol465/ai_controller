"""Prompt construction tests."""

from __future__ import annotations

from computer_agent.ai.prompt_builder import (
    SYSTEM_PROMPT,
    build_repair_prompt,
    build_turn_prompt,
)


def test_system_prompt_contains_required_instruction_verbatim():
    required = [
        "You are a visual computer-use agent.",
        "You must return exactly one valid JSON object per response.",
        "Never return explanations, Markdown, or additional text.",
        "Only perform one logical action per response.",
        "Use coordinates based on the supplied screenshot dimensions.",
        "Never assume an action succeeded without observing the next screenshot.",
        "If the task is complete, return done.",
        "If blocked, return error.",
        "If an action requires explicit user approval, return approval_required.",
        "Never invent screen elements or coordinates.",
        "Never bypass authentication, CAPTCHA, security challenges, or website restrictions.",
        "Do not perform sensitive or irreversible actions without user approval.",
    ]
    for line in required:
        assert line in SYSTEM_PROMPT, line
    # Schema must be documented for every action the validator accepts.
    for action in ("click", "type", "key", "scroll", "drag", "move", "wait", "done", "error", "approval_required", "navigate", "back", "new_tab"):
        assert f"- {action}:" in SYSTEM_PROMPT, action
    for key in ("from_x", "approval_reason", "summary", "seconds", "direction"):
        assert key in SYSTEM_PROMPT


def test_turn_prompt_has_all_sections_in_order():
    p = build_turn_prompt(
        task="Open example.com and find the heading.",
        status="clicked (100, 200); screen_changed=yes",
        width=1280,
        height=720,
        url="https://example.com/",
        title="Example Domain",
        history_text="step 1: click - opened link -> OK",
    )
    for chunk in (
        "TASK GOAL:\nOpen example.com and find the heading.",
        "CURRENT STATUS:\nclicked (100, 200); screen_changed=yes",
        "Current browser URL: https://example.com/",
        "CURRENT SCREEN:\nAttached screenshot.",
        "SCREEN RESOLUTION:\n1280x720",
        "RECENT ACTION HISTORY:\nstep 1: click - opened link -> OK",
        "INSTRUCTIONS:\nAnalyze the screenshot and decide the next logical action.",
        "Return exactly one JSON object.",
    ):
        assert chunk in p, chunk
    assert p.index("TASK GOAL:") < p.index("CURRENT STATUS:") < p.index("CURRENT SCREEN:") < p.index("SCREEN RESOLUTION:") < p.index("INSTRUCTIONS:")


def test_turn_prompt_initial_status_and_optional_fields():
    p = build_turn_prompt(task="Do X", status="", width=800, height=600)
    assert "TASK GOAL:\nDo X" in p
    assert "CURRENT STATUS:\nInitial step" in p
    assert "SCREEN RESOLUTION:\n800x600" in p
    assert "Current browser URL" not in p
    assert "RECENT ACTION HISTORY" not in p


def test_prompts_handle_blank_start_page():
    assert "about:blank" in SYSTEM_PROMPT
    p = build_turn_prompt(task="Do X", status="", width=800, height=600, url="about:blank")
    assert "about:blank" in p
    assert 'use "navigate"' in p
    assert "Do not return done just because the browser starts on a blank page." in p


def test_repair_prompt_contains_error():
    p = build_repair_prompt("x: coordinates outside bounds")
    assert "VALIDATION ERROR:\nx: coordinates outside bounds" in p
    assert "Return exactly one corrected JSON object" in p
