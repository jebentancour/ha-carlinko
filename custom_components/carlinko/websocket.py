"""Read-only CarLinko WebSocket telemetry."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import aiohttp

from .cloud import CarLinkoConnectionError, CloudTransport
from .const import CODE_TOKEN_EXPIRED

_HEARTBEAT_INTERVAL = 5
_LOGIN_TIMEOUT = 10


class TelemetryStream:
    """Receive telemetry on an authenticated socket for one vehicle."""

    def __init__(self, cloud: CloudTransport, vehicle_id: str, device_sn: str) -> None:
        self._cloud = cloud
        self._vehicle_id = vehicle_id
        self._device_sn = device_sn
        self._socket: aiohttp.ClientWebSocketResponse | None = None

    async def request_snapshot(self) -> bool:
        """Request a snapshot if the stream is authenticated."""
        socket = self._socket
        if socket is None or socket.closed:
            return False
        try:
            async with asyncio.timeout(3):
                await socket.send_json({"action": 6})
        except (aiohttp.ClientError, OSError, RuntimeError, TimeoutError):
            return False
        return True

    async def listen(self, on_frame: Callable[[str], None]) -> None:
        """Open a stream and read frames until the connection closes."""
        endpoint = await self._cloud.websocket_endpoint(self._device_sn)
        socket = await self._cloud.open_websocket(endpoint)
        try:
            token = await self._cloud.login()
            code = await self._authenticate(socket, token)
            if code == CODE_TOKEN_EXPIRED:
                token = await self._cloud.login(expired_token=token)
                code = await self._authenticate(socket, token)
            if code != "0000":
                raise CarLinkoConnectionError("CarLinko rejected WebSocket authentication")

            await socket.send_json({"action": 6})
            self._socket = socket
            loop = asyncio.get_running_loop()
            heartbeat_at = loop.time()
            while True:
                now = loop.time()
                if now >= heartbeat_at:
                    await socket.send_json({"action": 0, "data": {"sn": self._device_sn}})
                    heartbeat_at = now + _HEARTBEAT_INTERVAL
                try:
                    message = await socket.receive(timeout=max(0.001, heartbeat_at - loop.time()))
                except TimeoutError:
                    continue
                payload = self._payload(message)
                if payload is None:
                    continue
                if str(payload.get("code")) == CODE_TOKEN_EXPIRED:
                    await self._cloud.login(expired_token=token)
                    raise CarLinkoConnectionError("CarLinko WebSocket token expired")
                if (
                    payload.get("action") == 6
                    and str(payload.get("code")) == "0000"
                    and isinstance(blob := payload.get("data"), str)
                ):
                    on_frame(blob)
        finally:
            self._socket = None
            if not socket.closed:
                # Bound cleanup on unload even when the remote peer is unresponsive.
                try:
                    async with asyncio.timeout(3):
                        await socket.close()
                except TimeoutError:
                    pass

    async def _authenticate(self, socket: aiohttp.ClientWebSocketResponse, token: str) -> str:
        await socket.send_json({"action": 1, "data": {"token": token, "vehicleId": self._vehicle_id}})
        async with asyncio.timeout(_LOGIN_TIMEOUT):
            while True:
                payload = self._payload(await socket.receive())
                if payload is not None and payload.get("action") == 1:
                    return str(payload.get("code"))

    @staticmethod
    def _payload(message: aiohttp.WSMessage) -> dict[str, Any] | None:
        if message.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
            aiohttp.WSMsgType.ERROR,
        ):
            raise CarLinkoConnectionError("CarLinko WebSocket closed")
        if message.type != aiohttp.WSMsgType.TEXT:
            return None
        try:
            payload = json.loads(message.data)
        except (ValueError, RecursionError):
            return None
        return payload if isinstance(payload, dict) else None
