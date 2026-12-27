"""Offline checks for cloud timeouts (no Home Assistant, aiohttp or network).

    python -m unittest discover tests
"""
from __future__ import annotations

import asyncio
import importlib
import json
import pathlib
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

_DIR = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "carlinko"
_PKG = "carlinko_timeouts"


class _ClientError(Exception):
    pass


def _stub(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    return module


class _HomeAssistantError(Exception):
    def __init__(self, *args, translation_key=None, **_kwargs) -> None:
        super().__init__(*args)
        self.translation_key = translation_key


_pkg = types.ModuleType(_PKG)
_pkg.__path__ = [str(_DIR)]
sys.modules[_PKG] = _pkg
# The stubs are only visible while these modules load, so the other tests are unaffected.
with patch.dict(
    sys.modules,
    {
        "aiohttp": _stub("aiohttp", ClientError=_ClientError, ClientTimeout=lambda total: total, ClientSession=object),
        "homeassistant": _stub("homeassistant"),
        "homeassistant.exceptions": _stub("homeassistant.exceptions", HomeAssistantError=_HomeAssistantError),
    },
):
    cloud = importlib.import_module(f"{_PKG}.cloud")
    api = importlib.import_module(f"{_PKG}.api")


class _Request:
    """One HTTP exchange: raises the reply if it is an exception, otherwise returns it as JSON."""

    status = 200

    def __init__(self, reply) -> None:
        self._reply = reply

    async def __aenter__(self):
        if isinstance(self._reply, Exception):
            raise self._reply
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def text(self) -> str:
        return json.dumps(self._reply)


class _Session:
    def __init__(self, *replies) -> None:
        self._replies = list(replies)

    def post(self, *_args, **_kwargs) -> _Request:
        return _Request(self._replies.pop(0))

    get = post


def _client(*replies, token: str | None = "token", **kwargs):
    client = api.CarLinkoClient(_Session(*replies), "a@b.c", "pw", "sam", "UTC", device_sn="SN", **kwargs)
    client._cloud.token = token
    client.set_control_identity("VIN", "1")
    return client


class CloudTimeouts(unittest.IsolatedAsyncioTestCase):
    async def test_every_request_maps_to_a_connection_error(self):
        for call in (
            lambda c: c.login(),
            lambda c: c.signed_get("/user/vehicle"),
            lambda c: c.query("1", "SN", "77"),
        ):
            with self.assertRaises(cloud.CarLinkoConnectionError) as raised:
                await call(_client(TimeoutError())._cloud)
            self.assertIn("in time", str(raised.exception))

    async def test_poll_keeps_going_when_bluetooth_is_configured(self):
        client = _client(TimeoutError(), transport_mode="ble_cloud", ble_read=AsyncMock(return_value=None))
        self.assertIsNone(await client._cloud_state_candidate("1"))

    async def test_read_the_car_did_not_answer_is_offline(self):
        client = _client({"code": "50006", "msg": "控车失败"})
        self.assertIsNone(await client._cloud_state_candidate("1"))

    async def test_read_rejected_with_another_code_still_fails(self):
        with self.assertRaises(cloud.CarLinkoCommandError):
            await _client({"code": "50001", "msg": "控车失败"})._cloud_state_candidate("1")

    async def test_vehicle_config_uses_the_saved_copy(self):
        client = _client(TimeoutError())
        client.set_control_config_fallback("{}")
        self.assertIsNotNone(await client.get_vehicle_control_config("1"))


class _Server:
    """A CarLinko server that keeps only the token of the latest login."""

    def __init__(self) -> None:
        self.logins = 0

    def post(self, url, headers, **_kwargs):
        return _Exchange(self, url, headers.get("token"))

    get = post


class _Exchange:
    status = 200

    def __init__(self, server, url, token) -> None:
        self._server, self._url, self._token = server, url, token

    async def __aenter__(self):
        await asyncio.sleep(0)
        if self._url.endswith("/user/login"):
            self._server.logins += 1
            self._reply = {"code": "0000", "data": f"token-{self._server.logins}"}
        elif self._token == f"token-{self._server.logins}":
            self._reply = {"code": "0000", "data": "SN__230002"}
        else:
            self._reply = {"code": "9997", "msg": "expired"}
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def text(self) -> str:
        return json.dumps(self._reply)


class SharedAccount(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = _Server()
        account = cloud.AccountSession()
        self.cars = [
            cloud.CloudTransport(self.server, "a@b.c", "pw", "sam", "UTC", account) for _ in range(2)
        ]

    async def _poll_both(self) -> None:
        replies = await asyncio.gather(*(car.query("1", "SN", "23") for car in self.cars))
        self.assertEqual(replies, ["230002", "230002"])

    async def test_two_cars_log_in_once(self):
        for _ in range(3):
            await self._poll_both()
        self.assertEqual(self.server.logins, 1)

    async def test_an_expired_token_is_renewed_once(self):
        await self._poll_both()
        self.server.logins += 1  # the account logged in somewhere else
        await self._poll_both()
        self.assertEqual(self.server.logins, 3)
        await asyncio.gather(*(car.signed_get("/user/vehicle") for car in self.cars))
        self.assertEqual(self.server.logins, 3)


class RemoteControlLog(unittest.IsolatedAsyncioTestCase):
    async def _log(self, call, *replies) -> str:
        with self.assertLogs(cloud._LOGGER, "DEBUG") as logs:
            try:
                await call(_client(*replies)._cloud)
            except cloud.CarLinkoConnectionError as err:
                self.error = str(err)
        return "\n".join(logs.output)

    async def test_rejected_read_logs_opcode_code_and_message(self):
        reply = {"code": "50001", "msg": "控车失败", "data": {"deviceSn": "LONGSERIAL1"}}
        log = await self._log(lambda c: c.query("1", "LONGSERIAL1", "77"), reply)
        self.assertRegex(log, r"\[car \d+\] 77: code=50001 msg=控车失败 car reply=none \(\d+\.\d s\)")
        self.assertIn("code=50001", self.error)
        self.assertNotIn("LONGSERIAL1", log + self.error)

    async def test_timeout_is_logged(self):
        self.assertIn("23: timeout", await self._log(lambda c: c.query("1", "SN", "23"), TimeoutError()))

    async def test_control_payload_is_not_logged(self):
        reply = {"code": "0000", "msg": "ok", "data": "LONGSERIAL1__74010000"}
        log = await self._log(lambda c: c.post_remote_control("1", "LONGSERIAL1", "66aabbcc"), reply)
        self.assertIn("control: code=0000 msg=ok car reply=4 bytes", log)
        self.assertNotIn("66aabbcc", log)
        self.assertNotIn("LONGSERIAL1", log)

    async def test_path_serial_stays_out_of_errors(self):
        for reply in (TimeoutError(), {"code": "1", "data": "LONGSERIAL1"}):
            with self.assertRaises(cloud.CarLinkoConnectionError) as raised:
                await _client(reply)._cloud.signed_get("/netty/getConnect/2/LONGSERIAL1")
            self.assertNotIn("LONGSERIAL1", str(raised.exception))


class ControlTimeouts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in (("encrypt_control", lambda *_: b"\x74"), ("POST_CONTROL_DELAY", 0)):
            patcher = patch.object(api, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _error_key(self, client) -> str:
        with self.assertRaises(_HomeAssistantError) as raised:
            await client.send_control("1", "SN", "7401")
        return raised.exception.translation_key

    async def test_control_without_response_is_unconfirmed(self):
        self.assertEqual(await self._error_key(_client(TimeoutError())), "no_reply")

    async def test_control_the_car_did_not_answer_is_unconfirmed(self):
        self.assertEqual(await self._error_key(_client({"code": "50006", "msg": "控车失败"})), "no_reply")

    async def test_login_timeout_means_the_control_was_not_sent(self):
        self.assertEqual(await self._error_key(_client(TimeoutError(), token=None)), "command_failed")

    async def test_follow_up_status_timeout_does_not_fail_the_control(self):
        reply = {"code": "0000", "data": f"SN__7401{0:02x}{api.CONTROL_RESULT_OK:02x}"}
        client = _client(reply, TimeoutError())
        await client.send_control("1", "SN", "7401")
        self.assertIsNone(client._fresh_blob)


if __name__ == "__main__":
    unittest.main()
