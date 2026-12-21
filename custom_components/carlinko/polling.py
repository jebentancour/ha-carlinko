"""Adaptive polling policy driven by accepted telemetry and monotonic time."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from .const import (
    POLL_BACKOFF_MULTIPLIER,
    POLL_BACKOFF_STAGE,
    POLL_CHARGING_MULTIPLIER,
    POLL_INACTIVITY_GRACE,
)

_LOGGER = logging.getLogger(__name__)
_ACTIVITY_FIELDS = (
    "door_front_left", "door_front_right", "door_rear_left", "door_rear_right",
    "lock_unlocked", "liftgate_open", "window_front_left", "window_front_right",
    "window_rear_left", "window_rear_right", "charging_connector", "ac_on",
)


class AdaptivePolling:
    """Keep vehicle inactivity and communication retries independent."""

    def __init__(self, minimum: int, maximum: int) -> None:
        self.minimum = minimum
        self.maximum = maximum
        self.interval = minimum
        self.mode = "communication_failure"
        self.failures = 0
        self._vehicle_mode: str | None = None
        self._inactive_since: float | None = None
        self._activity: dict[str, tuple[str | None, Any]] = {}

    def _select(self, mode: str, interval: int) -> int:
        if (mode, interval) != (self.mode, self.interval):
            _LOGGER.debug(
                "Adaptive polling: %s (%ss) → %s (%ss)",
                self.mode, self.interval, mode, interval,
            )
        self.mode, self.interval = mode, interval
        return interval

    def failed(self) -> int:
        """Back off consecutive failures without changing the last vehicle state."""
        self.failures += 1
        interval = self.interval
        if self.failures > 1:
            interval = min(self.maximum, interval * POLL_BACKOFF_MULTIPLIER)
        return self._select("communication_failure", interval)

    def accepted(self, state: Mapping[str, Any], now: float) -> int:
        """Evaluate a fresh reading, keeping missing values out of comparisons."""
        ignition = state.get("ignition_on")
        speed = state.get("speed_kmh")
        charging = state.get("charging_status")
        if ignition is True or (speed is not None and speed > 0):
            vehicle_mode = "active"
        elif charging in ("charging", "hot_charging"):
            vehicle_mode = "charging"
        elif ignition is False and speed == 0 and charging is not None:
            vehicle_mode = "inactive"
        else:
            # An incomplete reading cannot establish that the vehicle stopped.
            if self._vehicle_mode is None:
                return self.failed()
            vehicle_mode = self._vehicle_mode

        # Pushes compare against the latest known value. A poll from a different
        # transport may carry a cached snapshot, so it only seeds a new baseline.
        source = state.get("source")
        changed = False
        for key in _ACTIVITY_FIELDS:
            value = state.get(key)
            if value is None:
                continue
            if key in self._activity:
                previous_source, previous_value = self._activity[key]
                if (source == "websocket" or source == previous_source) and value != previous_value:
                    changed = True
            self._activity[key] = (source, value)

        if self.failures:
            _LOGGER.debug("Adaptive polling recovered after %s failed polls", self.failures)
            self.failures = 0

        previous_mode = self._vehicle_mode
        self._vehicle_mode = vehicle_mode
        if vehicle_mode == "active":
            return self._select("active", self.minimum)
        if vehicle_mode == "charging":
            return self._select(
                "charging", min(self.maximum, self.minimum * POLL_CHARGING_MULTIPLIER)
            )

        if changed or previous_mode in ("active", "charging"):
            self._inactive_since = now
            _LOGGER.debug("Adaptive polling inactivity grace period restarted")
        if self._inactive_since is None:
            return self._select("inactive", self.maximum)
        elapsed = now - self._inactive_since
        if elapsed < POLL_INACTIVITY_GRACE:
            return self._select("grace_period", self.minimum)

        steps = 1 + int((elapsed - POLL_INACTIVITY_GRACE) // POLL_BACKOFF_STAGE)
        interval = self.minimum
        while steps and interval < self.maximum:
            interval = min(self.maximum, interval * POLL_BACKOFF_MULTIPLIER)
            steps -= 1
        return self._select("inactive" if interval == self.maximum else "backoff", interval)
