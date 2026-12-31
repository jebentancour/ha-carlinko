"""Adaptive polling integration checks (run with Home Assistant installed)."""
from __future__ import annotations

import asyncio
import importlib.util
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

if importlib.util.find_spec("homeassistant"):
    from homeassistant import data_entry_flow
    from homeassistant.exceptions import ConfigEntryAuthFailed
    from homeassistant.helpers import frame
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.carlinko.api import CarLinkoClient, PollResult
    from custom_components.carlinko.cloud import (
        CarLinkoAuthError,
        CarLinkoConnectionError,
    )
    from custom_components.carlinko.config_flow import CarLinkoOptionsFlow
    from custom_components.carlinko.coordinator import CarLinkoCoordinator


def reading(**changes):
    return {
        "ignition_on": False,
        "speed_kmh": 0,
        "charging_status": "idle",
        "odometer_km": 1000,
        "source": "ble",
        **changes,
    }


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "Home Assistant required")
class TestAdaptiveCoordinator(unittest.IsolatedAsyncioTestCase):
    def coordinator(self, options):
        hass = Mock(is_stopping=False, loop=asyncio.get_running_loop())
        hass.async_run_hass_job.side_effect = lambda job, **_: job.target()
        hass.config_entries.async_entries.return_value = []
        entry = SimpleNamespace(data={"vehicle_id": "car"}, options=options)
        client = Mock()
        client.poll_telemetry = AsyncMock()
        client.get_vehicle_control_config = AsyncMock(return_value=None)
        # The lightweight hass mock has no frame helper initialized.
        with patch.object(frame, "report_usage"):
            return CarLinkoCoordinator(hass, entry, client)

    async def test_ble_startup_without_proxy_then_recovery(self):
        for minimum, maximum, retries in (
            (30, 300, [30, 60, 120, 240, 300]),
            (45, 150, [45, 90, 150]),
            (50, 50, [50, 50]),
        ):
            with self.subTest(minimum=minimum, maximum=maximum):
                coordinator = self.coordinator({
                    "adaptive_polling": True,
                    "min_poll_interval": minimum,
                    "max_poll_interval": maximum,
                })
                self.assertEqual(coordinator.update_interval, timedelta(seconds=minimum))
                client = CarLinkoClient(Mock(), "", "", "sam", "UTC", transport_mode="ble")
                client.get_vehicle_control_config = AsyncMock(return_value=None)
                client._ble_read = AsyncMock(return_value=None)
                client._cloud_state_candidate = AsyncMock()
                coordinator.client = client
                for count, seconds in enumerate(retries, 1):
                    coordinator.data = await coordinator._async_update_data()
                    self.assertFalse(coordinator.data["online"])
                    self.assertEqual(coordinator.polling.failures, count)
                    self.assertEqual(coordinator.update_interval, timedelta(seconds=seconds))
                client._ble_state_candidate = AsyncMock(return_value=reading(ignition_on=True))
                coordinator.data = await coordinator._async_update_data()
                self.assertEqual(coordinator.polling.failures, 0)
                self.assertEqual(coordinator.update_interval, timedelta(seconds=minimum))
                client._cloud_state_candidate.assert_not_awaited()

    async def test_fixed_and_reload(self):
        for options in ({}, {"adaptive_polling": False, "scan_interval": 210}):
            coordinator = self.coordinator(options)
            coordinator.client.poll_telemetry.return_value = reading(ignition_on=True)
            await coordinator._async_update_data()
            self.assertEqual(coordinator.update_interval, timedelta(seconds=options.get("scan_interval", 120)))
        adaptive = self.coordinator({"adaptive_polling": True})
        adaptive.client.poll_telemetry.return_value = reading()
        await adaptive._async_update_data()
        self.assertEqual(adaptive.update_interval, timedelta(seconds=300))

    async def test_parked_unlock_push_updates_schedule_after_freshness_gate(self):
        coordinator = self.coordinator({"adaptive_polling": True})
        coordinator.client.poll_telemetry.return_value = reading(source="cloud", lock_unlocked=False)
        coordinator.data = await coordinator._async_update_data()
        coordinator.async_set_updated_data = Mock()
        for odometer in (900, 1000):
            coordinator.client.decode_push.return_value = reading(
                source="websocket", lock_unlocked=True, odometer_km=odometer
            )
            coordinator.async_handle_push("unlock")
            expected = 300 if odometer == 900 else 30
            self.assertEqual(coordinator.update_interval, timedelta(seconds=expected))
        coordinator.async_set_updated_data.assert_called_once()

    async def test_failures_rejected_telemetry_and_push(self):
        coordinator = self.coordinator({"adaptive_polling": True})
        poll = coordinator.client.poll_telemetry
        poll.return_value = reading(ignition_on=True)
        coordinator.data = await coordinator._async_update_data()
        self.assertEqual(coordinator.update_interval, timedelta(seconds=30))

        poll.side_effect = CarLinkoConnectionError("unreachable")
        with self.assertRaises(UpdateFailed):
            await coordinator._async_update_data()
        poll.side_effect = None
        for count, result in enumerate((PollResult.REJECTED, reading(odometer_km=900)), start=2):
            poll.return_value = result
            await coordinator._async_update_data()
            self.assertEqual(coordinator.polling.failures, count)

        poll.return_value = None
        await coordinator._async_update_data()
        self.assertEqual(coordinator.update_interval, timedelta(seconds=240))

        coordinator.async_set_updated_data = Mock()
        for rejected in (None, reading(odometer_km=900)):
            coordinator.client.decode_push.return_value = rejected
            coordinator.async_handle_push("push")
            self.assertEqual(coordinator.polling.failures, 4)
        coordinator.async_set_updated_data.assert_not_called()

        coordinator.client.decode_push.return_value = reading(
            charging_status="charging", source="websocket"
        )
        coordinator.async_handle_push("push")
        self.assertEqual(coordinator.polling.failures, 0)
        coordinator.async_set_updated_data.assert_called_once()

        poll.side_effect = CarLinkoAuthError("expired")
        with self.assertRaises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

    async def test_rejected_and_stale_polls_back_off_without_replacing_data(self):
        for rejected in (PollResult.REJECTED, reading(odometer_km=900)):
            for adaptive in (False, True):
                with self.subTest(rejected=rejected, adaptive=adaptive):
                    coordinator = self.coordinator({"adaptive_polling": adaptive, "scan_interval": 75})
                    poll = coordinator.client.poll_telemetry
                    poll.return_value = reading(ignition_on=True)
                    coordinator.data = await coordinator._async_update_data()
                    original = coordinator.data.copy()
                    poll.return_value = rejected
                    for seconds in (30, 60, 120, 240, 300, 300):
                        coordinator.data = await coordinator._async_update_data()
                        self.assertEqual(coordinator.data["online"], rejected is not PollResult.REJECTED)
                        for key in ("last_reading", "data_source", "odometer_km", "ignition_on"):
                            self.assertEqual(coordinator.data[key], original[key])
                        self.assertEqual(
                            coordinator.update_interval, timedelta(seconds=seconds if adaptive else 75)
                        )

    async def test_held_poll_still_updates_firmware_version(self):
        coordinator = self.coordinator({})
        poll = coordinator.client.poll_telemetry
        poll.side_effect = [
            reading(fw_version="1.0.0"),
            reading(fw_version="1.0.1", odometer_km=0),
            reading(fw_version=None, odometer_km=0),
        ]
        for version in ("1.0.0", "1.0.1", "1.0.1"):
            coordinator.data = await coordinator._async_update_data()
            self.assertEqual(coordinator.data["fw_version"], version)
            self.assertEqual(coordinator.data["odometer_km"], 1000)

    async def test_recovery_after_held_polls(self):
        for fields, seconds in (({"ignition_on": True}, 30), ({"charging_status": "charging"}, 60), ({}, 300)):
            with self.subTest(fields=fields):
                coordinator = self.coordinator({"adaptive_polling": True})
                poll = coordinator.client.poll_telemetry
                poll.side_effect = [reading(), PollResult.REJECTED, reading(odometer_km=900), reading(**fields)]
                for _ in range(4):
                    coordinator.data = await coordinator._async_update_data()
                self.assertEqual(coordinator.polling.failures, 0)
                self.assertEqual(coordinator.update_interval, timedelta(seconds=seconds))

    async def test_manual_and_post_control_refresh(self):
        coordinator = self.coordinator({"adaptive_polling": True})
        client = CarLinkoClient(
            Mock(), "", "", "sam", "UTC", transport_mode="ble", ble_read=AsyncMock()
        )
        client.get_vehicle_control_config = AsyncMock()
        client._ble_state_candidate = AsyncMock(side_effect=lambda _: reading())
        coordinator.client = client

        await coordinator.async_refresh()
        await coordinator.async_refresh()
        self.assertEqual(coordinator.update_interval, timedelta(seconds=300))
        self.assertEqual(client._ble_state_candidate.await_count, 2)

        client._stash_fresh_blob("test status", "ble")
        client._decode_fresh_blob = Mock(return_value=reading(ignition_on=True))
        await coordinator.async_request_refresh()
        self.assertEqual(coordinator.update_interval, timedelta(seconds=30))
        self.assertEqual(client._ble_state_candidate.await_count, 2)
        client.get_vehicle_control_config.assert_awaited()

    async def test_transport_fallback_preserves_result(self):
        client = CarLinkoClient(
            Mock(), "", "", "sam", "UTC", transport_mode="ble_cloud", ble_read=AsyncMock()
        )
        client.get_vehicle_control_config = AsyncMock()
        client._ble_state_candidate = AsyncMock(return_value=reading())
        client._cloud_state_candidate = AsyncMock(return_value=reading(source="cloud"))
        self.assertEqual((await client.poll_telemetry("car"))["source"], "ble")
        client._cloud_state_candidate.assert_not_awaited()

        client._ble_state_candidate.return_value = PollResult.REJECTED
        self.assertEqual((await client.poll_telemetry("car"))["source"], "cloud")
        client._cloud_state_candidate.return_value = None
        self.assertIs(await client.poll_telemetry("car"), PollResult.REJECTED)

    def options_flow(self, setup_mode, options):
        entry = SimpleNamespace(data={"setup_mode": setup_mode}, options=options)
        return CarLinkoOptionsFlow(entry)

    async def submit_options(self, flow, mode, intervals):
        form = await flow.async_step_init()
        schema = form["data_schema"]
        fields = list(schema.schema)
        adaptive = "adaptive_polling"
        self.assertEqual(fields[0], "combine_windows" if form["step_id"] == "offline" else "transport_mode")
        supplied = {adaptive: mode}
        if form["last_step"]:
            conditions = {str(field.schema): field.visible for field in fields if field.visible is not None}
            self.assertEqual(list(conditions), ["scan_interval", "min_poll_interval", "max_poll_interval"])
            self.assertEqual(conditions["scan_interval"], {"field": adaptive, "value": False})
            for key in ("min_poll_interval", "max_poll_interval"):
                self.assertEqual(conditions[key], {"field": adaptive, "value": True})
            schema, supplied = data_entry_flow._strip_hidden_fields(schema, {**supplied, **intervals})
            return await flow.async_step_init(schema(supplied))

        self.assertEqual(fields[-1], adaptive)
        interval_form = await flow.async_step_init(schema(supplied))
        interval_schema = interval_form["data_schema"]
        self.assertEqual(
            list(interval_schema.schema),
            ["min_poll_interval", "max_poll_interval"] if mode else ["scan_interval"],
        )
        # Valid forms use schema defaults. Submit inactive fields directly to exercise
        # the defensive filtering when an old client includes values from another mode.
        return await flow.async_step_polling({**interval_schema({}), **intervals})

    async def test_switching_polling_mode_preserves_hidden_values(self):
        for setup_mode in ("account", "offline"):
            with self.subTest(setup_mode=setup_mode):
                flow = self.options_flow(setup_mode, {"scan_interval": 210})
                form = await flow.async_step_init()
                self.assertFalse(next(
                    field.default() for field in form["data_schema"].schema
                    if field == "adaptive_polling"
                ))

                enabled = await self.submit_options(flow, True, {
                    "scan_interval": -1, "min_poll_interval": 60, "max_poll_interval": 60,
                })
                self.assertEqual(enabled["data"]["scan_interval"], 210)
                self.assertEqual(enabled["data"]["min_poll_interval"], 60)
                self.assertTrue(enabled["data"]["adaptive_polling"])

                flow = self.options_flow(setup_mode, enabled["data"])
                disabled = await self.submit_options(
                    flow, False, {"min_poll_interval": -1, "max_poll_interval": -1},
                )
                self.assertFalse(disabled["data"]["adaptive_polling"])
                self.assertEqual(disabled["data"]["scan_interval"], 210)
                self.assertEqual(disabled["data"]["min_poll_interval"], 60)
                self.assertEqual(disabled["data"]["max_poll_interval"], 60)

                flow = self.options_flow(setup_mode, disabled["data"])
                restored = await self.submit_options(flow, True, {})
                self.assertEqual(restored["data"]["min_poll_interval"], 60)
                self.assertEqual(restored["data"]["max_poll_interval"], 60)
                if setup_mode == "offline":
                    self.assertEqual(restored["data"]["transport_mode"], "ble")
                    self.assertTrue(restored["data"]["telemetry_only"])

    async def test_polling_validates_only_visible_intervals(self):
        for setup_mode in ("account", "offline"):
            for adaptive, intervals, error in (
                (False, {"scan_interval": 29}, "scan_interval"),
                (True, {"min_poll_interval": 29}, "min_poll_interval"),
                (True, {"min_poll_interval": 60, "max_poll_interval": 30}, "max_poll_interval"),
            ):
                with self.subTest(setup_mode=setup_mode, error=error):
                    flow = self.options_flow(setup_mode, {})
                    form = await self.submit_options(flow, adaptive, intervals)
                    self.assertEqual(form["type"], "form")
                    self.assertIn(error, form["errors"])

    async def test_departure_during_poll_rechecks_ignition_over_https(self):
        coordinator = self.coordinator({"adaptive_polling": True})
        client = CarLinkoClient(
            Mock(), "", "", "sam", "UTC", transport_mode="ble_cloud"
        )
        coordinator.client = client
        client.get_vehicle_control_config = AsyncMock()
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_ble(_):
            started.set()
            await finish.wait()
            return reading()

        client._ble_state_candidate = AsyncMock(side_effect=slow_ble)
        client._cloud_state_candidate = AsyncMock(
            return_value=reading(ignition_on=True, source="cloud")
        )
        active = asyncio.create_task(coordinator.async_refresh())
        await asyncio.wait_for(started.wait(), 1)
        requests = [
            asyncio.create_task(coordinator.async_request_presence_refresh(departure=True))
            for _ in range(2)
        ]
        await asyncio.sleep(0)
        client._cloud_state_candidate.assert_not_called()
        finish.set()
        await asyncio.wait_for(asyncio.gather(active, *requests), 2)
        client._cloud_state_candidate.assert_awaited_once()
        client._ble_state_candidate.assert_awaited_once()
        self.assertEqual(coordinator.update_interval, timedelta(seconds=30))
        self.assertEqual(coordinator.data["data_source"], "cloud")

    def combined_coordinator(self):
        coordinator = self.coordinator({"adaptive_polling": True})
        client = CarLinkoClient(Mock(), "", "", "sam", "UTC", transport_mode="ble_cloud")
        client.get_vehicle_control_config = AsyncMock()
        client._ble_state_candidate = AsyncMock(side_effect=lambda _: reading())
        client._cloud_state_candidate = AsyncMock(side_effect=lambda _: reading(source="cloud"))
        coordinator.client = client
        return coordinator, client

    async def test_departure_interrupts_maximum_parked_interval(self):
        coordinator, client = self.combined_coordinator()
        coordinator.presence = Mock(is_home=True)
        await coordinator.async_refresh()
        self.assertEqual(coordinator.update_interval, timedelta(seconds=300))

        coordinator.presence.is_home = False
        client._cloud_state_candidate.side_effect = None
        client._cloud_state_candidate.return_value = reading(
            source="cloud", ignition_on=True
        )
        await coordinator.async_request_presence_refresh(departure=True)
        client._ble_state_candidate.assert_awaited_once()
        client._cloud_state_candidate.assert_awaited_once()
        self.assertEqual(coordinator.update_interval, timedelta(seconds=30))

    async def test_stale_presence_requests_discarded_after_poll(self):
        for departure, current in ((False, False), (False, None), (True, None)):
            with self.subTest(departure=departure, current=current):
                coordinator, client = self.combined_coordinator()
                coordinator.presence = Mock(is_home=not departure)
                async with coordinator._poll_lock:
                    task = asyncio.create_task(
                        coordinator.async_request_presence_refresh(departure)
                    )
                    await asyncio.sleep(0)
                    self.assertIsNotNone(coordinator._presence_pending)
                    coordinator.presence.is_home = current
                await asyncio.wait_for(task, 2)
                self.assertIsNone(coordinator._presence_pending)
                client._ble_state_candidate.assert_not_awaited()
                client._cloud_state_candidate.assert_not_awaited()

    async def test_live_ble_read_satisfies_arrival_during_poll(self):
        coordinator, client = self.combined_coordinator()
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_ble(_):
            started.set()
            await finish.wait()
            return reading()

        client._ble_state_candidate.side_effect = slow_ble
        active = asyncio.create_task(coordinator.async_refresh())
        await asyncio.wait_for(started.wait(), 1)
        arrival = asyncio.create_task(coordinator.async_request_presence_refresh())
        await asyncio.sleep(0)
        finish.set()
        await asyncio.wait_for(asyncio.gather(active, arrival), 2)
        client._ble_state_candidate.assert_awaited_once()
        client._cloud_state_candidate.assert_not_awaited()

    async def test_return_during_departure_read_survives_websocket_push(self):
        coordinator, client = self.combined_coordinator()
        await coordinator.async_refresh()
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_cloud(_):
            started.set()
            await finish.wait()
            return reading(source="cloud")

        client._cloud_state_candidate.side_effect = slow_cloud
        departure = asyncio.create_task(coordinator.async_request_presence_refresh(True))
        try:
            await asyncio.wait_for(started.wait(), 1)
            await coordinator.async_request_presence_refresh()
            client.decode_push = Mock(return_value=reading(source="websocket"))
            coordinator.async_handle_push("parked")
        finally:
            finish.set()
            await asyncio.wait_for(departure, 2)
        client._cloud_state_candidate.assert_awaited_once()
        self.assertEqual(client._ble_state_candidate.await_count, 2)
        self.assertEqual(coordinator.data["data_source"], "ble")

    async def test_fallback_after_departure_satisfies_pending_refresh(self):
        coordinator, client = self.combined_coordinator()
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_ble(_):
            started.set()
            await finish.wait()

        client._ble_state_candidate.side_effect = slow_ble
        active = asyncio.create_task(coordinator.async_refresh())
        await asyncio.wait_for(started.wait(), 1)
        departure = asyncio.create_task(coordinator.async_request_presence_refresh(True))
        await asyncio.sleep(0)
        finish.set()
        await asyncio.wait_for(asyncio.gather(active, departure), 2)
        client._cloud_state_candidate.assert_awaited_once()
        client._ble_state_candidate.assert_awaited_once()

    async def test_departure_preserves_newer_control_readback(self):
        coordinator, client = self.combined_coordinator()
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_ble(_):
            started.set()
            await finish.wait()
            return reading()

        client._ble_state_candidate.side_effect = slow_ble
        active = asyncio.create_task(coordinator.async_refresh())
        await asyncio.wait_for(started.wait(), 1)
        departure = asyncio.create_task(coordinator.async_request_presence_refresh(True))
        await asyncio.sleep(0)
        client._stash_fresh_blob("control result", "cloud")
        client._decode_fresh_blob = Mock(return_value=reading(source="cloud", ignition_on=True))
        finish.set()
        await asyncio.wait_for(asyncio.gather(active, departure), 2)
        client._decode_fresh_blob.assert_called_once_with("control result", "cloud")
        client._cloud_state_candidate.assert_not_awaited()

    async def test_parked_push_keeps_departure_pending(self):
        coordinator, client = self.combined_coordinator()
        await coordinator.async_refresh()
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_ble(_):
            started.set()
            await finish.wait()
            return reading()

        client._ble_state_candidate.side_effect = slow_ble
        active = asyncio.create_task(coordinator.async_request_refresh())
        await asyncio.wait_for(started.wait(), 1)
        departure = asyncio.create_task(coordinator.async_request_presence_refresh(True))
        await asyncio.sleep(0)
        client.decode_push = Mock(return_value=reading(source="websocket"))
        coordinator.async_handle_push("parked")
        finish.set()
        await asyncio.wait_for(asyncio.gather(active, departure), 2)
        client._cloud_state_candidate.assert_awaited_once()
        self.assertEqual(coordinator.data["data_source"], "cloud")

    async def test_ble_success_cancels_departure_queued_during_poll(self):
        coordinator, client = self.combined_coordinator()
        coordinator.presence = Mock(is_home=False)
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_ble(_):
            started.set()
            await finish.wait()
            coordinator.presence.is_home = True
            return reading()

        client._ble_state_candidate.side_effect = slow_ble
        active = asyncio.create_task(coordinator.async_refresh())
        await asyncio.wait_for(started.wait(), 1)
        departure = asyncio.create_task(
            coordinator.async_request_presence_refresh(departure=True)
        )
        await asyncio.sleep(0)
        finish.set()
        await asyncio.wait_for(asyncio.gather(active, departure), 2)

        client._ble_state_candidate.assert_awaited_once()
        client._cloud_state_candidate.assert_not_awaited()
        self.assertIsNone(coordinator._presence_pending)
        self.assertEqual(coordinator.data["data_source"], "ble")
