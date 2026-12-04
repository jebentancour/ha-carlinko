"""Cloud telemetry regression tests for a Home Assistant development environment."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

if importlib.util.find_spec("homeassistant") is None:
    raise unittest.SkipTest("Requires the Home Assistant development environment")

import aiohttp
from yarl import URL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame as ha_frame

from custom_components.carlinko.api import CarLinkoClient
from custom_components.carlinko.cloud import CarLinkoCommandError, CarLinkoConnectionError, CloudTransport
from custom_components.carlinko.coordinator import CarLinkoCoordinator
from custom_components.carlinko.websocket import TelemetryStream


def frame(action, code="0000", data=None):
    return aiohttp.WSMessage(
        aiohttp.WSMsgType.TEXT,
        json.dumps({"action": action, "code": code, "data": data}),
        "",
    )


class WebSocketTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_rejects_plaintext_and_external_hosts(self):
        cloud = CloudTransport(Mock(), "", "", "saf", "UTC")
        cloud.signed_get = AsyncMock()
        for url in ("ws://wss-cqr-saf.hzhjcl.com:4002", "wss://example.org/"):
            with self.subTest(url=url):
                cloud.signed_get.return_value = {"data": url}
                with self.assertRaises(CarLinkoConnectionError):
                    await cloud.websocket_endpoint("serial")
        cloud.signed_get.return_value = {"data": {"wsUrl": "https://wss-cqr-saf.hzhjcl.com:4002"}}
        url = await cloud.websocket_endpoint("serial")
        self.assertEqual(str(url), "wss://wss-cqr-saf.hzhjcl.com:4002")
        cloud.signed_get.assert_awaited_with("/netty/getConnect/2/serial", sign_params={"sn": "serial"})

    async def test_plaintext_discovery_requires_opt_in_and_carlinko_host(self):
        cloud = CloudTransport(Mock(), "", "", "saf", "UTC", allow_insecure_websocket=True)
        cloud.signed_get = AsyncMock(return_value={"data": "http://wss-cqr-saf.hzhjcl.com:4002"})
        self.assertEqual(
            await cloud.websocket_endpoint("serial"), URL("ws://wss-cqr-saf.hzhjcl.com:4002")
        )
        cloud.signed_get.return_value = {"data": "ws://example.org/"}
        with self.assertRaises(CarLinkoConnectionError):
            await cloud.websocket_endpoint("serial")

    async def test_plaintext_disallows_redirect_before_authentication(self):
        endpoint = URL("ws://wss-cqr-saf.hzhjcl.com:4002")
        session = Mock()
        socket = Mock(close=AsyncMock())
        socket._response = SimpleNamespace(url=endpoint, history=())
        session.ws_connect = AsyncMock(return_value=socket)
        cloud = CloudTransport(session, "", "", "saf", "UTC", allow_insecure_websocket=True)
        self.assertIs(await cloud.open_websocket(endpoint), socket)
        socket._response.history = (Mock(),)
        with self.assertRaises(CarLinkoConnectionError):
            await cloud.open_websocket(endpoint)
        socket.close.assert_awaited_once()

    async def test_handshake_rejects_downgrades_before_authentication(self):
        session = Mock()
        socket = Mock(close=AsyncMock())
        socket.get_extra_info.return_value = None
        session.ws_connect = AsyncMock(return_value=socket)
        cloud = CloudTransport(session, "", "", "saf", "UTC")
        cloud.signed_get = AsyncMock(return_value={"data": "wss://wss-cqr-saf.hzhjcl.com:4002"})
        with self.assertRaises(CarLinkoConnectionError):
            await TelemetryStream(cloud, "vehicle", "serial").listen(Mock())
        socket.close.assert_awaited_once()
        socket.send_json.assert_not_called()

    async def test_rejected_https_read_yields_no_candidate(self):
        client = CarLinkoClient(Mock(), "", "", "saf", "UTC", device_sn="serial")
        client._cloud.query = AsyncMock(side_effect=CarLinkoCommandError("控车失败"))
        self.assertIsNone(await client._cloud_state_candidate("vehicle"))

        client._cloud.query.side_effect = CarLinkoConnectionError("connection failed")
        with self.assertRaises(CarLinkoConnectionError):
            await client._cloud_state_candidate("vehicle")

    async def test_token_refresh_is_shared_by_concurrent_requests(self):
        cloud = CloudTransport(Mock(), "", "", "saf", "UTC")
        cloud.token = "expired"

        async def login():
            await asyncio.sleep(0)
            cloud.token = "new"
            return cloud.token

        cloud._login = AsyncMock(side_effect=login)
        tokens = await asyncio.gather(*(cloud.login(expired_token="expired") for _ in range(2)))
        self.assertEqual(tokens, ["new", "new"])
        cloud._login.assert_awaited_once()

    async def test_stream_retries_expired_token_and_closes(self):
        socket = Mock(closed=False, send_json=AsyncMock(), close=AsyncMock())
        socket.receive = AsyncMock(side_effect=[
            frame(1, "9997"),
            frame(1),
            frame(0),
            frame(6, data="valid status"),
            aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, ""),
        ])
        cloud = Mock(
            websocket_endpoint=AsyncMock(),
            open_websocket=AsyncMock(return_value=socket),
            login=AsyncMock(side_effect=["expired", "new"]),
        )
        publish = Mock()
        with self.assertRaises(CarLinkoConnectionError):
            await TelemetryStream(cloud, "vehicle", "serial").listen(publish)
        cloud.login.assert_awaited_with(expired_token="expired")
        self.assertEqual(
            [call.args[0]["action"] for call in socket.send_json.await_args_list], [1, 1, 6, 0]
        )
        publish.assert_called_once_with("valid status")
        socket.close.assert_awaited_once()


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        self.hass = HomeAssistant(config.name)
        if setup_frame := getattr(ha_frame, "async_setup", None):
            setup_frame(self.hass)
        self.stream = Mock(request_snapshot=AsyncMock(return_value=False))
        self.client = Mock(
            telemetry_stream=Mock(return_value=self.stream),
            websocket_telemetry=Mock(return_value={"source": "cloud", "odometer_km": 100, "locked": True}),
            take_control_telemetry=Mock(return_value=None),
            poll_telemetry=AsyncMock(return_value=[{"source": "cloud", "odometer_km": 100, "locked": False}]),
        )
        self.entry = SimpleNamespace(data={"vehicle_id": "vehicle"}, options={"scan_interval": 30})
        self.coordinator = CarLinkoCoordinator(self.hass, self.entry, self.client)
        self.coordinator.data = {"source": "cloud", "odometer_km": 100, "locked": False}

    async def test_stale_stream_polls_then_push_suppresses_https(self):
        self.coordinator._receive_frame("valid frame")
        self.coordinator._last_push -= 31
        result = await self.coordinator._async_update_data()
        self.assertFalse(result["locked"])
        self.client.poll_telemetry.assert_awaited_with("vehicle", include_cloud=True)

        self.coordinator._receive_frame("valid frame")
        self.client.poll_telemetry.return_value = []
        result = await self.coordinator._async_update_data()
        self.assertTrue(result["locked"])
        self.client.poll_telemetry.assert_awaited_with("vehicle", include_cloud=False)

    async def test_push_during_https_poll_wins(self):
        async def poll(*args, **kwargs):
            self.coordinator._receive_frame("valid frame")
            return [{"source": "cloud", "odometer_km": 100, "locked": False}]

        self.client.poll_telemetry.side_effect = poll
        result = await self.coordinator._async_update_data()
        self.assertTrue(result["locked"])

    async def test_valid_snapshot_prevents_https_fallback(self):
        async def request_snapshot():
            self.coordinator._receive_frame("valid frame")
            return True

        self.stream.request_snapshot.side_effect = request_snapshot
        self.client.poll_telemetry.return_value = []
        result = await self.coordinator._async_update_data()
        self.assertTrue(result["locked"])
        self.client.poll_telemetry.assert_awaited_with("vehicle", include_cloud=False)

    async def test_polling_only_and_ble_only_do_not_create_streams(self):
        self.client.telemetry_stream.reset_mock()
        for options in ({"cloud_telemetry": "poll"}, {"transport_mode": "ble"}):
            with self.subTest(options=options):
                self.entry.options = options
                coordinator = CarLinkoCoordinator(self.hass, self.entry, self.client)
                await coordinator._async_update_data()
        self.client.telemetry_stream.assert_not_called()

    async def test_startup_can_use_push_when_https_telemetry_fails(self):
        self.coordinator.data = None
        self.client.get_vehicle_control_config = AsyncMock()

        async def listen(on_frame):
            on_frame("valid frame")
            await asyncio.Future()

        self.stream.listen = AsyncMock(side_effect=listen)
        self.client.poll_telemetry.side_effect = CarLinkoConnectionError("offline")
        try:
            result = await self.coordinator._async_update_data()
            self.assertTrue(result["locked"])
        finally:
            await self.coordinator.async_stop_stream()

    async def test_command_readback_publishes_while_push_is_healthy(self):
        self.coordinator._receive_frame("valid frame")
        self.client.take_control_telemetry.return_value = {
            "source": "cloud", "odometer_km": 100, "locked": False
        }
        await self.coordinator.async_request_refresh()
        self.assertFalse(self.coordinator.data["locked"])
        self.client.poll_telemetry.assert_not_awaited()

    async def test_disconnect_wakes_fallback_before_the_poll_interval(self):
        fallback = asyncio.Event()

        async def listen(on_frame):
            on_frame("valid frame")
            raise CarLinkoConnectionError("disconnected")

        async def refresh():
            fallback.set()

        self.stream.listen = AsyncMock(side_effect=listen)
        self.coordinator.async_request_refresh = AsyncMock(side_effect=refresh)
        self.coordinator.async_start_stream()
        self.coordinator.async_start_fallback()
        try:
            await asyncio.wait_for(fallback.wait(), timeout=1)
            self.assertFalse(self.coordinator._push_is_fresh())
        finally:
            await self.coordinator.async_stop_stream()

    async def test_unload_cancels_stream_and_fallback(self):
        closed = asyncio.Event()

        async def listen(on_frame):
            try:
                await asyncio.Future()
            finally:
                closed.set()

        self.stream.listen = AsyncMock(side_effect=listen)
        self.coordinator.async_start_stream()
        self.coordinator.async_start_fallback()
        tasks = list(self.coordinator._stream_tasks)
        await asyncio.sleep(0)
        await self.coordinator.async_stop_stream()
        self.assertTrue(closed.is_set())
        self.assertTrue(all(task.cancelled() for task in tasks))
