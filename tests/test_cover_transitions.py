"""Opening / closing states of the covers (run with Home Assistant installed).

    python -m unittest discover tests
"""
from __future__ import annotations

import asyncio
import importlib.util
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

if importlib.util.find_spec("homeassistant"):
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import frame

    from custom_components import carlinko
    from custom_components.carlinko import const, cover, cover_transitions
    from custom_components.carlinko.api import PollResult
    from custom_components.carlinko.coordinator import CarLinkoCoordinator

WINDOWS = ("window_front_left", "window_front_right", "window_rear_left", "window_rear_right")

ENTRY_DATA = {
    "vehicle_id": "car",
    "device_sn": "sn",
    "vehicle_plate": "plate",
    "vehicle_brand": "brand",
    "vehicle_model": "model",
}


def combined(windows):
    if "open" in windows:
        return "open"
    return "vent" if "vent" in windows else "closed"


def reading(windows=("closed",) * 4, **changes):
    return {
        "odometer_km": 1000,
        "source": "cloud",
        "liftgate_open": False,
        "sunroof_state": "closed",
        "sunshade_open": False,
        **dict(zip(WINDOWS, windows, strict=True)),
        "windows": combined(windows),
        "control_liftgate": True,
        "control_sunroof": True,
        "control_sunroof_tilt": True,
        "control_roof_sunshade": True,
        "control_windows_open": True,
        "control_windows_close": True,
        "control_windows_vent": True,
        **changes,
    }


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "Home Assistant required")
class TestCoverTransitions(unittest.IsolatedAsyncioTestCase):
    async def setup_covers(self, start=None, combine=False):
        """Coordinator and covers as the integration builds them, over a client that never reaches a car."""
        self.hass = Mock(is_stopping=False, loop=asyncio.get_running_loop())
        self.hass.async_run_hass_job.side_effect = lambda job, **_: job.target()
        self.hass.config_entries.async_entries.return_value = []
        self.entry = SimpleNamespace(
            entry_id="entry",
            data=ENTRY_DATA,
            options={const.CONF_COMBINE_WINDOWS: combine},
            async_create_background_task=lambda hass, coro, name: asyncio.create_task(coro),
        )
        self.client = Mock()
        self.client.send_control = AsyncMock()
        self.client.poll_telemetry = AsyncMock(return_value=start or reading())
        self.client.get_vehicle_control_config = AsyncMock(return_value=None)
        with patch.object(frame, "report_usage"):
            self.coordinator = CarLinkoCoordinator(self.hass, self.entry, self.client)
        self.addCleanup(self.coordinator.cover_transitions.async_cancel)
        await self.coordinator.async_refresh()
        # Commands ask for a refresh; each test delivers its readings explicitly.
        self.coordinator.async_request_refresh = AsyncMock()

        self.hass.data = {const.DOMAIN: {"entry": self.coordinator}}
        registry = Mock()
        registry.async_get_entity_id.return_value = None
        added = []
        with patch.object(cover.er, "async_get", return_value=registry):
            await cover.async_setup_entry(self.hass, self.entry, added.extend)
        self.covers = {entity.translation_key: entity for entity in added}
        # Every state written, per cover.
        self.written = {key: [] for key in self.covers}
        for key, entity in self.covers.items():
            unsub = self.coordinator.async_add_listener(
                lambda key=key, entity=entity: self.written[key].append(entity.state)
            )
            self.addCleanup(unsub)

    def states(self, *keys):
        return [self.covers[key].state for key in keys or self.covers]

    async def poll(self, state):
        self.client.poll_telemetry.return_value = state
        await self.coordinator.async_refresh()

    def push(self, state):
        self.client.decode_push.return_value = state
        self.coordinator.async_handle_push("blob")

    def hold_command(self):
        """Make the next command wait; returns (sent, finish)."""
        sent, finish = asyncio.Event(), asyncio.Event()

        async def send(*_):
            sent.set()
            await finish.wait()

        self.client.send_control.side_effect = send
        return sent, finish

    # ---- each cover ----

    async def test_open_and_close_each_cover(self):
        cases = (
            ("liftgate", "liftgate_open", False, True, const.CMD_LIFTGATE_OPEN, const.CMD_LIFTGATE_CLOSE),
            ("sunroof", "sunroof_state", "closed", "open", const.CMD_SUNROOF_OPEN, const.CMD_SUNROOF_CLOSE),
            (
                "roof_sunshade", "sunshade_open", False, True,
                const.CMD_ROOF_SUNSHADE_OPEN, const.CMD_ROOF_SUNSHADE_CLOSE,
            ),
        )
        for name, key, closed, opened, open_opcode, close_opcode in cases:
            with self.subTest(cover=name):
                await self.setup_covers()
                entity = self.covers[name]

                await entity.async_open_cover()
                self.client.send_control.assert_awaited_with("car", "sn", open_opcode)
                self.coordinator.async_request_refresh.assert_awaited_once()
                self.assertEqual(entity.state, "opening")
                others = [other for other in self.covers if other != name]
                self.assertEqual(set(self.states(*others)), {"closed"})
                await self.poll(reading(**{key: opened}))
                self.assertEqual(entity.state, "open")

                await entity.async_close_cover()
                self.client.send_control.assert_awaited_with("car", "sn", close_opcode)
                self.assertEqual(entity.state, "closing")
                await self.poll(reading(**{key: closed}))
                self.assertEqual(self.written[name], ["opening", "open", "closing", "closed"])

    async def test_state_written_before_the_command_is_answered(self):
        await self.setup_covers()
        sent, finish = self.hold_command()
        task = asyncio.create_task(self.covers["liftgate"].async_open_cover())
        await asyncio.wait_for(sent.wait(), 1)
        self.assertEqual(self.written["liftgate"], ["opening"])
        self.coordinator.async_request_refresh.assert_not_awaited()
        finish.set()
        await task

    async def test_entity_definitions(self):
        await self.setup_covers()
        self.assertEqual(
            {entity.unique_id: int(entity.supported_features) for entity in self.covers.values()},
            {
                "car_liftgate": 3,
                "car_sunroof": 7,
                "car_roof_sunshade": 3,
                **{f"car_{key}": 7 for key in WINDOWS},
            },
        )
        self.assertIsNone(self.covers["liftgate"].current_cover_position)
        self.assertIsNone(self.covers["roof_sunshade"].current_cover_position)
        self.assertEqual(self.covers["sunroof"].current_cover_position, 0)

    async def test_position_kept_while_moving(self):
        await self.setup_covers()
        sunroof = self.covers["sunroof"]
        await sunroof.async_open_cover()
        self.assertEqual((sunroof.state, sunroof.current_cover_position), ("opening", 0))

    # ---- direction ----

    async def test_vent_direction(self):
        for name, key, opcode in (
            ("sunroof", "sunroof_state", const.CMD_SUNROOF_TILT),
            ("windows", "windows", const.CMD_WINDOWS_VENT),
        ):
            vented = "tilted" if name == "sunroof" else "vent"
            for start, moving in (("closed", "opening"), ("open", "closing")):
                with self.subTest(cover=name, start=start):
                    await self.setup_covers(reading(windows=(start,) * 4, sunroof_state=start), combine=True)
                    entity = self.covers[name]
                    await entity.async_set_cover_position(position=10)
                    self.client.send_control.assert_awaited_once_with("car", "sn", opcode)
                    self.assertEqual(entity.state, moving)
                    await self.poll(reading(windows=("vent",) * 4, sunroof_state="tilted"))
                    self.assertEqual(self.coordinator.data[key], vented)
                    self.assertEqual((entity.state, entity.current_cover_position), ("open", 10))

    async def test_requested_position_picks_the_target(self):
        for position, opcode, state in (
            (0, const.CMD_SUNROOF_CLOSE, "closing"),
            (1, const.CMD_SUNROOF_TILT, "open"),
            (50, const.CMD_SUNROOF_TILT, "open"),
            (51, const.CMD_SUNROOF_OPEN, "opening"),
        ):
            with self.subTest(position=position):
                await self.setup_covers(reading(sunroof_state="tilted"))
                await self.covers["sunroof"].async_set_cover_position(position=position)
                self.client.send_control.assert_awaited_once_with("car", "sn", opcode)
                self.assertEqual(self.states("sunroof"), [state])

    async def test_low_position_opens_a_car_without_vent(self):
        await self.setup_covers(reading(control_sunroof_tilt=False, control_windows_vent=False))
        for name, opcode in (("sunroof", const.CMD_SUNROOF_OPEN), (WINDOWS[0], const.CMD_WINDOWS_OPEN)):
            await self.covers[name].async_set_cover_position(position=10)
            self.client.send_control.assert_awaited_with("car", "sn", opcode)

    async def test_already_there_sends_without_moving(self):
        await self.setup_covers()
        for name in self.covers:
            await self.covers[name].async_close_cover()
        self.assertEqual(self.client.send_control.await_count, len(self.covers))
        for states in self.written.values():
            self.assertEqual(set(states), {"closed"})

    async def test_unknown_position_sends_without_moving(self):
        start = reading()
        del start["sunshade_open"]
        await self.setup_covers(start)
        await self.covers["roof_sunshade"].async_open_cover()
        self.client.send_control.assert_awaited_once()
        self.assertIsNone(self.covers["roof_sunshade"].state)

    # ---- windows ----

    async def test_windows_move_together_and_finish_apart(self):
        await self.setup_covers()
        await self.covers[WINDOWS[2]].async_open_cover()
        self.client.send_control.assert_awaited_once_with("car", "sn", const.CMD_WINDOWS_OPEN)
        self.assertEqual(self.states(*WINDOWS), ["opening"] * 4)
        self.assertEqual(self.states("liftgate", "sunroof", "roof_sunshade"), ["closed"] * 3)

        await self.poll(reading(windows=("open", "closed", "closed", "closed")))
        self.assertEqual(self.states(*WINDOWS), ["open", "opening", "opening", "opening"])
        self.push(reading(windows=("open", "open", "closed", "open")))
        self.assertEqual(self.states(*WINDOWS), ["open", "open", "opening", "open"])
        await self.poll(reading(windows=("open",) * 4))
        self.assertEqual(self.states(*WINDOWS), ["open"] * 4)

    async def test_only_windows_away_from_the_target_move(self):
        await self.setup_covers(reading(windows=("closed", "vent", "open", "closed")))
        # Sent from a window that is already there.
        await self.covers[WINDOWS[1]].async_set_cover_position(position=10)
        self.assertEqual(self.states(*WINDOWS), ["opening", "open", "closing", "opening"])

    async def test_combined_windows(self):
        await self.setup_covers(combine=True)
        self.assertFalse(set(WINDOWS) & set(self.covers))
        windows = self.covers["windows"]
        await windows.async_open_cover()
        self.assertEqual(windows.state, "opening")
        await self.poll(reading(windows=("open",) * 4))
        self.assertEqual(windows.state, "open")

        await windows.async_close_cover()
        await self.poll(reading(windows=("closed", "closed", "open", "closed")))
        self.assertEqual(windows.state, "closing")
        await self.poll(reading())
        self.assertEqual(windows.state, "closed")

    # ---- confirmation ----

    async def test_reading_with_the_previous_state_does_not_confirm(self):
        await self.setup_covers()
        await self.covers["liftgate"].async_open_cover()
        await self.poll(reading())
        self.push(reading(source="websocket"))
        self.assertEqual(self.states("liftgate"), ["opening"])

    async def test_held_reading_does_not_confirm(self):
        await self.setup_covers()
        await self.covers["liftgate"].async_open_cover()
        for odometer in (999, 0, 5000):
            with self.subTest(odometer=odometer):
                await self.poll(reading(odometer_km=odometer, liftgate_open=True))
                self.push(reading(odometer_km=odometer, liftgate_open=True))
                self.assertEqual(self.states("liftgate"), ["opening"])

    async def test_held_reading_does_not_confirm_a_reversed_command(self):
        # The values a held or offline reading copies match the target here.
        await self.setup_covers()
        await self.covers["liftgate"].async_open_cover()
        await self.covers["liftgate"].async_close_cover()
        for state in (reading(odometer_km=999), None, PollResult.REJECTED):
            await self.poll(state)
            self.assertFalse(self.coordinator.data["liftgate_open"])
            self.assertEqual(self.states("liftgate"), ["closing"])

    async def test_websocket_push_confirms(self):
        await self.setup_covers()
        sent, finish = self.hold_command()
        task = asyncio.create_task(self.covers["liftgate"].async_open_cover())
        await asyncio.wait_for(sent.wait(), 1)
        self.push(reading(liftgate_open=True, source="websocket"))
        self.assertEqual(self.states("liftgate"), ["open"])
        finish.set()
        await task
        self.assertEqual(self.written["liftgate"], ["opening", "open"])

    async def test_transitions_stay_out_of_the_data(self):
        await self.setup_covers()
        before = dict(self.coordinator.data)
        await self.covers[WINDOWS[0]].async_open_cover()
        self.assertEqual(self.coordinator.data, before)

    # ---- timeout ----

    async def test_timeout_returns_to_the_last_state_and_refreshes_once(self):
        await self.setup_covers()
        with patch.object(cover_transitions, "COVER_TRANSITION_TIMEOUT", 0.02):
            await self.covers[WINDOWS[0]].async_open_cover()
        self.coordinator.async_request_refresh.reset_mock()
        self.assertEqual(self.states(*WINDOWS), ["opening"] * 4)
        await asyncio.sleep(0.06)
        self.assertEqual(self.states(*WINDOWS), ["closed"] * 4)
        self.assertEqual(self.written[WINDOWS[0]][-1], "closed")
        self.coordinator.async_request_refresh.assert_awaited_once()

    async def test_confirmed_command_does_not_time_out(self):
        await self.setup_covers()
        with patch.object(cover_transitions, "COVER_TRANSITION_TIMEOUT", 0.02):
            await self.covers["liftgate"].async_open_cover()
        await self.poll(reading(liftgate_open=True))
        self.coordinator.async_request_refresh.reset_mock()
        await asyncio.sleep(0.06)
        self.coordinator.async_request_refresh.assert_not_awaited()

    async def test_old_timeout_leaves_the_new_command(self):
        await self.setup_covers()
        with patch.object(cover_transitions, "COVER_TRANSITION_TIMEOUT", 0.02):
            await self.covers[WINDOWS[0]].async_open_cover()
        await self.covers[WINDOWS[3]].async_set_cover_position(position=10)
        self.coordinator.async_request_refresh.reset_mock()
        await asyncio.sleep(0.06)
        self.assertEqual(self.states(*WINDOWS), ["opening"] * 4)
        self.coordinator.async_request_refresh.assert_not_awaited()

    # ---- failed, cancelled and replaced commands ----

    async def test_failed_command_clears_and_raises(self):
        await self.setup_covers()
        error = HomeAssistantError("refused")
        self.client.send_control.side_effect = error
        with self.assertRaises(HomeAssistantError) as raised:
            await self.covers[WINDOWS[0]].async_open_cover()
        self.assertIs(raised.exception, error)
        for key in WINDOWS:
            self.assertEqual(self.written[key], ["opening", "closed"])
        self.coordinator.async_request_refresh.assert_not_awaited()

    async def test_cancelled_command_clears(self):
        await self.setup_covers()
        sent, _ = self.hold_command()
        task = asyncio.create_task(self.covers["sunroof"].async_open_cover())
        await asyncio.wait_for(sent.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.states("sunroof"), ["closed"])

    async def test_opposite_command_midway(self):
        await self.setup_covers()
        for name in ("liftgate", "sunroof", WINDOWS[0]):
            with self.subTest(cover=name):
                entity = self.covers[name]
                await entity.async_open_cover()
                await entity.async_close_cover()
                self.assertEqual(entity.state, "closing")
                # Repeating the command keeps the direction.
                await entity.async_close_cover()
                self.assertEqual(entity.state, "closing")
                await self.poll(reading())
                self.assertEqual(entity.state, "closed")

    async def test_opposite_window_command_after_one_arrived(self):
        await self.setup_covers()
        await self.covers[WINDOWS[0]].async_open_cover()
        await self.poll(reading(windows=("open", "closed", "closed", "closed")))
        await self.covers[WINDOWS[1]].async_close_cover()
        self.assertEqual(self.states(*WINDOWS), ["closing"] * 4)

    async def test_old_failure_leaves_the_new_command(self):
        await self.setup_covers()
        sent, fail = asyncio.Event(), asyncio.Event()

        async def send(_vehicle, _sn, opcode):
            if opcode == const.CMD_WINDOWS_OPEN:
                sent.set()
                await fail.wait()
                raise HomeAssistantError("no reply")

        self.client.send_control.side_effect = send
        old = asyncio.create_task(self.covers[WINDOWS[0]].async_open_cover())
        await asyncio.wait_for(sent.wait(), 1)
        await self.covers[WINDOWS[1]].async_close_cover()
        fail.set()
        with self.assertRaises(HomeAssistantError):
            await old
        self.assertEqual(self.states(*WINDOWS), ["closing"] * 4)

    async def test_toggle_retries_a_failed_close(self):
        await self.setup_covers(reading(liftgate_open=True))
        self.client.send_control.side_effect = HomeAssistantError("refused")
        for _ in range(2):
            with self.assertRaises(HomeAssistantError):
                await self.covers["liftgate"].async_toggle()
            self.client.send_control.assert_awaited_with("car", "sn", const.CMD_LIFTGATE_CLOSE)

    # ---- unload ----

    async def test_unload_cancels_an_active_transition(self):
        await self.setup_covers()
        on_unload = []
        entry = Mock(entry_id="entry", data=ENTRY_DATA, options={}, async_on_unload=on_unload.append)
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        self.hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        self.client.control_config_raw = None
        self.coordinator.async_config_entry_first_refresh = AsyncMock()
        with (
            patch.object(carlinko, "async_get_clientsession"),
            patch.object(carlinko, "CarLinkoClient", return_value=self.client),
            patch.object(carlinko, "CarLinkoCoordinator", return_value=self.coordinator),
            patch.object(carlinko, "_account_session"),
            patch.object(carlinko, "_resolve_identity", AsyncMock(return_value=("vin", "user"))),
            patch.object(carlinko, "_remove_websocket_entities"),
        ):
            self.assertTrue(await carlinko.async_setup_entry(self.hass, entry))

        sent, _ = self.hold_command()
        with patch.object(cover_transitions, "COVER_TRANSITION_TIMEOUT", 0.02):
            task = asyncio.create_task(self.covers["liftgate"].async_open_cover())
            await asyncio.wait_for(sent.wait(), 1)
        self.assertEqual(self.states("liftgate"), ["opening"])
        written = list(self.written["liftgate"])

        self.assertTrue(await carlinko.async_unload_entry(self.hass, entry))
        for unload in on_unload:
            unload()
        await asyncio.sleep(0.06)
        self.assertEqual(self.written["liftgate"], written)
        self.coordinator.async_request_refresh.assert_not_awaited()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.written["liftgate"], written)


if __name__ == "__main__":
    unittest.main()
