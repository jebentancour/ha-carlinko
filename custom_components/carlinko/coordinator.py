"""Coordinate CarLinko push, fallback polling and BLE telemetry."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

import aiohttp

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import CarLinkoClient
from .blob import decode_control_config
from .cloud import CarLinkoAuthError, CarLinkoConnectionError
from .const import (
    CLOUD_TELEMETRY_PUSH,
    CONF_BLE_ADDRESS,
    CONF_CLOUD_TELEMETRY,
    CONF_SCAN_INTERVAL,
    CONF_TRANSPORT_MODE,
    CONF_VEHICLE_ID,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TRANSPORT_MODE,
    DOMAIN,
    TRANSPORT_BLE,
    TRANSPORT_BLE_CLOUD,
)

_LOGGER = logging.getLogger(__name__)

# Largest odometer increase accepted between two readings; a bigger jump is treated as a corrupt
# frame rather than real distance, so it can't poison the freshness gate and freeze the sensors.
MAX_ODOMETER_JUMP_KM = 5000


class CarLinkoCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Merges cloud + BLE telemetry each cycle, keeping only states no older than the last accepted."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: CarLinkoClient) -> None:
        self.client = client
        self.vehicle_id = entry.data[CONF_VEHICLE_ID]
        self._ble_address: str | None = entry.data.get(CONF_BLE_ADDRESS)
        # Highest odometer accepted so far: our rudimentary freshness clock (it only ever grows).
        self._last_odometer: int | None = None
        self._entry = entry
        self._interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        transport = entry.options.get(CONF_TRANSPORT_MODE, DEFAULT_TRANSPORT_MODE)
        self._hybrid = transport == TRANSPORT_BLE_CLOUD
        self._stream = (
            client.telemetry_stream(self.vehicle_id)
            if transport != TRANSPORT_BLE
            and entry.options.get(CONF_CLOUD_TELEMETRY, CLOUD_TELEMETRY_PUSH) == CLOUD_TELEMETRY_PUSH
            else None
        )
        self._stream_tasks: list[asyncio.Task] = []
        self._last_push: float | None = None
        self._data_revision = 0
        self._frame_received = asyncio.Event()
        self._stream_disconnected = asyncio.Event()
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None if self._stream else timedelta(seconds=self._interval),
        )

    def _ble_present(self) -> bool:
        """Whether the car is currently in BLE range (i.e. 'home'). False if no BLE address known."""
        if not self._ble_address:
            return False
        return bluetooth.async_address_present(self.hass, self._ble_address, connectable=True)

    def async_start_stream(self) -> None:
        """Start the stream after vehicle metadata has loaded."""
        if self._stream is not None and not self._stream_tasks:
            self._stream_tasks.append(
                self.hass.async_create_background_task(self._listen(), f"{DOMAIN} WebSocket")
            )

    def async_start_fallback(self) -> None:
        """Start periodic refreshes once the platforms have loaded."""
        if self._stream is not None:
            self._stream_tasks.append(
                self.hass.async_create_background_task(
                    self._refresh_when_due(), f"{DOMAIN} telemetry refresh"
                )
            )

    async def async_stop_stream(self) -> None:
        """Stop the stream and any fallback refresh before unloading the entry."""
        for task in self._stream_tasks:
            task.cancel()
        await asyncio.gather(*self._stream_tasks, return_exceptions=True)
        self._stream_tasks.clear()

    async def _listen(self) -> None:
        """Reconnect the stream without delaying the polling scheduler."""
        assert self._stream is not None
        delay = 3
        while True:
            try:
                await self._stream.listen(self._receive_frame)
            except CarLinkoAuthError:
                self._entry.async_start_reauth(self.hass)
                return
            except (CarLinkoConnectionError, aiohttp.ClientError, OSError, ValueError, TimeoutError) as err:
                _LOGGER.debug("CarLinko WebSocket interrupted (%s)", type(err).__name__)
            finally:
                if self._last_push is not None:
                    self._last_push = None
                    self._stream_disconnected.set()
                    delay = 3
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)

    async def _refresh_when_due(self) -> None:
        """Poll when push goes stale and keep BLE reads on their own cadence."""
        delay = self._interval
        while True:
            try:
                await asyncio.wait_for(self._stream_disconnected.wait(), timeout=delay)
            except TimeoutError:
                pass
            self._stream_disconnected.clear()
            if not self._hybrid and self._last_push is not None:
                remaining = self._interval - (time.monotonic() - self._last_push)
                if remaining > 0:
                    # A push may have arrived after the timer was armed.
                    delay = remaining
                    continue
            await self.async_request_refresh()
            delay = self._interval

    def _push_is_fresh(self) -> bool:
        return self._last_push is not None and time.monotonic() - self._last_push < self._interval

    def _receive_frame(self, blob: str) -> None:
        candidate = self.client.websocket_telemetry(blob)
        if candidate is None or not self._accepts_odometer(candidate):
            return
        if self._last_push is None:
            _LOGGER.debug("Accepted telemetry from the CarLinko WebSocket")
        self._last_push = time.monotonic()
        self._data_revision += 1
        self._frame_received.set()
        self.async_set_updated_data(self._accept(candidate, self._ble_present()))

    async def _probe_stream(self) -> None:
        """Let a quiet stream supply a snapshot before resorting to cloud polling."""
        if self._stream is None or self._push_is_fresh():
            return
        self._frame_received.clear()
        if await self._stream.request_snapshot():
            await self._wait_for_frame()

    async def _wait_for_frame(self) -> None:
        try:
            await asyncio.wait_for(self._frame_received.wait(), timeout=5)
        except TimeoutError:
            pass

    async def async_request_refresh(self) -> None:
        """Publish command readback before a push can cancel a debounced refresh."""
        if (
            self._stream is not None
            and self.data is not None
            and (control := self.client.take_control_telemetry()) is not None
        ):
            if self._accepts_odometer(control):
                self._data_revision += 1
                self.async_set_updated_data(self._accept(control, self._ble_present()))
                return
        await super().async_request_refresh()

    async def _async_update_data(self) -> dict[str, Any]:
        revision = self._data_revision
        bootstrapping = self.data is None and self._stream is not None
        try:
            if bootstrapping:
                # Capabilities must be available before decoding push frames. Start the stream
                # alongside the initial read, which also obtains the firmware version.
                await self.client.get_vehicle_control_config(self.vehicle_id)
                self.async_start_stream()
            elif self.data is not None:
                await self._probe_stream()
            include_cloud = not self._push_is_fresh()
            if self._stream is not None and include_cloud:
                _LOGGER.debug("Reading CarLinko telemetry over HTTPS")
            candidates = await self.client.poll_telemetry(self.vehicle_id, include_cloud=include_cloud)
        except CarLinkoAuthError as err:
            raise ConfigEntryAuthFailed(f"CarLinko login rejected: {err}") from err
        except CarLinkoConnectionError as err:
            if bootstrapping and self._stream_tasks and self.data is None:
                await self._wait_for_frame()
            if self._data_revision != revision and self.data is not None:
                return self.data
            raise UpdateFailed(f"Could not reach CarLinko: {err}") from err

        # Keep a newer push or command readback when an older poll finishes.
        if self._data_revision != revision and self.data is not None:
            firmware = next((item["fw_version"] for item in candidates if item.get("fw_version")), None)
            candidates = [item for item in candidates if item.get("source") == "ble"]
            candidates.append({**self.data, "fw_version": firmware or self.data.get("fw_version")})
        elif not candidates and self._push_is_fresh() and self.data is not None:
            return {**self.data, "ble_present": self._ble_present()}

        ble_present = self._ble_present()

        if not candidates:
            # No source responded: keep last-known values, just flag the car offline.
            previous = dict(self.data) if self.data else {}
            # Capability flags come from /user/vehicle, which answers even while the car is offline;
            # merge them so capability-dependent entities are still created on a first cold refresh.
            try:
                control_config = await self.client.get_vehicle_control_config(self.vehicle_id)
            except CarLinkoConnectionError as err:
                raise UpdateFailed(f"Could not reach CarLinko: {err}") from err
            previous.update(decode_control_config(control_config))
            previous["online"] = False
            previous["ble_present"] = ble_present
            return previous

        # Freshest candidate this cycle; on an odometer tie prefer BLE (the more local source).
        best = max(
            candidates,
            key=lambda candidate: (
                candidate.get("odometer_km") if candidate.get("odometer_km") is not None else -1,
                candidate.get("source") == "ble",
            ),
        )
        if not self._accepts_odometer(best):
            # Keep the last reading when a stale or corrupt frame arrives.
            return {**(self.data or {}), "online": True, "ble_present": ble_present}
        return self._accept(best, ble_present)

    def _accepts_odometer(self, candidate: dict[str, Any]) -> bool:
        odometer = candidate.get("odometer_km")
        return odometer is None or self._last_odometer is None or (
            self._last_odometer <= odometer <= self._last_odometer + MAX_ODOMETER_JUMP_KM
        )

    def _accept(self, candidate: dict[str, Any], ble_present: bool) -> dict[str, Any]:
        odometer = candidate.get("odometer_km")
        if odometer is not None:
            self._last_odometer = odometer
        return {**candidate, "online": True, "data_source": candidate.get("source"), "ble_present": ble_present}
