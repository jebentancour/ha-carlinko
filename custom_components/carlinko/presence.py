"""Track Bluetooth proximity independently of vehicle telemetry."""
from __future__ import annotations

from asyncio import TimerHandle
from collections.abc import Callable

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback

from .ble import advertisement_max_age

REDISCOVERY_COOLDOWN = 60
SCANNER_CHECK_INTERVAL = 15


class VehiclePresence:
    """Track connectable advertisements for one vehicle address."""

    def __init__(
        self, hass: HomeAssistant, address: str | None, request_refresh: Callable[[], None],
        discover: Callable[[], str | None] | None = None,
    ) -> None:
        self._hass = hass
        self._address = address.upper() if address else None
        self._discover = discover
        self._request_refresh = request_refresh
        self._listeners: set[Callable[[], None]] = set()
        self._unsubscribe: list[Callable[[], None]] = []
        self._expiry: TimerHandle | None = None
        self._ignore_before = 0.0
        self._last_seen: float | None = None
        self._last_refresh: float | None = None
        self.is_home: bool | None = None

    @callback
    def async_start(self) -> None:
        """Seed presence from the cache before registering for live advertisements."""
        if self._unsubscribe or self._expiry is not None:
            return
        self._ignore_before = bluetooth.MONOTONIC_TIME()
        self._async_discover()

    @callback
    def _async_discover(self) -> None:
        self._expiry = None
        if not self._address:
            address = self._discover() if self._discover else None
            if not address:
                self._expiry = self._hass.loop.call_later(SCANNER_CHECK_INTERVAL, self._async_discover)
                return
            self._address = address.upper()
        info = bluetooth.async_last_service_info(self._hass, self._address, connectable=True)
        self._last_seen = info.time if info and info.time <= self._ignore_before else None
        self._async_check_expiry()
        self._unsubscribe = [
            bluetooth.async_register_callback(
                self._hass,
                self._async_advertisement,
                {"address": self._address, "connectable": True},
                bluetooth.BluetoothScanningMode.PASSIVE,
            ),
            bluetooth.async_track_unavailable(
                self._hass, self._async_unavailable, self._address, connectable=True
            ),
        ]

    @callback
    def async_stop(self) -> None:
        """Remove Bluetooth subscriptions and the presence timeout."""
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        self._async_cancel_expiry()

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to presence changes without subscribing to telemetry."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _async_set_home(self, value: bool | None) -> None:
        if value is self.is_home:
            return
        self.is_home = value
        for listener in tuple(self._listeners):
            listener()

    def _max_age(self) -> float:
        return advertisement_max_age(
            bluetooth.async_get_learned_advertising_interval(self._hass, self._address)
        )

    @callback
    def _async_cancel_expiry(self) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None

    def _scanners_available(self) -> bool:
        # Newer HA versions expose scanner health as well as registration counts.
        if current_scanners := getattr(bluetooth, "async_current_scanners", None):
            return any(scanner.connectable and scanner.scanning for scanner in current_scanners(self._hass))
        return bool(bluetooth.async_scanner_count(self._hass, connectable=True))

    @callback
    def _async_check_expiry(self) -> None:
        self._async_cancel_expiry()
        delay = SCANNER_CHECK_INTERVAL
        if self._scanners_available():
            now = bluetooth.MONOTONIC_TIME()
            # HA may suppress callbacks for unchanged payloads across proxies.
            info = bluetooth.async_last_service_info(self._hass, self._address, connectable=True)
            if info is not None:
                self._async_advertisement(info, None)
            remaining = (
                self._last_seen + self._max_age() - now if self._last_seen is not None else 0
            )
            self._async_set_home(remaining > 0)
            if remaining > 0:
                delay = min(delay, remaining)
        else:
            self._last_seen = None
            self._ignore_before = bluetooth.MONOTONIC_TIME()
            self._async_set_home(None)
        # Only checks local Bluetooth state. No scans or connections are started here.
        self._expiry = self._hass.loop.call_later(delay, self._async_check_expiry)

    @callback
    def _async_unavailable(self, _info: bluetooth.BluetoothServiceInfoBleak) -> None:
        # HA and CarLinko can have different expiry deadlines. Keep CarLinko's timeout.
        self._async_check_expiry()

    @callback
    def _async_advertisement(
        self, info: bluetooth.BluetoothServiceInfoBleak, _change: bluetooth.BluetoothChange | None
    ) -> None:
        now = bluetooth.MONOTONIC_TIME()
        if (
            not info.connectable
            or info.time > now
            or info.time <= self._ignore_before
            or (self._last_seen is not None and info.time <= self._last_seen)
            or now - info.time >= self._max_age()
        ):
            return

        was_away = self.is_home is False
        self._last_seen = info.time
        self._async_set_home(True)

        if was_away and (
            self._last_refresh is None or now - self._last_refresh >= REDISCOVERY_COOLDOWN
        ):
            self._last_refresh = now
            self._request_refresh()
