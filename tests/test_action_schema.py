"""Phase 2 tests: strict Pydantic action schema validation."""

from __future__ import annotations

import pytest

from computer_agent.models.action import (
    Action,
    ActionName,
    ActionValidationError,
    is_valid_key,
    normalize_key,
    parse_action,
)


def full_click(**over):
    d = {
        "action": "click", "x": 420, "y": 310, "button": "left", "clicks": 1,
        "text": None, "key": None, "direction": None, "amount": None,
        "from_x": None, "from_y": None, "to_x": None, "to_y": None,
        "seconds": None, "summary": "Clicked the search field.", "reason": None,
    }
    d.update(over)
    return d


def test_full_protocol_click_is_valid():
    a = parse_action(full_click())
    assert a.action == ActionName.CLICK
    assert (a.x, a.y, a.button, a.clicks) == (420, 310, "left", 1)
    a.check_bounds(1280, 720)


def test_minimal_click_gets_defaults():
    a = parse_action({"action": "click", "x": 5, "y": 6, "summary": "s"})
    assert a.button == "left" and a.clicks == 1


def test_approval_example_from_spec_is_valid():
    a = parse_action({"action": "approval_required", "summary": "Publish post", "approval_reason": "The next action will publish a public post."})
    assert a.action == ActionName.APPROVAL_REQUIRED
    assert a.approval_reason == "The next action will publish a public post."


@pytest.mark.parametrize("field", ["action", "summary"])
def test_required_keys_missing(field):
    d = full_click()
    del d[field]
    with pytest.raises(ActionValidationError) as ei:
        parse_action(d)
    assert any(field in e for e in ei.value.errors)


def test_unknown_action_rejected():
    with pytest.raises(ActionValidationError) as ei:
        parse_action(full_click(action="explode"))
    assert "action" in ei.value.errors[0]


def test_extra_field_rejected():
    with pytest.raises(ActionValidationError):
        parse_action(full_click(command="rm -rf /"))


def test_non_dict_rejected():
    for bad in (["click"], "click", 42, None):
        with pytest.raises(ActionValidationError):
            parse_action(bad)  # type: ignore[arg-type]


def test_click_missing_coordinates():
    with pytest.raises(ActionValidationError) as ei:
        parse_action({"action": "click", "summary": "s"})
    assert "missing x, y" in ei.value.errors[0]


def test_click_bad_button_and_clicks():
    with pytest.raises(ActionValidationError):
        parse_action(full_click(button="thumb"))
    for bad in (0, 4, -1):
        with pytest.raises(ActionValidationError):
            parse_action(full_click(clicks=bad))
    with pytest.raises(ActionValidationError):
        parse_action(full_click(clicks="2"))


def test_coordinates_must_be_ints():
    with pytest.raises(ActionValidationError):
        parse_action(full_click(x=10.5))
    with pytest.raises(ActionValidationError):
        parse_action(full_click(x="10"))


def test_coordinate_bounds():
    a = parse_action(full_click(x=1279, y=719))
    a.check_bounds(1280, 720)
    for bad in ({"x": 1280, "y": 10}, {"x": -1, "y": 10}, {"x": 10, "y": 720}):
        with pytest.raises(ActionValidationError) as ei:
            parse_action(full_click(**bad)).check_bounds(1280, 720)
        assert "outside the screenshot bounds" in ei.value.errors[0]


def test_type_requires_text_and_length_limit():
    a = parse_action({"action": "type", "text": "hello", "summary": "s"})
    assert a.text == "hello"
    for bad in ("", "   ", None):
        with pytest.raises(ActionValidationError):
            parse_action({"action": "type", "text": bad, "summary": "s"})
    with pytest.raises(ActionValidationError):
        parse_action({"action": "type", "text": "x" * 4001, "summary": "s"})
    with pytest.raises(ActionValidationError):
        parse_action({"action": "type", "text": "x" * 100, "summary": "s"}, max_text_len=50)


def test_key_normalization_and_validation():
    assert normalize_key("enter") == "Enter"
    assert normalize_key("Esc") == "Escape"
    assert normalize_key("ctrl+a") == "Control+a"
    assert normalize_key("CTRL+SHIFT+T") == "Control+Shift+t"  # Shift+t types uppercase T
    assert normalize_key("cmd+ArrowLeft") == "Meta+ArrowLeft"
    assert normalize_key(" ") == "Space"
    assert normalize_key("a") == "a"
    assert normalize_key("CTRL+A") == "Control+a"
    assert normalize_key("a") != "A"  # "A" would mean Shift+a in Playwright
    a = parse_action({"action": "key", "key": "ctrl+l", "summary": "focus address bar"})
    assert a.key == "Control+l"
    assert parse_action({"action": "key", "key": "F5", "summary": "reload"}).key == "F5"
    for bad in ("", "Banana", "Hyper+a", "Control+", "Ctrl+Shift+", None):
        with pytest.raises(ActionValidationError):
            parse_action({"action": "key", "key": bad, "summary": "s"})
    assert is_valid_key("Control+a") and not is_valid_key("Control+Banana")


def test_scroll_validation_and_default():
    a = parse_action({"action": "scroll", "direction": "down", "summary": "s"})
    assert a.amount == 400
    a = parse_action({"action": "scroll", "direction": "UP", "amount": 1200, "summary": "s"})
    assert a.direction == "up" and a.amount == 1200
    for over in ({"direction": None}, {"direction": "diagonal"}, {"direction": "down", "amount": 0}, {"direction": "down", "amount": 5001}):
        with pytest.raises(ActionValidationError):
            parse_action({"action": "scroll", "summary": "s", **over})


def test_drag_requires_all_points():
    a = parse_action({"action": "drag", "from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4, "summary": "s"})
    assert (a.from_x, a.to_y) == (1, 4)
    with pytest.raises(ActionValidationError) as ei:
        parse_action({"action": "drag", "from_x": 1, "from_y": 2, "to_x": 3, "summary": "s"})
    assert "to_y" in ei.value.errors[0]
    with pytest.raises(ActionValidationError):
        parse_action({"action": "drag", "from_x": 1, "from_y": 2, "to_x": 2000, "to_y": 4, "summary": "s"}).check_bounds(1280, 720)


def test_move_validation():
    a = parse_action({"action": "move", "x": 1, "y": 2, "summary": "s"})
    assert a.action == ActionName.MOVE
    with pytest.raises(ActionValidationError):
        parse_action({"action": "move", "summary": "s"})


def test_wait_validation():
    a = parse_action({"action": "wait", "seconds": 2, "summary": "s"})
    assert a.seconds == 2.0
    a = parse_action({"action": "wait", "seconds": 0.25, "summary": "s"})
    assert a.seconds == 0.25
    for bad in (None, 0, -1, 31, "2"):
        with pytest.raises(ActionValidationError):
            parse_action({"action": "wait", "seconds": bad, "summary": "s"})


def test_done_error_approval_requirements():
    assert parse_action({"action": "done", "summary": "finished"}).action == ActionName.DONE
    with pytest.raises(ActionValidationError):
        parse_action({"action": "done", "summary": ""})
    with pytest.raises(ActionValidationError) as ei:
        parse_action({"action": "error", "summary": "blocked"})
    assert "reason" in ei.value.errors[0]
    assert parse_action({"action": "error", "summary": "blocked", "reason": "login wall"}).reason == "login wall"
    with pytest.raises(ActionValidationError) as ei:
        parse_action({"action": "approval_required", "summary": "publish"})
    assert "approval_reason" in ei.value.errors[0]


def test_navigate_url_restrictions():
    assert parse_action({"action": "navigate", "url": "https://example.com/x", "summary": "s"}).url == "https://example.com/x"
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "ftp://example.com", "example.com", "", None, "data:text/html,hi"):
        with pytest.raises(ActionValidationError):
            parse_action({"action": "navigate", "url": bad, "summary": "s"})


def test_signature_distinguishes_actions():
    a = parse_action(full_click())
    b = parse_action(full_click(summary="different summary"))
    c = parse_action(full_click(x=421))
    assert a.signature() == b.signature()
    assert a.signature() != c.signature()


def test_action_model_forbids_arbitrary_python_or_shell_fields():
    with pytest.raises(ActionValidationError):
        parse_action({"action": "type", "text": "x", "summary": "s", "python": "__import__('os').system('id')"})
    assert "python" not in Action.model_fields
