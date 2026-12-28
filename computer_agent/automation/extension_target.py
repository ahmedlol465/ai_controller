"""Target adapter that drives the user's normal Firefox through a WebExtension.

The extension connects back to a localhost WebSocket bridge and executes tab
commands (activate, capture, navigate) plus page commands (click/type/key/...)
in the user's own browser profile. That means the target browser has the user's
real cookies, local storage and signed-in accounts - no separate profile.

DeepSeek still runs in its own Playwright browser; screenshots always come from
this target adapter only. The bridge is bound to 127.0.0.1 and requires the
token from ``extension/config.json`` (which is also bundled into the extension).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..config import Config
from .errors import TargetClosedError, TargetError

try:
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed
except ImportError as exc:  # pragma: no cover - dependency is in requirements.txt
    serve = None  # type: ignore[assignment]
    ConnectionClosed = Exception  # type: ignore[misc,assignment]
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None

log = logging.getLogger(__name__)

DEFAULT_TOKEN = "computer-agent-local-v1"
DEFAULT_PORT = 8766


class ExtensionTarget:
    """Same interface as :class:`BrowserTarget`, backed by the user's Firefox."""

    kind = "extension"

    def __init__(
        self,
        cfg: Config,
        *,
        notify: Any = None,
        port: int | None = None,
        token: str | None = None,
        log_: logging.Logger | None = None,
    ):
        self.cfg = cfg
        self.log = log_ or log
        self.notify = notify or (lambda msg: print(msg, flush=True))
        file_token, file_port = self._read_extension_config(cfg)
        self._token = token or file_token
        self._requested_port = file_port if port is None else port
        self._port = self._requested_port
        self._server: Any = None
        self._ws: Any = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._connected = asyncio.Event()
        self._lock = asyncio.Lock()
        self._closing = False

    # ------------------------------------------------------------------ config
    @staticmethod
    def _read_extension_config(cfg: Config) -> tuple[str, int]:
        path = Path(cfg.base_dir) / "extension" / "config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return DEFAULT_TOKEN, DEFAULT_PORT
        token = str(data.get("token") or DEFAULT_TOKEN)
        port = DEFAULT_PORT
        try:
            port = urlparse(str(data.get("ws_url") or "")).port or DEFAULT_PORT
        except ValueError:
            pass
        return token, port

    @property
    def port(self) -> int:
        return self._port

    # ------------------------------------------------------------------ lifecycle
    async def start_bridge(self) -> None:
        """Start the localhost WebSocket server (does not wait for the extension)."""
        if self._server is not None:
            return
        if serve is None:  # pragma: no cover
            raise TargetError(
                "the 'websockets' package is required for extension mode: pip install websockets"
            )
        try:
            self._server = await serve(
                self._handle,
                "127.0.0.1",
                self._requested_port,
                max_size=16 * 1024 * 1024,
                ping_interval=20,
                ping_timeout=20,
            )
        except OSError as exc:
            raise TargetError(
                f"could not start the extension bridge on 127.0.0.1:{self._requested_port} "
                f"({exc}). Close whatever is using that port or edit extension/config.json."
            ) from exc
        try:
            self._port = self._server.sockets[0].getsockname()[1]
        except Exception:  # noqa: BLE001
            self._port = self._requested_port
        self.log.info("Extension bridge listening on 127.0.0.1:%d", self._port)

    async def wait_connected(self, timeout: float | None = None) -> None:
        timeout = self.cfg.extension_connect_timeout_s if timeout is None else timeout
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise TargetError(
                "the Computer Agent Bridge extension did not connect within "
                f"{timeout:.0f}s. Load the extension from the project's extension/ folder "
                "into your normal Firefox (about:debugging -> Load Temporary Add-on, or "
                "install the signed-off .xpi), keep Firefox open, then retry. "
                "The agent never opens a separate profile in extension mode."
            ) from exc

    async def start(self, playwright: Any = None) -> None:
        await self.start_bridge()
        self.notify(
            "[INFO] Waiting for the Computer Agent Bridge extension in your normal Firefox "
            "(extension/ folder; keep Firefox open)..."
        )
        await self.wait_connected()
        await self.request("ensure", start_url=self.cfg.target_start_url, timeout=30.0)
        self.notify("[INFO] Firefox extension target is ready (using your normal browser session).")

    async def ensure_started(self, playwright: Any = None) -> None:
        if self._server is None:
            await self.start(playwright)
            return
        if self._ws is None:
            await self.wait_connected(timeout=30.0)
        await self.request("ensure", start_url=self.cfg.target_start_url, timeout=30.0)

    async def close(self) -> None:
        self._closing = True
        ws, self._ws = self._ws, None
        self._connected.clear()
        if ws is not None:
            try:
                await ws.close(code=1001, reason="agent shutting down")
            except Exception:  # noqa: BLE001
                pass
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        self._server = None
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(TargetClosedError("extension target closed"))
        self._pending.clear()
        self._closing = False

    # ------------------------------------------------------------------ bridge
    async def _handle(self, ws: Any) -> None:
        origin = None
        try:
            origin = ws.request.headers.get("Origin")
        except Exception:  # noqa: BLE001
            pass
        if origin and not str(origin).startswith("moz-extension://"):
            await ws.close(code=4003, reason="origin not allowed")
            return
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
            hello = json.loads(raw)
        except Exception:  # noqa: BLE001
            await ws.close(code=4002, reason="hello required")
            return
        if hello.get("event") != "hello" or hello.get("token") != self._token:
            await ws.close(code=4001, reason="invalid token")
            return

        old = self._ws
        self._ws = ws
        self._connected.set()
        self.log.info("Firefox extension connected (version=%s)", hello.get("version"))
        if old is not None and old is not ws:
            try:
                await old.close(code=4000, reason="replaced by a newer connection")
            except Exception:  # noqa: BLE001
                pass
        try:
            async for raw in ws:
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                request_id = message.get("id")
                if request_id is None:
                    continue
                future = self._pending.pop(request_id, None)
                if future is not None and not future.done():
                    future.set_result(message)
        except ConnectionClosed:
            pass
        finally:
            if self._ws is ws:
                self._ws = None
                self._connected.clear()
                for future in list(self._pending.values()):
                    if not future.done():
                        future.set_exception(
                            TargetClosedError("the Firefox extension disconnected")
                        )
                self._pending.clear()
                if not self._closing:
                    self.notify(
                        "[WARN] Firefox extension disconnected; waiting for it to reconnect..."
                    )

    async def request(self, cmd: str, *, timeout: float = 20.0, **args: Any) -> Any:
        async with self._lock:
            ws = self._ws
            if ws is None:
                raise TargetClosedError(
                    "the Firefox extension is not connected. Open your normal Firefox with the "
                    "Computer Agent Bridge extension loaded and retry."
                )
            self._next_id += 1
            request_id = self._next_id
            future = asyncio.get_running_loop().create_future()
            self._pending[request_id] = future
            try:
                await ws.send(json.dumps({"id": request_id, "cmd": cmd, "args": args}))
                reply = await asyncio.wait_for(future, timeout=timeout)
            except asyncio.TimeoutError as exc:
                raise TargetError(
                    f"the Firefox extension did not answer '{cmd}' within {timeout:.0f}s"
                ) from exc
            except ConnectionClosed as exc:
                raise TargetClosedError("the Firefox extension disconnected") from exc
            finally:
                self._pending.pop(request_id, None)
        if not reply.get("ok"):
            raise TargetError(f"extension command '{cmd}' failed: {reply.get('error')}")
        return reply.get("result")

    # ------------------------------------------------------------------ capture / state
    async def screenshot_png(self) -> bytes:
        result = await self.request("screenshot", timeout=30.0)
        data_url = str((result or {}).get("data_url") or "")
        if "," in data_url:
            data_url = data_url.split(",", 1)[1]
        if not data_url:
            raise TargetError("the extension returned an empty screenshot")
        try:
            return base64.b64decode(data_url)
        except Exception as exc:  # noqa: BLE001
            raise TargetError(f"could not decode the extension screenshot: {exc}") from exc

    async def viewport_size(self) -> tuple[int, int]:
        try:
            result = await self.request("viewport", timeout=10.0) or {}
            return int(result.get("width") or 1280), int(result.get("height") or 720)
        except TargetError as exc:
            self.log.debug("viewport unavailable (%s); using 1280x720", exc)
            return 1280, 720

    async def state(self) -> dict[str, Any]:
        result = await self.request("state", timeout=20.0) or {}
        return {
            "url": result.get("url"),
            "title": result.get("title"),
            "tabs": result.get("tabs", 0),
            "dialog": None,
            "popup": None,
            "viewport": result.get("viewport"),
        }

    # ------------------------------------------------------------------ probes
    async def probe_point(self, x: int, y: int) -> dict[str, Any] | None:
        try:
            return await self.request("probe_point", timeout=10.0, x=float(x), y=float(y))
        except TargetError as exc:
            self.log.debug("probe_point failed: %s", exc)
            return None

    async def probe_focused(self) -> dict[str, Any] | None:
        try:
            return await self.request("probe_focused", timeout=10.0)
        except TargetError as exc:
            self.log.debug("probe_focused failed: %s", exc)
            return None

    # ------------------------------------------------------------------ input
    async def click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> None:
        await self.request("click", timeout=20.0, x=x, y=y, button=button, clicks=clicks)

    async def move(self, x: int, y: int) -> None:
        await self.request("move", timeout=10.0, x=x, y=y)

    async def drag(self, fx: int, fy: int, tx: int, ty: int) -> None:
        await self.request(
            "drag", timeout=20.0, from_x=fx, from_y=fy, to_x=tx, to_y=ty
        )

    async def scroll(self, direction: str, amount: int) -> None:
        await self.request("scroll", timeout=10.0, direction=direction, amount=amount)

    async def type_text(self, text: str) -> None:
        await self.request("type", timeout=20.0, text=text)

    async def press_key(self, key: str) -> None:
        await self.request("key", timeout=10.0, key=key)

    async def navigate(self, url: str) -> str:
        result = await self.request("navigate", timeout=45.0, url=url) or {}
        return f"navigated to {result.get('url') or url}"

    async def back(self) -> str:
        result = await self.request("back", timeout=45.0) or {}
        return f"went back to {result.get('url') or 'the previous page'}"

    async def new_tab(self) -> str:
        result = await self.request("new_tab", timeout=20.0) or {}
        return f"opened new tab ({result.get('tabs', 1)} tabs total)"
