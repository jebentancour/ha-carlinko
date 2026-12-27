"""Offline checks for the traffic log (no Home Assistant, aiohttp or network).

    python -m unittest discover tests
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
import pathlib
import re
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

_DIR = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "carlinko"
_PKG = "carlinko_traffic"
_pkg = types.ModuleType(_PKG)
_pkg.__path__ = [str(_DIR)]
sys.modules[_PKG] = _pkg
_aiohttp = types.ModuleType("aiohttp")
_aiohttp.ClientError = type("ClientError", (Exception,), {})
_aiohttp.ClientTimeout = lambda total: total
_aiohttp.ClientSession = object
with patch.dict(sys.modules, {"aiohttp": _aiohttp}):
    ble = importlib.import_module(f"{_PKG}.ble")
    cloud = importlib.import_module(f"{_PKG}.cloud")
    traffic = importlib.import_module(f"{_PKG}.traffic")
    ws_monitor = importlib.import_module(f"{_PKG}.ws_monitor")

SN = "LONGSERIAL1"
STATUS = "7700" + "00" * 71
LINE = re.compile(r"#(ble|api|ws)\d+ (HA|CAR|CLOUD)->(HA|CAR|CLOUD)  n=\d+ .+")


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record) -> None:
        self.lines.append(record.getMessage())


class _TrafficCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.handler = _Lines()
        self.parent = logging.getLogger(_PKG)
        self.parent.setLevel(logging.DEBUG)
        traffic._LOGGER.addHandler(self.handler)
        self.addCleanup(traffic._LOGGER.removeHandler, self.handler)
        self.addCleanup(self.parent.setLevel, logging.NOTSET)
        self.addCleanup(traffic._LOGGER.setLevel, logging.NOTSET)

    def show_complete(self):
        traffic._LOGGER.setLevel(logging.DEBUG)

    @property
    def text(self) -> str:
        return "\n".join(self.handler.lines)


class Ble(_TrafficCase):
    CONTROL = b"\x66" + bytes(range(24))

    async def _control(self) -> None:
        client = types.SimpleNamespace()
        session = ble._Session(client)
        reply = ble.frame(bytes.fromhex("74020000"), b"\xaa\x55")

        async def write(*_args, **_kwargs):
            session._on_notify(None, bytearray(reply[:5]))
            session._on_notify(None, bytearray(reply[5:]))

        client.write_gatt_char = AsyncMock(side_effect=write)
        self.assertEqual(await session.send_control(self.CONTROL), (0, None))
        self.written = client.write_gatt_char.await_args.args[1]
        self.reply = reply

    async def test_complete_lines_carry_the_exact_bytes(self):
        self.show_complete()
        await self._control()
        shown = [line.split(" ", 1)[1] for line in self.handler.lines]
        self.assertEqual(self.written, ble.frame(b"") + ble.frame(self.CONTROL))
        self.assertEqual(
            shown,
            [
                f"HA->CAR  n={len(self.written)} {self.written.hex()}",
                f"CAR->HA  n=5 {self.reply[:5].hex()}",
                f"CAR->HA  n={len(self.reply) - 5} {self.reply[5:].hex()}",
            ],
        )

    async def test_encrypted_control_and_modem_log_are_hidden_by_default(self):
        await self._control()
        ble._Session(None)._on_notify(None, bytearray(ble.frame(b"\x77\x02ICCID 8900")))
        self.assertNotIn(self.CONTROL.hex()[2:], self.text)
        self.assertNotIn(b"8900".hex(), self.text)
        self.assertIn("(partial)", self.text)
        self.assertIn("74020000", self.text)


class Api(_TrafficCase):
    def _cloud(self, reply, token="secret-token"):
        class Response:
            status = 200

            async def __aenter__(self):
                if isinstance(reply, BaseException):
                    raise reply
                return self

            async def __aexit__(self, *_exc):
                return None

            async def text(self):
                return reply if isinstance(reply, str) else json.dumps(reply)

        session = types.SimpleNamespace(get=lambda *_a, **_k: Response(), post=lambda *_a, **_k: Response())
        transport = cloud.CloudTransport(session, "a@b.co", "hunter22", "sam", "UTC")
        transport.token = token
        return transport

    async def test_credentials_are_hidden_even_when_complete(self):
        self.show_complete()
        await self._cloud({"code": "0000", "data": "new-token"}, token=None).login()
        await self._cloud({"code": "0000", "data": {"token": "new-token"}}, token=None).login()
        await self._cloud({"code": "0000", "data": "x secret-token"}).signed_get("/user/info")
        for secret in ("hunter22", "new-token", "secret-token"):
            self.assertNotIn(secret, self.text)
        self.assertIn("a@b.co", self.text)

    async def test_complete_exchange(self):
        self.show_complete()
        reply = {"code": "0000", "msg": "成功", "data": f"{SN}__{STATUS}"}
        await self._cloud(reply).query("987654", SN, "77")
        sent, received = self.handler.lines
        self.assertIn(f'"deviceSn": "{SN}", "data": "77"', sent)
        self.assertEqual(json.loads(received.split(" 200 ", 1)[1]), reply)
        self.assertEqual(sent.split()[0], received.split()[0])
        for line in self.handler.lines:
            self.assertRegex(line, LINE)

    async def test_identifiers_are_hidden_by_default(self):
        await self._cloud({"code": "0000", "data": f"{SN}__{STATUS}"}).query("987654", SN, "77")
        await self._cloud({"code": "0000", "data": f"{SN}__74020000"}).post_remote_control("987654", SN, "66aabbcc")
        await self._cloud({"code": "0000", "data": [{"nickName": "Pat"}]}).signed_get(f"/netty/getConnect/2/{SN}")
        for secret in (SN, "987654", "aabbcc", "Pat"):
            self.assertNotIn(secret, self.text)
        self.assertIn(f"data={STATUS}", self.text)
        self.assertIn("data=74020000", self.text)

    async def test_failures_and_cancellation_are_logged(self):
        for err in (TimeoutError(), asyncio.CancelledError()):
            with self.assertRaises((cloud.CarLinkoConnectionError, asyncio.CancelledError)):
                await self._cloud(err).signed_get("/user/info")
            self.assertIn(f"FAIL  err={type(err).__name__}", self.handler.lines[-1])


class WebSocket(_TrafficCase):
    async def test_login_token_is_hidden_even_when_complete(self):
        self.show_complete()
        transport = types.SimpleNamespace(token="secret-token")
        monitor = ws_monitor.WebSocketMonitor(transport, "sam", "987654", SN, on_status=lambda _blob: None)
        socket = types.SimpleNamespace(send_json=AsyncMock())
        await monitor._send(socket, {"action": 1, "data": {"token": "secret-token", "vehicleId": "987654"}})
        monitor._frame(json.dumps({"action": 9, "data": {"sn": SN}}))
        self.assertNotIn("secret-token", self.text)
        self.assertIn("987654", self.text)
        self.assertIn(SN, self.text)
        for line in self.handler.lines:
            self.assertRegex(line, LINE)


class Off(_TrafficCase):
    async def test_nothing_is_built_without_debug(self):
        self.parent.setLevel(logging.INFO)

        def boom(_complete):
            raise AssertionError

        line = traffic.Traffic(traffic.BLE)
        line.sent(1, boom)
        line.received(1, boom)
        line.event("CONNECT", boom)
        self.assertEqual(self.handler.lines, [])


if __name__ == "__main__":
    unittest.main()
