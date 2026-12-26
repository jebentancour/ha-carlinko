"""Bluetooth presence tests using Home Assistant's public API boundary."""

from __future__ import annotations

import asyncio
import importlib.util
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

if importlib.util.find_spec("homeassistant"):
    from custom_components.carlinko import _setup_ble_transport, ble, presence
    from custom_components.carlinko.api import CarLinkoClient
    from custom_components.carlinko.binary_sensor import CarLinkoPresenceSensor
    from custom_components.carlinko.coordinator import CarLinkoCoordinator


@unittest.skipUnless(
    importlib.util.find_spec("homeassistant"), "Home Assistant required"
)
class TestPresence(unittest.TestCase):
    def setUp(self):
        self.address = "AA:BB:CC:DD:EE:FF"
        self.now = 100.0
        self.cached = None
        self.scanners = 2
        self.learned = None
        self.hass = Mock()
        self.refresh = Mock()
        self.cancel_advertisements = Mock()
        self.cancel_availability = Mock()
        self.advertisement = None
        self.unavailable = None
        patches = patch.multiple(
            presence.bluetooth,
            MONOTONIC_TIME=lambda: self.now,
            async_last_service_info=lambda *args, **kwargs: self.cached,
            async_get_learned_advertising_interval=lambda *args: self.learned,
            async_scanner_count=lambda *args, **kwargs: self.scanners,
            async_register_callback=self.register,
            async_track_unavailable=self.track,
        )
        patches.start()
        self.addCleanup(patches.stop)
        scanner_health = patch.object(
            presence.bluetooth, "async_current_scanners", None, create=True
        )
        scanner_health.start()
        self.addCleanup(scanner_health.stop)
        self.monitor = presence.VehiclePresence(self.hass, self.address, self.refresh)
        self.addCleanup(self.monitor.async_stop)

    def register(self, _hass, callback, matcher, mode):
        self.assertEqual(matcher, {"address": self.address, "connectable": True})
        self.assertIs(mode, presence.bluetooth.BluetoothScanningMode.PASSIVE)
        self.advertisement = callback
        if self.cached:
            callback(self.cached, None)
        return self.cancel_advertisements

    def track(self, _hass, callback, address, connectable):
        self.assertEqual(address, self.address)
        self.assertTrue(connectable)
        self.unavailable = callback
        return self.cancel_availability

    def receive(self, timestamp=None, **fields):
        info = SimpleNamespace(
            time=self.now if timestamp is None else timestamp,
            **{"connectable": True, **fields},
        )
        self.advertisement(info, None)

    def tick(self, now):
        self.now = now
        self.hass.loop.call_later.call_args.args[1]()

    def test_arrival_duplicates_and_departure(self):
        listener = Mock()
        remove_listener = self.monitor.async_add_listener(listener)
        self.monitor.async_start()
        self.assertIs(self.monitor.is_home, False)
        self.now = 120
        self.receive(source="proxy-a", rssi=-65)
        self.refresh.assert_called_once_with()
        self.now = 122
        self.receive(source="proxy-b", rssi=-40)
        self.receive(timestamp=121, source="proxy-a", rssi=-80)
        self.refresh.assert_called_once_with()
        self.tick(181)
        self.assertIs(self.monitor.is_home, True)
        self.tick(182)
        self.assertIs(self.monitor.is_home, False)
        self.refresh.assert_called_once_with()
        self.assertEqual(listener.call_count, 3)
        remove_listener()
        self.now = 183
        self.receive(source="proxy-b")
        self.assertEqual(self.refresh.call_count, 2)
        self.assertEqual(listener.call_count, 3)

    def test_cache_tracks_unchanged_payloads_from_other_proxies(self):
        self.cached = SimpleNamespace(time=99, connectable=True, source="one")
        self.monitor.async_start()
        self.cached = SimpleNamespace(time=158, connectable=True, source="two")
        self.tick(160)
        self.assertTrue(self.monitor.is_home)
        self.tick(218)
        self.assertFalse(self.monitor.is_home)
        self.tick(250)
        self.assertFalse(self.monitor.is_home)
        self.refresh.assert_not_called()
        self.cached.time = 255
        self.tick(260)
        self.tick(270)
        self.refresh.assert_called_once()

    def test_availability_and_learned_timeout(self):
        self.learned = 30
        self.cached = SimpleNamespace(time=99, connectable=True)
        self.monitor.async_start()
        self.assertIs(self.monitor.is_home, True)
        self.now = 165
        self.unavailable(self.cached)
        self.assertIs(self.monitor.is_home, True)
        self.tick(189)
        self.assertIs(self.monitor.is_home, False)
        self.refresh.assert_not_called()

    def test_proxy_outage_and_recovery(self):
        self.cached = SimpleNamespace(time=99, connectable=True)
        with patch.object(
            presence.bluetooth,
            "async_current_scanners",
            create=True,
            return_value=[
                SimpleNamespace(connectable=True, scanning=False, source="proxy")
            ],
        ) as current_scanners:
            self.monitor.async_start()
            self.assertIsNone(self.monitor.is_home)
            current_scanners.return_value[0].scanning = True
            self.tick(160)
            self.assertIsNone(self.monitor.is_home)
            self.tick(220)
            self.assertIs(self.monitor.is_home, False)
            self.now = 221
            self.receive(source="proxy")
            self.assertIs(self.monitor.is_home, True)
            self.refresh.assert_called_once_with()

    def test_only_car_proxy_goes_quiet_after_departure(self):
        proxy = SimpleNamespace(source="one", connectable=True, scanning=True)
        self.cached = SimpleNamespace(time=99, connectable=True, source="one")
        with patch.object(
            presence.bluetooth, "async_current_scanners", return_value=[proxy]
        ):
            self.monitor.async_start()
            self.tick(159)
            self.assertIs(self.monitor.is_home, False)
            proxy.scanning = False
            self.tick(191)
            self.assertIs(self.monitor.is_home, False)
            self.refresh.assert_not_called()
            proxy.scanning = True
            self.now = 300
            self.receive(source="one")
            self.receive(source="one")
            self.assertTrue(self.monitor.is_home)
            self.refresh.assert_called_once()

    def test_quiet_proxies_disconnect_then_return(self):
        one = SimpleNamespace(source="one", connectable=True, scanning=True)
        two = SimpleNamespace(source="two", connectable=True, scanning=False)
        with patch.object(
            presence.bluetooth, "async_current_scanners", return_value=[one, two]
        ) as scanners:
            self.monitor.async_start()
            scanners.return_value = [two]
            self.tick(115)
            self.assertIs(self.monitor.is_home, False)
            scanners.return_value = []
            self.tick(130)
            self.assertIsNone(self.monitor.is_home)
            scanners.return_value = [one]
            self.now = 140
            self.receive(timestamp=125, source="one")
            self.assertIsNone(self.monitor.is_home)
            self.receive(source="one")
            self.assertTrue(self.monitor.is_home)
            self.refresh.assert_called_once()

    def test_home_recovery_and_learned_timeout(self):
        self.learned = 40
        proxy = SimpleNamespace(source="one", connectable=True, scanning=True)
        self.cached = SimpleNamespace(time=99, connectable=True, source="one")
        departure = Mock()
        self.monitor._on_departure = departure
        with patch.object(
            presence.bluetooth, "async_current_scanners", return_value=[proxy]
        ) as scanners:
            self.monitor.async_start()
            scanners.return_value = []
            self.tick(115)
            self.assertIsNone(self.monitor.is_home)
            scanners.return_value = [proxy]
            self.now = 130
            self.receive(source="one")
            self.tick(249)
            self.assertTrue(self.monitor.is_home)
            self.refresh.assert_not_called()
            departure.assert_not_called()
            self.tick(250)
            self.assertIs(self.monitor.is_home, False)
            departure.assert_called_once()

    def test_ble_exchange_satisfies_arrival_while_scanner_unavailable(self):
        self.monitor.async_start()
        self.scanners = 0
        self.tick(115)
        self.monitor.async_ble_success()
        self.scanners = 1
        self.now = 120
        self.receive()
        self.assertTrue(self.monitor.is_home)
        self.refresh.assert_not_called()

    def test_legacy_count_only_recovery_after_away(self):
        self.monitor.async_start()
        self.scanners = 0
        self.tick(115)
        self.assertIsNone(self.monitor.is_home)
        self.scanners = 1
        self.now = 120
        self.receive()
        self.refresh.assert_called_once()

    def test_scanner_swap_and_connection_pause(self):
        departure = Mock()
        monitor = presence.VehiclePresence(
            self.hass, self.address, self.refresh, on_departure=departure
        )
        self.addCleanup(monitor.async_stop)
        one = SimpleNamespace(source="one", connectable=True, scanning=True)
        two = SimpleNamespace(source="two", connectable=True, scanning=True)
        self.cached = SimpleNamespace(time=99, connectable=True, source="one")
        with patch.object(
            presence.bluetooth, "async_current_scanners", return_value=[one, two]
        ) as scanners:
            monitor.async_start()
            scanners.return_value = [one]
            self.now = 110
            self.receive(source="one")
            self.assertTrue(monitor.is_home)
            one.scanning = False
            one.connecting_count = 1
            self.tick(120)
            self.assertTrue(monitor.is_home)
            scanners.return_value = [two]
            self.tick(170)
            self.assertIsNone(monitor.is_home)
            self.tick(230)
            self.assertIs(monitor.is_home, False)
            departure.assert_not_called()

    def test_startup_ble_success_outlives_cached_advertisement(self):
        self.cached = SimpleNamespace(time=40, connectable=True)
        self.monitor.async_ble_success(self.address)
        self.monitor.async_start()
        self.assertTrue(self.monitor.is_home)
        self.refresh.assert_not_called()

    def test_ble_success_resolves_address_without_extra_refresh(self):
        monitor = presence.VehiclePresence(
            self.hass, None, self.refresh, discover=lambda: None
        )
        self.addCleanup(monitor.async_stop)
        monitor.async_start()
        self.now = 110
        self.cached = SimpleNamespace(time=110, connectable=True)
        monitor.async_ble_success(self.address)
        self.assertTrue(monitor.is_home)
        self.assertIsNotNone(self.advertisement)
        self.refresh.assert_not_called()

    def test_proxy_loss_and_fresh_recovery(self):
        self.monitor.async_start()
        self.now = 105
        self.receive()
        self.scanners = 1
        self.tick(110)
        self.assertIsNone(self.monitor.is_home)
        self.now = 112
        self.receive()
        self.assertTrue(self.monitor.is_home)
        self.scanners = 0
        self.tick(120)
        self.scanners = 2
        self.tick(140)
        self.receive(timestamp=110)
        self.assertIsNone(self.monitor.is_home)
        self.now = 145
        self.receive()
        self.assertTrue(self.monitor.is_home)
        self.refresh.assert_called_once()

    def test_stale_replay_and_cooldown(self):
        self.cached = SimpleNamespace(time=30, connectable=True)
        self.monitor.async_start()
        self.assertIs(self.monitor.is_home, False)
        self.refresh.assert_not_called()

        self.now = 160
        self.receive(timestamp=105)
        self.refresh.assert_called_once_with()
        self.tick(165)
        self.assertIs(self.monitor.is_home, False)
        self.now = 166
        self.receive()
        self.assertIs(self.monitor.is_home, True)
        self.refresh.assert_called_once_with()

        self.tick(220)
        self.tick(221)
        self.assertEqual(self.refresh.call_count, 2)

    def test_delayed_discovery_subscribes_once(self):
        discover = Mock(side_effect=[None, self.address])
        monitor = presence.VehiclePresence(self.hass, None, self.refresh, discover)
        monitor.async_start()
        monitor.async_start()
        self.assertIsNone(monitor.is_home)
        self.cached = SimpleNamespace(time=110, connectable=True)
        self.tick(115)
        self.assertTrue(monitor.is_home)
        self.refresh.assert_called_once()
        monitor.async_start()
        monitor.async_stop()
        self.cancel_advertisements.assert_called_once()
        self.cancel_availability.assert_called_once()

    def test_confirmed_departure_only(self):
        departure = Mock()
        monitor = presence.VehiclePresence(
            self.hass, self.address, self.refresh, on_departure=departure
        )
        monitor.async_start()
        self.now = 101
        self.receive()
        self.scanners = 0
        self.tick(160)
        self.scanners = 1
        self.tick(170)
        self.tick(230)
        departure.assert_not_called()
        self.now = 235
        self.receive()
        self.tick(295)
        self.tick(310)
        departure.assert_called_once_with()
        monitor.async_stop()

    def test_established_connection_has_bounded_grace(self):
        self.cached = SimpleNamespace(time=99, connectable=True)
        self.monitor.async_start()
        self.monitor.async_connection_changed(True)
        self.tick(160)
        self.assertTrue(self.monitor.is_home)
        self.monitor.async_connection_changed(False)
        self.monitor.async_connection_changed(True)
        self.tick(189)
        self.assertFalse(self.monitor.is_home)
        self.monitor.async_connection_changed(False)
        self.monitor.async_ble_success()
        self.assertTrue(self.monitor.is_home)
        self.tick(248)
        self.assertTrue(self.monitor.is_home)
        self.tick(249)
        self.assertFalse(self.monitor.is_home)
        self.refresh.assert_not_called()

    def test_stop_and_reload(self):
        self.cached = SimpleNamespace(time=99, connectable=True)
        self.monitor.async_start()
        expiry = self.monitor._expiry
        self.monitor.async_stop()
        self.cancel_advertisements.assert_called_once()
        self.cancel_availability.assert_called_once()
        expiry.cancel.assert_called_once()
        self.monitor.async_start()
        self.assertIs(self.monitor.is_home, True)
        self.refresh.assert_not_called()

    def test_advertising_does_not_require_a_free_connection(self):
        self.monitor.async_start()
        self.now = 120
        self.receive(connectable=False)
        self.assertIs(self.monitor.is_home, False)
        self.receive()
        self.assertIs(self.monitor.is_home, True)
        self.refresh.assert_called_once_with()


@unittest.skipUnless(
    importlib.util.find_spec("homeassistant"), "Home Assistant required"
)
class TestPresenceIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_presence_only_writes_entity_state(self):
        hass = Mock(loop=asyncio.get_running_loop())
        refresh = Mock()
        monitor = presence.VehiclePresence(hass, "AA:BB:CC:DD:EE:FF", refresh)
        coordinator = Mock(presence=monitor)
        entry = SimpleNamespace(
            data={
                "vehicle_id": "car",
                "vehicle_plate": "Car",
                "vehicle_brand": "Brand",
                "vehicle_model": "Model",
                "device_sn": "123",
            }
        )
        sensor = CarLinkoPresenceSensor(coordinator, entry)
        sensor.hass = hass
        sensor.entity_id = "binary_sensor.car_at_home"
        sensor.async_write_ha_state = Mock()
        await sensor.async_added_to_hass()
        monitor._async_set_home(True)
        sensor.async_write_ha_state.assert_called_once()
        self.assertTrue(sensor.is_on)
        self.assertTrue(sensor.available)
        self.assertFalse(sensor.should_poll)
        self.assertEqual(coordinator.mock_calls, [])
        refresh.assert_not_called()

        await sensor.async_remove()
        monitor._async_set_home(False)
        sensor.async_write_ha_state.assert_called_once()

    async def test_departure_routing(self):
        for mode in ("ble", "cloud", "ble_cloud"):
            with self.subTest(mode=mode):
                client = CarLinkoClient(
                    Mock(), "", "", "sam", "UTC", transport_mode=mode
                )
                client.get_vehicle_control_config = AsyncMock()
                client._ble_state_candidate = AsyncMock(return_value={"source": "ble"})
                client._cloud_state_candidate = AsyncMock(
                    return_value={"source": "cloud"}
                )
                client.set_departure_read(0.0)
                client.set_departure_read(0.0)
                first = await client.poll_telemetry("car")
                second = await client.poll_telemetry("car")
                self.assertEqual(first["source"], "ble" if mode == "ble" else "cloud")
                self.assertEqual(
                    second["source"], "cloud" if mode == "cloud" else "ble"
                )
                self.assertEqual(
                    client._cloud_state_candidate.await_count,
                    {"ble": 0, "cloud": 2, "ble_cloud": 1}[mode],
                )

    async def test_return_before_queued_departure_restores_ble_priority(self):
        client = CarLinkoClient(
            Mock(), "", "", "sam", "UTC", transport_mode="ble_cloud"
        )
        client.get_vehicle_control_config = AsyncMock()
        client._ble_state_candidate = AsyncMock(return_value={"source": "ble"})
        client._cloud_state_candidate = AsyncMock()
        client.set_departure_read(0.0)
        client.set_departure_read(None)
        self.assertEqual(await client.poll_telemetry("car"), {"source": "ble"})
        client._cloud_state_candidate.assert_not_awaited()

    async def test_failed_attempt_and_serialized_ble_control(self):
        client = CarLinkoClient(Mock(), "", "", "sam", "UTC", transport_mode="ble")
        entry = SimpleNamespace(
            data={"device_sn": "123", "vehicle_id": "car", "ble_address": "AA"}
        )
        coordinator = Mock(client=client)
        await _setup_ble_transport(Mock(), entry, coordinator, "vin", "user")
        with (
            patch.object(
                ble,
                "async_read_telemetry",
                side_effect=ble.CarLinkoBleUnavailable("busy"),
            ),
            self.assertRaises(ble.CarLinkoBleUnavailable),
        ):
            await client._ble_read()
        coordinator.presence.async_ble_success.assert_not_called()
        coordinator.presence.async_connection_changed.assert_called_once_with(False)

        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_read(*args, on_connected):
            on_connected()
            entered.set()
            await release.wait()
            return "23", "24", "77"

        with (
            patch.object(ble, "async_read_telemetry", slow_read),
            patch.object(ble, "async_send_control", return_value=None) as send,
        ):
            reading = asyncio.create_task(client._ble_read())
            await entered.wait()
            control = asyncio.create_task(client._ble_send("opcode"))
            await asyncio.sleep(0)
            send.assert_not_awaited()
            release.set()
            await asyncio.gather(reading, control)
            send.assert_awaited_once()
            self.assertEqual(coordinator.presence.async_ble_success.call_count, 2)

    async def test_arrival_during_poll_queues_one_follow_up(self):
        coordinator = object.__new__(CarLinkoCoordinator)
        coordinator._poll_lock = asyncio.Lock()
        coordinator._presence_pending = None
        coordinator._presence_worker_running = False
        coordinator.presence = Mock(is_home=True)

        async def refresh():
            coordinator._presence_pending = None

        coordinator.async_refresh = AsyncMock(side_effect=refresh)
        async with coordinator._poll_lock:
            pending = asyncio.create_task(coordinator.async_request_presence_refresh())
            await asyncio.sleep(0)
            await coordinator.async_request_presence_refresh()
            coordinator.async_refresh.assert_not_awaited()
        await pending
        coordinator.async_refresh.assert_awaited_once()
