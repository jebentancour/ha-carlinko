"""Which covers are opening or closing after a command sent from Home Assistant.

The car reports only where a cover is, never that it is moving, so the movement is inferred: it
starts with the command and ends when an accepted reading shows the position the command asked for.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from homeassistant.core import HomeAssistant, callback

from .const import COVER_TRANSITION_TIMEOUT

CLOSED_POSITION = 0
# Vent / tilt has no graduated position: it reads as this much open.
VENT_POSITION = 10
OPEN_POSITION = 100


def cover_position(state: bool | str | None) -> int | None:
    """Position of a cover from its telemetry value: an open flag or a state name."""
    if state is None:
        return None
    if state in (False, "closed"):
        return CLOSED_POSITION
    if state in ("vent", "tilted"):
        return VENT_POSITION
    return OPEN_POSITION


class CoverCommand:
    """A command sent to the car and the covers it is still moving."""

    def __init__(self, target: int) -> None:
        self.target = target
        # Telemetry key -> True while opening, False while closing.
        self.opening: dict[str, bool] = {}
        self.timer: asyncio.TimerHandle | None = None


class CoverTransitions:
    """The moving covers of one car, by telemetry key. Each belongs to the last command that moved it."""

    def __init__(
        self, hass: HomeAssistant, on_change: Callable[[], None], on_timeout: Callable[[], None]
    ) -> None:
        self._hass = hass
        self._on_change = on_change
        self._on_timeout = on_timeout
        self._active: dict[str, CoverCommand] = {}

    def is_opening(self, key: str) -> bool:
        command = self._active.get(key)
        return command is not None and command.opening[key]

    def is_closing(self, key: str) -> bool:
        command = self._active.get(key)
        return command is not None and not command.opening[key]

    @callback
    def async_start(self, states: Mapping[str, bool | str | None], target: int) -> CoverCommand:
        """Mark the covers a command is about to move, replacing whatever was moving them."""
        command = CoverCommand(target)
        for key, state in states.items():
            opening = self._direction(key, cover_position(state), target)
            self._remove(key)
            if opening is not None:
                command.opening[key] = opening
                self._active[key] = command
        if command.opening:
            command.timer = self._hass.loop.call_later(COVER_TRANSITION_TIMEOUT, self._async_expire, command)
        self._on_change()
        return command

    def _direction(self, key: str, position: int | None, target: int) -> bool | None:
        """True to open, False to close, None if the cover is already there or its position is unknown."""
        if position is None:
            return None
        if position != target:
            return target > position
        # The last reading matches the target, but a cover still moving has already left that position.
        active = self._active.get(key)
        if active is None:
            return None
        return active.opening[key] if active.target == target else target > active.target

    @callback
    def async_confirm(self, data: Mapping[str, Any]) -> None:
        """End the transitions whose target an accepted reading shows. The caller updates the entities."""
        for key, command in list(self._active.items()):
            if cover_position(data.get(key)) == command.target:
                self._remove(key)

    @callback
    def async_discard(self, command: CoverCommand) -> None:
        """Forget a command that failed, leaving alone the covers a newer one took over."""
        if self._remove_command(command):
            self._on_change()

    @callback
    def async_cancel(self) -> None:
        """Forget every transition and its timer."""
        for key in list(self._active):
            self._remove(key)

    @callback
    def _async_expire(self, command: CoverCommand) -> None:
        if self._remove_command(command):
            self._on_change()
            self._on_timeout()

    def _remove_command(self, command: CoverCommand) -> bool:
        keys = list(command.opening)
        for key in keys:
            self._remove(key)
        return bool(keys)

    def _remove(self, key: str) -> None:
        command = self._active.pop(key, None)
        if command is None:
            return
        del command.opening[key]
        if not command.opening and command.timer is not None:
            command.timer.cancel()
