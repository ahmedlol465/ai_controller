"""Extension target tests: real localhost WebSocket bridge + scripted extension client.

The Firefox extension itself is exercised live in the browser; these tests cover
the Python side (handshake, token/origin checks, request/response, reconnect,
screenshot decoding, command mapping).
"""

from __future__ import annotations

import asyncio
import base64
import json

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from computer_agent.automation.errors import TargetClosedError, TargetError
from computer_agent.automation.extension_target import ExtensionTarget
from conftest import make_cfg, png_bytes

TOKEN = "test-token"
PNG = png_bytes((10, 20, 30), (64, 48))
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode()


class FakeExtension:
    """Speaks the extension protocol over a real WebSocket connection."""

    def __init__(self, ws, replies=None, *, token=TOKEN, hello=True):
        self.ws = ws
        self.replies = replies or {}
        self.received: list[dict] = []
        self.token = token
        self._task = None
        if hello:
            self._task = asyncio.create_task(self._run())

    async def _run(self):
        try:
            await self.ws.send(json.dumps({"event": "hello", "token": self.token, "version": "test"}))
            async for raw in self.ws:
                msg = json.loads(raw)
                if "id" not in msg:
                    continue
                self.received.append(msg)
                handler = self.replies.get(msg["cmd"])
                if handler is None:
                    reply = {"id": msg["id"], "ok": True, "result": {}}
                else:
                    out = handler(msg.get("args") or {})
                    if asyncio.iscoroutine(out):
                        out = await out
                    reply = {"id": msg["id"], **out}
                await self.ws.send(json.dumps(reply))
        except (ConnectionClosed, asyncio.CancelledError):
            pass

    async def close(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except BaseException:  # noqa: BLE001
                pass
        try:
            await self.ws.close()
        except Exception:  # noqa: BLE001
            pass


DEFAULT_REPLIES = {
    "ensure": lambda a: {"ok": True, "result": {"tabId": 1, "url": a.get("start_url", ""), "title": "Start"}},
    "state": lambda a: {"ok": True, "result": {"url": "https://example.com/", "title": "Example", "tabs": 2, "viewport": {"width": 800, "height": 600, "dpr": 1}}},
    "viewport": lambda a: {"ok": True, "result": {"width": 800, "height": 600, "dpr": 1}},
    "screenshot": lambda a: {"ok": True, "result": {"data_url": DATA_URL}},
    "probe_point": lambda a: {"ok": True, "result": {"label": "Publish | button", "tag": "BUTTON", "role": "button", "placeholder": "", "id": "pub"}},
    "probe_focused": lambda a: {"ok": True, "result": {"label": "Type here", "tag": "INPUT", "role": None, "placeholder": "Type here", "id": "f"}},
    "navigate": lambda a: {"ok": True, "result": {"url": a["url"], "title": "Navigated"}},
    "back": lambda a: {"ok": True, "result": {"url": "https://example.com/", "title": "Example"}},
    "new_tab": lambda a: {"ok": True, "result": {"tabId": 2, "url": "about:blank", "tabs": 3}},
    "click": lambda a: {"ok": True, "result": {"tag": "BUTTON", "id": "b", "text": "OK"}},
    "type": lambda a: {"ok": True, "result": {"tag": "INPUT", "valueLength": len(a.get("text", ""))}},
    "key": lambda a: {"ok": True, "result": {"key": a.get("key")}},
    "scroll": lambda a: {"ok": True, "result": {"scrollY": 400}},
    "drag": lambda a: {"ok": True, "result": {}},
    "move": lambda a: {"ok": True, "result": {}},
}


async def connect_ws(target, *, origin=None):
    return await connect(f"ws://127.0.0.1:{target.port}/", origin=origin, proxy=None)


async def close_quietly(ws):
    try:
        await ws.close()
    except Exception:  # noqa: BLE001
        pass


async def connected_target(tmp_path, replies=None, **target_kwargs):
    cfg = make_cfg(tmp_path)
    target = ExtensionTarget(cfg, port=0, token=TOKEN, **target_kwargs)
    await target.start_bridge()
    ws = await connect_ws(target)
    fake = FakeExtension(ws, replies if replies is not None else dict(DEFAULT_REPLIES))
    await target.wait_connected(timeout=5)
    return target, fake


# --------------------------------------------------------------------------- tests


async def test_start_waits_for_extension_and_opens_tab(tmp_path):
    cfg = make_cfg(tmp_path, target_start_url="https://example.com/")
    target = ExtensionTarget(cfg, port=0, token=TOKEN)
    start_task = asyncio.create_task(target.start())
    for _ in range(100):
        if target._server is not None:
            break
        await asyncio.sleep(0.02)
    assert target.port > 0
    ws = await connect_ws(target)
    fake = FakeExtension(ws, dict(DEFAULT_REPLIES))
    try:
        await asyncio.wait_for(start_task, timeout=5)
        assert fake.received and fake.received[0]["cmd"] == "ensure"
        assert fake.received[0]["args"]["start_url"] == "https://example.com/"
    finally:
        await fake.close()
        await target.close()


async def test_timeout_waiting_for_extension(tmp_path):
    cfg = make_cfg(tmp_path, extension_connect_timeout_s=0.15)
    target = ExtensionTarget(cfg, port=0, token=TOKEN)
    with pytest.raises(TargetError, match="did not connect"):
        await target.start()
    await target.close()


async def test_screenshot_state_and_viewport(tmp_path):
    target, fake = await connected_target(tmp_path)
    try:
        png = await target.screenshot_png()
        assert png == PNG
        assert await target.viewport_size() == (800, 600)
        st = await target.state()
        assert st["url"] == "https://example.com/" and st["title"] == "Example"
        assert st["tabs"] == 2 and st["dialog"] is None
        assert target.kind == "extension"
    finally:
        await fake.close()
        await target.close()


async def test_actions_are_mapped_to_extension_commands(tmp_path):
    target, fake = await connected_target(tmp_path)
    try:
        await target.click(12, 34, button="right", clicks=2)
        await target.move(5, 6)
        await target.drag(1, 2, 3, 4)
        await target.scroll("down", 450)
        await target.type_text("hello")
        await target.press_key("Control+a")
        msg = await target.navigate("https://example.com/page")
        assert "example.com/page" in msg or "navigated" in msg
        msg = await target.back()
        assert "went back" in msg
        msg = await target.new_tab()
        assert "new tab" in msg and "3 tabs" in msg
        p = await target.probe_point(100, 200)
        assert p and p["label"].startswith("Publish")
        f = await target.probe_focused()
        assert f and f["placeholder"] == "Type here"
    finally:
        await fake.close()
        await target.close()

    cmds = {m["cmd"]: m["args"] for m in fake.received}
    assert cmds["click"] == {"x": 12, "y": 34, "button": "right", "clicks": 2}
    assert cmds["move"] == {"x": 5, "y": 6}
    assert cmds["drag"] == {"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4}
    assert cmds["scroll"] == {"direction": "down", "amount": 450}
    assert cmds["type"] == {"text": "hello"}
    assert cmds["key"] == {"key": "Control+a"}
    assert cmds["navigate"] == {"url": "https://example.com/page"}
    assert cmds["probe_point"] == {"x": 100.0, "y": 200.0}
    assert "back" in cmds and "new_tab" in cmds and "probe_focused" in cmds


async def test_request_without_extension_raises(tmp_path):
    cfg = make_cfg(tmp_path)
    target = ExtensionTarget(cfg, port=0, token=TOKEN)
    await target.start_bridge()
    try:
        with pytest.raises(TargetClosedError):
            await target.screenshot_png()
    finally:
        await target.close()


async def test_wrong_token_is_rejected(tmp_path):
    cfg = make_cfg(tmp_path)
    target = ExtensionTarget(cfg, port=0, token=TOKEN)
    await target.start_bridge()
    ws = await connect_ws(target)
    try:
        await ws.send(json.dumps({"event": "hello", "token": "wrong"}))
        with pytest.raises(ConnectionClosed):
            await ws.recv()
        await asyncio.sleep(0.05)
        assert target._ws is None and not target._connected.is_set()
    finally:
        await close_quietly(ws)
        await target.close()


async def test_command_before_hello_is_rejected(tmp_path):
    cfg = make_cfg(tmp_path)
    target = ExtensionTarget(cfg, port=0, token=TOKEN)
    await target.start_bridge()
    ws = await connect_ws(target)
    try:
        await ws.send(json.dumps({"id": 1, "cmd": "ping", "args": {}}))
        with pytest.raises(ConnectionClosed):
            await ws.recv()
        assert target._ws is None
    finally:
        await close_quietly(ws)
        await target.close()


async def test_web_origin_is_rejected(tmp_path):
    cfg = make_cfg(tmp_path)
    target = ExtensionTarget(cfg, port=0, token=TOKEN)
    await target.start_bridge()
    ws = await connect_ws(target, origin="https://evil.example")
    try:
        with pytest.raises(ConnectionClosed):
            await ws.send(json.dumps({"event": "hello", "token": TOKEN}))
            await ws.recv()
        await asyncio.sleep(0.05)
        assert target._ws is None
    finally:
        await close_quietly(ws)
        await target.close()


async def test_extension_origin_is_accepted(tmp_path):
    cfg = make_cfg(tmp_path)
    target = ExtensionTarget(cfg, port=0, token=TOKEN)
    await target.start_bridge()
    ws = await connect_ws(target, origin="moz-extension://abc-123")
    fake = FakeExtension(ws, dict(DEFAULT_REPLIES))
    try:
        await target.wait_connected(timeout=5)
        assert (await target.viewport_size()) == (800, 600)
    finally:
        await fake.close()
        await target.close()


async def test_command_error_becomes_target_error(tmp_path):
    replies = dict(DEFAULT_REPLIES)
    replies["click"] = lambda a: {"ok": False, "error": "content script not available"}
    target, fake = await connected_target(tmp_path, replies)
    try:
        with pytest.raises(TargetError, match="content script not available"):
            await target.click(1, 2)
    finally:
        await fake.close()
        await target.close()


async def test_command_timeout(tmp_path):
    async def slow(_args):
        await asyncio.sleep(0.7)
        return {"ok": True, "result": {}}

    replies = dict(DEFAULT_REPLIES)
    replies["move"] = slow
    target, fake = await connected_target(tmp_path, replies)
    try:
        with pytest.raises(TargetError, match="did not answer 'move'"):
            await target.request("move", timeout=0.15, x=1, y=2)
        # The bridge is still usable afterwards.
        assert await target.viewport_size() == (800, 600)
    finally:
        await fake.close()
        await target.close()


async def test_disconnect_and_reconnect(tmp_path):
    target, fake = await connected_target(tmp_path)
    try:
        await fake.close()
        for _ in range(100):
            if target._ws is None:
                break
            await asyncio.sleep(0.02)
        assert target._ws is None
        with pytest.raises(TargetClosedError):
            await target.screenshot_png()

        ws = await connect_ws(target)
        fake2 = FakeExtension(ws, dict(DEFAULT_REPLIES))
        await target.wait_connected(timeout=5)
        await target.ensure_started()
        assert fake2.received and fake2.received[-1]["cmd"] == "ensure"
        assert await target.viewport_size() == (800, 600)
        await fake2.close()
    finally:
        await target.close()
