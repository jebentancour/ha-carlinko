"""Track Bluetooth proximity independently of vehicle telemetry."""

from __future__ import annotations

import logging
from asyncio import TimerHandle
from collections.abc import Callable

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback

from .ble import advertisement_max_age

_LOGGER = logging.getLogger(__name__)
REDISCOVERY_COOLDOWN = 60
SCANNER_CHECK_INTERVAL = 15
CONNECTION_GRACE = 30


class VehiclePresence:
    """Track connectable advertisements for one vehicle address."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str | None,
        request_refresh: Callable[[], None],
        discover: Callable[[], str | None] | None = None,
        on_departure: Callable[[], None] | None = None,
    ) -> None:
        self._hass = hass
        self._address = address.upper() if address else None
        self._discover = discover
        self._request_refresh = request_refresh
        self._on_departure = on_departure
        self._listeners: set[Callable[[], None]] = set()
        self._unsubscribe: list[Callable[[], None]] = []
        self._expiry: TimerHandle | None = None
        self._ignore_before = 0.0
        self._last_seen: float | None = None
        self._last_refresh: float | None = None
        self._arrival_due: float | None = None
        self._scanner_count: int | None = None
        self._scanner_sources: set[str] | None = None
        self._last_source: str | None = None
        self._ble_seen: float | None = None
        self._started = False
        self._observe_until = 0.0
        self._connected = False
        self._last_confirmed: bool | None = None
        self.is_home: bool | None = None

    @callback
    def async_start(self) -> None:
        """Seed presence from the cache before registering for live advertisements."""
        if self._started:
            return
        self._started = True
        self._ignore_before = bluetooth.MONOTONIC_TIME()
        self.is_home = None
        self._last_confirmed = None
        self._scanner_count = None
        self._scanner_sources = None
        self._observe_until = 0.0
        self._arrival_due = None
        self._async_discover()

    @callback
    def _async_discover(self) -> None:
        self._expiry = None
        if not self._address:
            address = self._discover() if self._discover else None
            if not address:
                self._expiry = self._hass.loop.call_later(
                    SCANNER_CHECK_INTERVAL, self._async_discover
                )
                return
            self._address = address.upper()
        info = bluetooth.async_last_service_info(
            self._hass, self._address, connectable=True
        )
        self._last_seen = (
            info.time if info and info.time <= self._ignore_before else None
        )
        self._last_source = (
            getattr(info, "source", None) if self._last_seen is not None else None
        )
        if self._ble_seen is not None and (
            self._last_seen is None or self._ble_seen >= self._last_seen
        ):
            self._last_seen = self._ble_seen
            self._last_source = None
        self._async_check_expiry()
        if (
            self.is_home
            and self._last_seen is not None
            and self._last_seen > self._ignore_before
            and self._ble_seen is None
        ):
            self._schedule_arrival()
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
        self._started = False
        self._ble_seen = None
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
        _LOGGER.debug("BLE presence changed from %s to %s", self.is_home, value)
        departed = self.is_home is True and value is False
        if value is not None:
            self._last_confirmed = value
        self.is_home = value
        if not value:
            self._arrival_due = None
        if departed and self._on_departure:
            self._on_departure()
        for listener in tuple(self._listeners):
            listener()

    @callback
    def async_connection_changed(self, connected: bool) -> None:
        """Only an established session can defer an existing expiry."""
        self._connected = connected

    @callback
    def async_ble_success(self, address: str | None = None) -> None:
        """A successful local exchange proves proximity and already read the car."""
        self._ble_seen = bluetooth.MONOTONIC_TIME()
        # A completed exchange already satisfies a return, even during scanner recovery.
        self._last_confirmed = True
        if not self._address and address:
            self._address = address.upper()
            if self._started:
                self._async_cancel_expiry()
                self._async_discover()
        if self._started and self._address and self._scanners_available():
            self._arrival_due = None
            self._last_seen = self._ble_seen
            self._last_source = None
            self._async_set_home(True)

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
        sources = None
        registered = False
        if current_scanners := getattr(bluetooth, "async_current_scanners", None):
            sources = set()
            for scanner in current_scanners(self._hass):
                if not scanner.connectable:
                    continue
                registered = True
                if scanner.scanning or getattr(scanner, "connecting_count", 0):
                    sources.add(scanner.source)
            count = len(sources)
        else:
            count = bluetooth.async_scanner_count(self._hass, connectable=True)
        previous = self._scanner_count
        previous_sources = self._scanner_sources
        self._scanner_count = count
        self._scanner_sources = sources
        if sources is not None:
            coverage_lost = (
                bool(previous_sources) and sources.isdisjoint(previous_sources)
            ) or (self._last_source is not None and self._last_source not in sources)
        else:
            coverage_lost = previous is not None and count < previous
        # A quiet proxy can disappear entirely without changing the active count.
        keep_away = registered and self.is_home is False
        if (
            count != previous
            or sources != previous_sources
            or (not count and not registered and self.is_home is False)
        ):
            now = bluetooth.MONOTONIC_TIME()
            _LOGGER.debug("Available connectable Bluetooth scanners: %d", count)
            if not count or coverage_lost:
                last_seen = self._last_seen
                self._last_seen = None
                self._last_source = None
                if not count or sources is None:
                    self._ignore_before = now
                elif last_seen is not None:
                    self._ignore_before = max(self._ignore_before, last_seen)
                if not keep_away:
                    self._async_set_home(None)
            if count and (previous == 0 or coverage_lost):
                self._observe_until = now + self._max_age()
        return count > 0

    @callback
    def _async_check_expiry(self) -> None:
        self._async_cancel_expiry()
        delay = SCANNER_CHECK_INTERVAL
        if self._scanners_available():
            now = bluetooth.MONOTONIC_TIME()
            # HA may suppress callbacks for unchanged payloads across proxies.
            info = bluetooth.async_last_service_info(
                self._hass, self._address, connectable=True
            )
            if info is not None:
                self._async_advertisement(info, None)
            remaining = (
                self._last_seen + self._max_age() - now
                if self._last_seen is not None
                else 0
            )
            # Bound the extension relative to the last evidence, never a retry.
            if self._connected and self.is_home and remaining <= 0:
                remaining += CONNECTION_GRACE
            if remaining > 0:
                self._async_set_home(True)
                delay = min(delay, remaining)
                if self._arrival_due is not None:
                    if now >= self._arrival_due:
                        self._schedule_arrival()
                    else:
                        delay = min(delay, self._arrival_due - now)
            elif self.is_home is None and now < self._observe_until:
                delay = min(delay, self._observe_until - now)
            else:
                if self.is_home:
                    _LOGGER.debug("BLE presence expired after %.1fs", self._max_age())
                self._last_seen = None
                self._ignore_before = max(self._ignore_before, now - self._max_age())
                self._async_set_home(False)
        # Only checks local Bluetooth state. No scans or connections are started here.
        self._expiry = self._hass.loop.call_later(delay, self._async_check_expiry)

    @callback
    def _async_unavailable(self, _info: bluetooth.BluetoothServiceInfoBleak) -> None:
        # HA and CarLinko can have different expiry deadlines. Keep CarLinko's timeout.
        self._async_check_expiry()

    @callback
    def _async_advertisement(
        self,
        info: bluetooth.BluetoothServiceInfoBleak,
        _change: bluetooth.BluetoothChange | None,
    ) -> None:
        now = bluetooth.MONOTONIC_TIME()
        source = getattr(info, "source", None)
        if (
            not info.connectable
            or not self._scanners_available()
            or (
                self._scanner_sources is not None
                and source not in self._scanner_sources
            )
            or info.time > now
            or info.time <= self._ignore_before
            or (self._last_seen is not None and info.time <= self._last_seen)
            or now - info.time >= self._max_age()
        ):
            return

        was_away = self._last_confirmed is False
        self._last_seen = info.time
        self._last_source = source
        self._async_set_home(True)

        if was_away:
            self._schedule_arrival()

    def _schedule_arrival(self) -> None:
        """Defer a quick return until cooldown expires, provided the car stays home."""
        now = bluetooth.MONOTONIC_TIME()
        if (
            self._last_refresh is not None
            and now < self._last_refresh + REDISCOVERY_COOLDOWN
        ):
            self._arrival_due = self._last_refresh + REDISCOVERY_COOLDOWN
            _LOGGER.debug("Deferring arrival refresh during cooldown")
            return
        self._last_refresh = now
        self._arrival_due = None
        self._request_refresh()
