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

    async def test_controls_pass_queued_reads_without_interrupting_active_read(self):
        client = await self.client()
        started, finish = asyncio.Event(), asyncio.Event()
        order = []

        async def read(*args, **kwargs):
            order.append("read")
            started.set()
            await finish.wait()
            order.append("done")

        async def send(*args, **kwargs):
            order.append("control")
            await asyncio.sleep(0)
            order.append("ack")

        self.send.side_effect = send
        with patch.object(ble, "async_read_telemetry", read):
            active = asyncio.create_task(client._ble_read())
            await asyncio.wait_for(started.wait(), 1)
            queued = asyncio.create_task(client._ble_read())
            await asyncio.sleep(0)
            controls = [asyncio.create_task(self.control(client)) for _ in range(2)]
            await asyncio.sleep(0)
            later = asyncio.create_task(client._ble_read())
            self.assertEqual(order, ["read"])
            finish.set()
            await asyncio.wait_for(asyncio.gather(active, queued, later, *controls), 2)
        self.assertEqual(
            order,
            [
                "read",
                "done",
                "control",
                "ack",
                "control",
                "ack",
                "read",
                "done",
                "read",
                "done",
            ],
        )
        client._cloud_control.assert_not_awaited()

    async def test_lock_timeout_falls_back_once_without_pause(self):
        client = await self.client()
        started, finish = asyncio.Event(), asyncio.Event()

        async def read(*args, **kwargs):
            started.set()
            await finish.wait()

        self.assertEqual(carlinko._CONTROL_LOCK_TIMEOUT, 5)
        with (
            patch.object(ble, "async_read_telemetry", read),
            patch.object(carlinko, "_CONTROL_LOCK_TIMEOUT", 0.01),
        ):
            active = asyncio.create_task(client._ble_read())
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(self.control(client), 1)
            self.send.assert_not_awaited()
            self.assertFalse(active.done())
            finish.set()
            await active
            await self.control(client)
            await asyncio.wait_for(client._ble_read(), 1)
        self.send.assert_awaited_once()
        client._cloud_control.assert_awaited_once()

    async def test_lock_timeout_does_not_extend_existing_pause(self):
        client = await self.client()
        self.send.side_effect = ble.CarLinkoBleConnectFailed("connection failed")
        await self.control(client)
        self.now += 59
        started, finish = asyncio.Event(), asyncio.Event()

        async def read(*args, **kwargs):
            started.set()
            await finish.wait()

        with (
            patch.object(ble, "async_read_telemetry", read),
            patch.object(carlinko, "_CONTROL_LOCK_TIMEOUT", 0.01),
        ):
            active = asyncio.create_task(client._ble_read())
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(self.control(client), 1)
            finish.set()
            await active
        self.now += 1
        self.send.side_effect = None
        await self.control(client)
        self.assertEqual(self.send.await_count, 2)
        self.assertEqual(client._cloud_control.await_count, 2)

    async def test_lock_timeout_excludes_active_command(self):
        client = await self.client()

        async def slow_command(*args, **kwargs):
            await asyncio.sleep(0.05)

        self.send.side_effect = slow_command
        with patch.object(carlinko, "_CONTROL_LOCK_TIMEOUT", 0.01):
            await self.control(client)
        self.send.assert_awaited_once()
        client._cloud_control.assert_not_awaited()

    async def test_ble_only_waits_through_post_control_delay(self):
        client = await self.client("ble")
        started, finish = asyncio.Event(), asyncio.Event()

        async def send(*args, **kwargs):
            started.set()
            await finish.wait()

        self.send.side_effect = send
        self.assertEqual(ble._CONNECT_BUDGET, 45)
        with patch.object(carlinko, "_CONTROL_LOCK_TIMEOUT", 0.01):
            first = asyncio.create_task(self.control(client))
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(self.control(client))
            await asyncio.sleep(0.05)
            self.assertFalse(second.done())
            self.send.assert_awaited_once()
            finish.set()
            await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertEqual(self.send.await_count, 2)
        for call in self.send.await_args_list:
            self.assertNotIn("connect_budget", call.kwargs)
        client._cloud_control.assert_not_awaited()

    async def test_cancel_waiting_and_active_controls_releases_reads(self):
        client = await self.client()
        started = asyncio.Event()

        async def send(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        self.send.side_effect = send
        active = asyncio.create_task(self.control(client))
        await asyncio.wait_for(started.wait(), 1)
        waiting = asyncio.create_task(self.control(client))
        await asyncio.sleep(0)
        with patch.object(ble, "async_read_telemetry", return_value=None) as read:
            queued = asyncio.create_task(client._ble_read())
            await asyncio.sleep(0)
            for task in (waiting, active):
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            await asyncio.wait_for(queued, 1)
            read.assert_awaited_once()
        self.send.assert_awaited_once()
        client._cloud_control.assert_not_awaited()

    async def test_rejection_releases_lock_without_retransmission(self):
        client = await self.client()
        self.send.side_effect = ble.CarLinkoBleRejected(1)
        with self.assertRaises(ble.CarLinkoBleRejected):
            await self.control(client)
        self.send.assert_awaited_once()
        self.send.side_effect = None
        await asyncio.wait_for(self.control(client), 1)
        self.assertEqual(self.send.await_count, 2)
        client._cloud_control.assert_not_awaited()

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
