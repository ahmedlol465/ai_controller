"""Phase 2 tests: extracting and validating JSON from model responses."""

from __future__ import annotations

import json

from computer_agent.ai.response_parser import parse_response

CLICK = {"action": "click", "x": 420, "y": 310, "summary": "Clicked the search field."}


def test_plain_json():
    r = parse_response(json.dumps(CLICK), width=1280, height=720)
    assert r.ok and r.action.action.value == "click"
    assert (r.action.x, r.action.y) == (420, 310)


def test_json_inside_markdown_fence_with_prose():
    text = "Here is my decision:\n```json\n" + json.dumps(CLICK, indent=2) + "\n```\nHope this helps!"
    r = parse_response(text, width=1280, height=720)
    assert r.ok and r.action.x == 420


def test_json_with_braces_inside_strings():
    data = {"action": "type", "text": 'He said {"weird": "} not json {"', "summary": "typed {braces}"}
    r = parse_response("blah " + json.dumps(data) + " trailing {not json}", width=1280, height=720)
    assert r.ok
    assert r.action.text == data["text"]


def test_multiple_objects_prefers_last_action_object():
    sample = {"action": "done", "summary": "example only"}
    real = {"action": "click", "x": 10, "y": 20, "summary": "real"}
    text = f"Schema example: {json.dumps(sample)}\nFinal answer: {json.dumps(real)}"
    r = parse_response(text, width=1280, height=720)
    assert r.ok and r.action.action.value == "click" and r.action.x == 10


def test_malformed_json_is_rejected():
    r = parse_response('{"action": "click", "x": 10, "y": 20, "summary": "broken"', width=1280, height=720)
    assert not r.ok
    assert "no valid JSON object" in r.error


def test_empty_and_prose_only():
    for text in ("", "   ", "I think you should click the button at 100, 200."):
        r = parse_response(text)
        assert not r.ok and r.error


def test_missing_keys_reported():
    r = parse_response('{"action": "click", "x": 10, "summary": "no y"}', width=1280, height=720)
    assert not r.ok
    assert "y" in r.error


def test_invalid_coordinates_reported_with_bounds():
    r = parse_response(json.dumps({"action": "click", "x": 5000, "y": 10, "summary": "bad"}), width=1280, height=720)
    assert not r.ok
    assert "outside the screenshot bounds 1280x720" in r.error


def test_negative_coordinates_rejected():
    r = parse_response(json.dumps({"action": "click", "x": -5, "y": 10, "summary": "bad"}), width=1280, height=720)
    assert not r.ok


def test_unexpected_action_rejected():
    r = parse_response(json.dumps({"action": "shell", "summary": "run rm"}), width=1280, height=720)
    assert not r.ok
    assert "action" in r.error


def test_wrong_types_rejected():
    r = parse_response(json.dumps({"action": "click", "x": "420", "y": 310, "summary": "str coord"}), width=1280, height=720)
    assert not r.ok


def test_no_bounds_check_without_dimensions():
    r = parse_response(json.dumps({"action": "click", "x": 5000, "y": 10, "summary": "no dims"}))
    assert r.ok


def test_repair_style_error_messages_are_specific():
    r = parse_response(json.dumps({"action": "scroll", "direction": "sideways", "summary": "s"}), width=800, height=600)
    assert not r.ok and "direction" in r.error
