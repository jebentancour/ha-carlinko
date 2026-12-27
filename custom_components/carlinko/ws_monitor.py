"""Monitor for the CarLinko :4002 WebSocket: logs every frame, exposes diagnostic state and hands
every pushed status blob (``action:6``) to ``on_status``.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import aiohttp

from .cloud import CarLinkoConnectionError, CloudTransport
from .const import CODE_TOKEN_EXPIRED, USER_AGENT
from .redact import hide_credentials, redact_json, redact_text, redact_traceback
from .traffic import WEBSOCKET, Traffic

_LOGGER = logging.getLogger(__name__)

_KEEPALIVE_INTERVAL = 20  # past ~22 s without action:0 the server stops answering but keeps the socket open
_KEEPALIVE_REPLY_TIMEOUT = 10
_LOGIN_TIMEOUT = 10
_RETRY_MIN = 5
_RETRY_MAX = 300

ACTION_KEEPALIVE = 0
ACTION_LOGIN = 1
ACTION_STATUS = 6
MSG_PUSH = "来新消息了"
MSG_REPLY = "成功"

STATUS_CONNECTING = "connecting"
STATUS_CONNECTED = "connected"
STATUS_LOGIN_FAILED = "login_failed"
STATUS_DISCONNECTED = "disconnected"
STATUSES = [STATUS_CONNECTING, STATUS_CONNECTED, STATUS_LOGIN_FAILED, STATUS_DISCONNECTED]

# Translation keys of the diagnostic sensors fed by the monitor (also their unique-id suffixes).
WEBSOCKET_SENSOR_KEYS = ("ws_status", "cellular_signal")


class WebSocketMonitor:
    """Hold one socket open and log every frame; reconnect when a keepalive goes unanswered."""

    def __init__(
        self,
        cloud: CloudTransport,
        region: str,
        vehicle_id: str,
        device_sn: str,
        on_status: Callable[[str], None],
    ) -> None:
        self._cloud = cloud
        self._on_status = on_status
        self._region = region
        self._vehicle_id = vehicle_id
        self._device_sn = device_sn
        self._listeners: list[Callable[[], None]] = []
        self._keepalive_deadline: float | None = None
        self._last_blob: str | None = None
        self._traffic = Traffic(WEBSOCKET)

        self.status = STATUS_DISCONNECTED
        self.cellular_signal: int | None = None

    # ---- listeners for the diagnostic entities ----

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback)

    def _notify(self) -> None:
        for callback in list(self._listeners):
            callback()

    def _set_status(self, status: str) -> None:
        if status != self.status:
            self.status = status
            if status != STATUS_CONNECTED:
                self.cellular_signal = None
            self._notify()

    # ---- connection loop ----

    async def run(self) -> None:
        delay = _RETRY_MIN
        try:
            while True:
                try:
                    if await self._session():
                        delay = _RETRY_MIN
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # keep monitoring whatever goes wrong
                    _LOGGER.debug("WS session ended: %s: %s", type(err).__name__, self._text(err))
                self._set_status(STATUS_DISCONNECTED)
                _LOGGER.debug("WS reconnecting in %s s", delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RETRY_MAX)
        finally:
            self._set_status(STATUS_DISCONNECTED)

    async def _endpoint(self) -> str:
        fallback = f"ws://wss-cqr-{self._region}.hzhjcl.com:4002"
        try:
            response = await self._cloud.signed_get(f"/netty/getConnect/2/{quote(self._device_sn, safe='')}")
        except CarLinkoConnectionError as err:
            _LOGGER.debug("WS discovery failed (%s), using %s", err, fallback)
            return fallback
        address = response.get("data")
        _LOGGER.debug("WS discovery returned %r", self._text(address))
        if not isinstance(address, str) or not address.startswith(("http://", "https://", "ws://", "wss://")):
            return fallback
        return address.replace("https://", "wss://", 1).replace("http://", "ws://", 1)

    async def _session(self) -> bool:
        """Run one connection; True if it got past login."""
        self._set_status(STATUS_CONNECTING)
        url = await self._endpoint()
        self._traffic = traffic = Traffic(WEBSOCKET)

        def upstream(complete: bool) -> str:
            return f"upstream={url if complete else self._text(url)}"

        try:
            async with asyncio.timeout(15):
                socket = await self._cloud._session.ws_connect(
                    url, headers={"User-Agent": USER_AGENT}, heartbeat=20
                )
        except Exception as err:
            failure = f"{type(err).__name__}: {err}"
            traffic.event(
                "CONNECT-FAIL",
                lambda complete: f"{upstream(complete)} err={failure if complete else self._text(failure)}",
            )
            raise
        traffic.event("CONNECT", upstream)
        try:
            if not await self._login(socket):
                self._set_status(STATUS_LOGIN_FAILED)
                return False
            self._set_status(STATUS_CONNECTED)
            await self._send(socket, {"action": ACTION_STATUS})
            loop = asyncio.get_running_loop()
            next_keepalive = loop.time()
            self._keepalive_deadline = None
            while True:
                now = loop.time()
                if self._keepalive_deadline is not None and now >= self._keepalive_deadline:
                    _LOGGER.debug("WS keepalive unanswered for %s s, closing the socket", _KEEPALIVE_REPLY_TIMEOUT)
                    return True
                if now >= next_keepalive:
                    await self._send(socket, {"action": ACTION_KEEPALIVE, "data": {"sn": self._device_sn}})
                    next_keepalive = now + _KEEPALIVE_INTERVAL
                    if self._keepalive_deadline is None:
                        self._keepalive_deadline = now + _KEEPALIVE_REPLY_TIMEOUT
                wake = min(next_keepalive, self._keepalive_deadline or next_keepalive)
                try:
                    message = await socket.receive(timeout=max(0.05, wake - loop.time()))
                except TimeoutError:
                    continue
                if message.type != aiohttp.WSMsgType.TEXT:
                    _LOGGER.debug("WS << %s %r (close code %s)", message.type.name, self._text(message.data), socket.close_code)
                    if message.type in (aiohttp.WSMsgType.BINARY, aiohttp.WSMsgType.PING, aiohttp.WSMsgType.PONG):
                        continue
                    return True
                self._frame(message.data)
        finally:
            await socket.close()
            traffic.closed(f"close_code={socket.close_code} ")

    async def _login(self, socket: aiohttp.ClientWebSocketResponse) -> bool:
        for attempt in range(2):
            token = self._cloud.token or await self._cloud.valid_token()
            await self._send(socket, {"action": ACTION_LOGIN, "data": {"token": token, "vehicleId": self._vehicle_id}})
            async with asyncio.timeout(_LOGIN_TIMEOUT):
                while True:
                    message = await socket.receive()
                    if message.type != aiohttp.WSMsgType.TEXT:
                        _LOGGER.debug("WS << %s %r during login", message.type.name, self._text(message.data))
                        return False
                    payload = _json(message.data)
                    self._log_received(message.data, payload)
                    if payload is not None and payload.get("action") == ACTION_LOGIN:
                        break
            code = str(payload.get("code"))
            if code == "0000":
                return True
            if code == CODE_TOKEN_EXPIRED and attempt == 0:
                await self._cloud.valid_token(expired=token)
                continue
            return False
        return False

    async def _send(self, socket: aiohttp.ClientWebSocketResponse, obj: dict[str, Any]) -> None:
        self._traffic.sent(len(json.dumps(obj)), lambda complete: self._shown("", obj, complete))
        await socket.send_json(obj)

    # ---- identifiers only reach the log when complete traffic was asked for ----

    def _secrets(self) -> tuple[str | None, ...]:
        return self._device_sn, self._vehicle_id, self._cloud.token if self._cloud else None

    def _text(self, value: Any) -> str:
        return redact_text(value, *self._secrets())

    def _log_received(self, text: str, payload: dict[str, Any] | None) -> None:
        self._traffic.received(len(text.encode()), lambda complete: self._shown(text, payload, complete))

    def _shown(self, text: str, payload: dict[str, Any] | None, complete: bool) -> str:
        """A frame as it appears in the log."""
        if complete:
            token = self._cloud.token if self._cloud else None
            if payload is None:
                return f"non-JSON {hide_credentials(text, token)!r}"
            return json.dumps(hide_credentials(payload, token), ensure_ascii=False)
        if payload is None:
            return f"non-JSON {self._text(text)!r}"
        return json.dumps(redact_json(payload, *self._secrets()), ensure_ascii=False)

    # ---- incoming frames ----

    def _frame(self, text: str) -> None:
        payload = _json(text)
        self._log_received(text, payload)
        if payload is None:
            return
        action = payload.get("action")
        if action == ACTION_KEEPALIVE:
            self._keepalive_deadline = None
            signal = payload.get("data") if payload.get("code") == "0000" else None
            if isinstance(signal, int) and signal != self.cellular_signal:
                self.cellular_signal = signal
                self._notify()
            return
        data = payload.get("data")
        if action == ACTION_STATUS and isinstance(data, str):
            _LOGGER.debug("WS action:6 %s %s", self._text(_origin(payload.get("msg"))), self._diff(data))
            self._last_blob = data
            # The reply to our own action:6 is the cloud's cached blob, which can be older than a
            # BLE read with the same odometer; only a push is the car's current state.
            if payload.get("msg") == MSG_PUSH:
                try:
                    self._on_status(data)
                except Exception as err:  # a bad frame must not end the session
                    _LOGGER.warning("WebSocket status could not be applied\n%s", redact_traceback(err))

    def _diff(self, blob: str) -> str:
        try:
            new = bytes.fromhex(blob)
            old = bytes.fromhex(self._last_blob) if self._last_blob else None
        except ValueError:
            return "(not hex)"
        if old is None:
            return f"first blob, {len(new)} bytes"
        if new == old:
            return "unchanged"
        changed = [i for i in range(min(len(old), len(new))) if old[i] != new[i]]
        detail = ", ".join(f"b{i}:{old[i]:02x}->{new[i]:02x}" for i in changed)
        size = f", len {len(old)}->{len(new)}" if len(old) != len(new) else ""
        return f"changed {len(changed)} bytes{size}: {detail}"


def _origin(msg: Any) -> str:
    if msg == MSG_PUSH:
        return "PUSH"
    if msg == MSG_REPLY:
        return "reply"
    return f"msg={msg!r}"


def _json(text: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None
