"""DataUpdateCoordinator: polls CarLinko telemetry (BLE first, then cloud) and takes WebSocket pushes, with an odometer freshness gate."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import CarLinkoClient
from .blob import decode_control_config, odometer_gate
from .cloud import CarLinkoAuthError, CarLinkoConnectionError
from .const import (
    CONF_ADAPTIVE_POLLING,
    CONF_MAX_POLL_INTERVAL,
    CONF_MIN_POLL_INTERVAL,
    CONF_SCAN_INTERVAL,
    CONF_VEHICLE_ID,
    DEFAULT_MAX_POLL_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)
from .cover_transitions import CoverTransitions
from .polling import AdaptivePolling
from .presence import VehiclePresence
from .ws_monitor import WebSocketMonitor

_LOGGER = logging.getLogger(__name__)


class CarLinkoCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls telemetry each cycle, keeping only states no older than the last accepted."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: CarLinkoClient) -> None:
        self.client = client
        self.vehicle_id = entry.data[CONF_VEHICLE_ID]
        self.presence: VehiclePresence | None = None
        self._poll_lock = asyncio.Lock()
        self._presence_pending: tuple[float, bool] | None = None
        self._presence_worker_running = False
        # Highest odometer accepted so far: our rudimentary freshness clock (it only ever grows).
        self._last_odometer: int | None = None
        # When the last reading with a real odometer was accepted (monotonic seconds).
        self._last_odometer_at: float | None = None
        # WebSocket monitor feeding async_handle_push, set by __init__.py when the WebSocket is on.
        self.ws_monitor: WebSocketMonitor | None = None
        # Platforms set up for this entry and whether controls are off (filled in by __init__.py).
        self.platforms: list[str] = []
        self.telemetry_only = False
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        self.polling: AdaptivePolling | None = None
        if entry.options.get(CONF_ADAPTIVE_POLLING, False):
            self.polling = AdaptivePolling(
                entry.options.get(CONF_MIN_POLL_INTERVAL, MIN_SCAN_INTERVAL),
                entry.options.get(CONF_MAX_POLL_INTERVAL, DEFAULT_MAX_POLL_INTERVAL),
            )
            interval = self.polling.interval
        _LOGGER.debug("Adaptive polling %s", "enabled" if self.polling else "disabled")
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )
        # Kept out of self.data, which held and offline readings copy.
        self.cover_transitions = CoverTransitions(
            hass,
            self.async_update_listeners,
            lambda: entry.async_create_background_task(
                hass, self.async_request_refresh(), f"{DOMAIN} cover refresh"
            ),
        )

    async def async_request_presence_refresh(self, departure: bool = False) -> None:
        """Coalesce transitions while allowing a new transition during a read."""
        if self._presence_pending is None or self._presence_pending[1] != departure:
            self._presence_pending = (time.monotonic(), departure)
        if self._presence_worker_running:
            return
        self._presence_worker_running = True
        try:
            while self._presence_pending is not None:
                if self._poll_lock.locked():
                    async with self._poll_lock:
                        pass
                self._discard_stale_presence_request()
                if self._presence_pending is not None:
                    # Pushes cancel HA's debounced requests. Use the coordinator's
                    # immediate refresh for this already coalesced, entry-owned task.
                    request = self._presence_pending
                    await self.async_refresh()
                    if self._presence_pending is request:
                        break  # A coordinator shutting down can decline a refresh.
        finally:
            self._presence_worker_running = False

    def _discard_stale_presence_request(self) -> None:
        if self._presence_pending is None or self.presence is None:
            return
        _, departure = self._presence_pending
        expected_home = not departure
        if self.presence.is_home is not expected_home:
            _LOGGER.debug("Skipping queued refresh after BLE presence changed")
            self._presence_pending = None

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._poll_lock:
            self._discard_stale_presence_request()
            request = self._presence_pending
            self._presence_pending = None
            if request and request[1]:
                self.client.set_departure_read(request[0])
            return await self._async_poll()

    async def _async_poll(self) -> dict[str, Any]:
        try:
            state = await self.client.poll_telemetry(self.vehicle_id)
        except CarLinkoAuthError as err:
            raise ConfigEntryAuthFailed(f"CarLinko login rejected: {err}") from err
        except CarLinkoConnectionError as err:
            if self.polling:
                self.update_interval = timedelta(seconds=self.polling.failed())
            raise UpdateFailed(f"Could not reach CarLinko: {err}") from err

        if not isinstance(state, dict):
            if self.polling:
                self.update_interval = timedelta(seconds=self.polling.failed())
            # Missing or rejected response: keep last-known values and flag the car offline.
            previous = dict(self.data) if self.data else {}
            # Capability flags come from /user/vehicle, which answers even while the car is offline;
            # merge them so capability-dependent entities are still created on a first cold refresh.
            try:
                control_config = await self.client.get_vehicle_control_config(self.vehicle_id)
            except CarLinkoConnectionError as err:
                raise UpdateFailed(f"Could not reach CarLinko: {err}") from err
            previous.update(decode_control_config(control_config))
            previous["online"] = False
            return previous

        accepted = self._accept(state)
        # Only a requested read counts as a failed attempt when the gate holds it.
        if self.polling and accepted is not state:
            self.update_interval = timedelta(seconds=self.polling.failed())
        pending = self._presence_pending
        if accepted is not state or pending is None:
            return accepted
        # Only a live read can satisfy an arrival queued during this poll.
        requested_at, departure = pending
        if (not departure and self.client.live_ble_read) or (
            departure
            and state.get("source") == "cloud"
            and self.client.fallback_started_at is not None
            and self.client.fallback_started_at >= requested_at
        ):
            self._presence_pending = None
        return accepted

    @callback
    def async_handle_push(self, blob: str) -> None:
        """Apply a status blob pushed on the WebSocket if it passes the same checks as a poll."""
        state = self.client.decode_push(blob)
        if state is None or self.data is None:
            return
        accepted = self._accept(state)
        if accepted is state:
            self.async_set_updated_data(accepted)
            self.client.notify_external_status(blob, "websocket")

    def _accept(self, state: dict[str, Any]) -> dict[str, Any]:
        """The new state if its odometer passes the freshness gate, otherwise the last values held."""
        odometer = state.get("odometer_km")
        now = time.monotonic()
        elapsed = now - self._last_odometer_at if self._last_odometer_at is not None else 0
        accepted, last_odometer = odometer_gate(odometer, self._last_odometer, elapsed)

        if not accepted:
            # Older than what we already have (a stale cloud reply after driving out of BLE range),
            # a partial frame without odometer, or an implausibly large jump (a corrupt frame that
            # slipped through): hold the last values instead of jumping.
            _LOGGER.debug(
                "Telemetry held: odometer %s km (%s) vs last accepted %s km",
                odometer,
                state.get("source"),
                self._last_odometer,
            )
            held = dict(self.data) if self.data else {}
            held["online"] = True
            # The version comes from its own query, so it is good even when the status is held.
            if state.get("fw_version"):
                held["fw_version"] = state["fw_version"]
            return held

        if last_odometer:
            self._last_odometer_at = now
        self._last_odometer = last_odometer
        state["online"] = True
        state["data_source"] = state.get("source")
        state["last_reading"] = dt_util.utcnow()
        self.cover_transitions.async_confirm(state)
        if self.polling:
            self.update_interval = timedelta(seconds=self.polling.accepted(state, now))
        return state
