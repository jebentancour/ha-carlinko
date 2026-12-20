"""Adaptive polling integration checks (run with Home Assistant installed)."""
from __future__ import annotations

import asyncio
import importlib.util
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

if importlib.util.find_spec("homeassistant"):
    from homeassistant.exceptions import ConfigEntryAuthFailed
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
        return CarLinkoCoordinator(hass, entry, client)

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
        for result in (PollResult.REJECTED, reading(odometer_km=900)):
            poll.return_value = result
            await coordinator._async_update_data()
            self.assertEqual(coordinator.polling.failures, 1)

        poll.return_value = None
        await coordinator._async_update_data()
        self.assertEqual(coordinator.update_interval, timedelta(seconds=60))

        coordinator.async_set_updated_data = Mock()
        for rejected in (None, reading(odometer_km=900)):
            coordinator.client.decode_push.return_value = rejected
            coordinator.async_handle_push("push")
            self.assertEqual(coordinator.polling.failures, 2)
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

    async def test_offline_options(self):
        entry = SimpleNamespace(data={"setup_mode": "offline"}, options={"scan_interval": 210})
        flow = CarLinkoOptionsFlow(entry)
        form = await flow.async_step_init()
        values = form["data_schema"]({})
        self.assertFalse(values["adaptive_polling"])
        self.assertEqual(values["scan_interval"], 210)
        for minimum, maximum, error in (
            (29, 300, "min_poll_interval"),
            (30.5, 300, "min_poll_interval"),
            (60, 30, "max_poll_interval"),
        ):
            result = await flow.async_step_init({
                **values, "min_poll_interval": minimum, "max_poll_interval": maximum,
            })
            self.assertIn(error, result["errors"])
        flow.async_create_entry = Mock()
        await flow.async_step_init({
            **values, "adaptive_polling": True, "min_poll_interval": 60, "max_poll_interval": 60,
        })
        saved = flow.async_create_entry.call_args.kwargs["data"]
        self.assertEqual(saved["transport_mode"], "ble")
        self.assertTrue(saved["telemetry_only"])
        self.assertEqual(saved["scan_interval"], 210)
