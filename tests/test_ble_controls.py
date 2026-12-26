"""Routing of BLE controls when the car looks in range but the connection fails."""
from __future__ import annotations

import asyncio
import importlib.util
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

if importlib.util.find_spec("homeassistant"):
    from custom_components import carlinko
    from custom_components.carlinko import ble
    from custom_components.carlinko.api import CarLinkoClient


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "Home Assistant required")
class TestControlFallback(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 1000.0
        clock = patch.object(carlinko, "time", SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)
        send = patch.object(ble, "async_send_control", AsyncMock(return_value=None))
        self.send = send.start()
        self.addCleanup(send.stop)

    async def client(self, mode="ble_cloud"):
        client = CarLinkoClient(Mock(), "", "", "sam", "UTC", transport_mode=mode)
        client._cloud_control = AsyncMock()
        entry = SimpleNamespace(data={"device_sn": "123", "vehicle_id": "car", "ble_address": "AA"})
        await carlinko._setup_ble_transport(
            Mock(), entry, SimpleNamespace(client=client, presence=None), "vin", "user", cloud_fallback=mode == "ble_cloud"
        )
        return client

    async def control(self, client):
        await client._send_remote_command("car", "123", "740200")

    async def test_failed_connection_pauses_ble_for_a_minute(self):
        client = await self.client()
        self.send.side_effect = ble.CarLinkoBleConnectFailed("timed out")
        await self.control(client)
        self.assertEqual(self.send.await_args.kwargs["connect_budget"], 15)
        self.now += 59
        await self.control(client)
        self.send.assert_awaited_once()
        self.assertEqual(client._cloud_control.await_count, 2)
        self.now += 1
        self.send.side_effect = None
        await self.control(client)
        self.assertEqual(self.send.await_count, 2)
        self.assertEqual(client._cloud_control.await_count, 2)

    async def test_waiting_controls_skip_ble_after_a_failure(self):
        client = await self.client()
        started, finish = asyncio.Event(), asyncio.Event()

        async def fail(*_args, **_kwargs):
            started.set()
            await finish.wait()
            raise ble.CarLinkoBleConnectFailed("timed out")

        self.send.side_effect = fail
        controls = [asyncio.create_task(self.control(client)) for _ in range(3)]
        await asyncio.wait_for(started.wait(), 1)
        finish.set()
        await asyncio.wait_for(asyncio.gather(*controls), 1)
        self.send.assert_awaited_once()
        self.assertEqual(client._cloud_control.await_count, 3)

    async def test_out_of_range_does_not_pause(self):
        client = await self.client()
        self.send.side_effect = ble.CarLinkoBleUnavailable("car not in BLE range")
        await self.control(client)
        self.send.side_effect = None
        await self.control(client)
        self.assertEqual(self.send.await_count, 2)
        client._cloud_control.assert_awaited_once()

    async def test_unconfirmed_control_is_not_resent(self):
        client = await self.client()
        self.send.side_effect = ble.CarLinkoControlNoReply("no reply")
        with self.assertRaises(ble.CarLinkoControlNoReply):
            await self.control(client)
        client._cloud_control.assert_not_awaited()

    async def test_bluetooth_only_keeps_trying(self):
        client = await self.client("ble")
        self.send.side_effect = ble.CarLinkoBleConnectFailed("timed out")
        for _ in range(2):
            with self.assertRaises(ble.CarLinkoBleUnavailable):
                await self.control(client)
        self.assertEqual(self.send.await_count, 2)
        self.assertNotIn("connect_budget", self.send.await_args.kwargs)


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "Home Assistant required")
class TestConnectBudget(unittest.IsolatedAsyncioTestCase):
    async def test_slow_connection_stops_at_the_budget(self):
        async def never(*_args, **_kwargs):
            await asyncio.Event().wait()

        advertisement = (SimpleNamespace(device=None), 1.0)
        with (
            patch.object(ble, "_last_advertisement", return_value=advertisement),
            patch.object(ble, "_in_range", return_value=True),
            patch("bleak_retry_connector.establish_connection", never),
            self.assertRaises(ble.CarLinkoBleConnectFailed),
        ):
            await asyncio.wait_for(
                ble.async_send_control(Mock(), "AA", "123", "vin", "user", "740200", connect_budget=0.01), 2
            )
