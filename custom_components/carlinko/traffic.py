"""Log of everything exchanged with the car and the cloud, one line per message.

Bluetooth, API and WebSocket messages share one line format::

    #ble3 CONNECT  car=AA:BB:CC:DD:EE:FF name=CHR12345678
    #ble3 HA->CAR  n=7 55aa000177...
    #api8 HA->CLOUD  n=74 POST /user/vehicle/remoteControl {"vehicleId": ...}
    #ws1 CLOUD->HA  n=213 {"action": 6, ...}

The number tells apart connections (BLE, WebSocket) or requests (API). The lines go to this module's
logger at DEBUG. When debug is only inherited from the integration, identifiers are hidden, because
those logs end up in public issues. Setting this logger itself to debug shows the messages complete;
the password and the session token are hidden even then.
"""
from __future__ import annotations

import itertools
import logging
from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

BLE = "ble"
API = "api"
WEBSOCKET = "ws"

_PEER = {BLE: "CAR", API: "CLOUD", WEBSOCKET: "CLOUD"}
_IDS = {channel: itertools.count(1) for channel in _PEER}


def enabled() -> bool:
    return _LOGGER.isEnabledFor(logging.DEBUG)


def complete() -> bool:
    """Whether debug was set on this very logger, not inherited: messages are then shown complete."""
    return logging.NOTSET < _LOGGER.level <= logging.DEBUG


class Traffic:
    """The log lines of one connection or request.

    ``show`` arguments build the text of a message, given whether to show it complete; they only run
    when the line is going to be logged.
    """

    def __init__(self, channel: str) -> None:
        self._channel = channel
        self._name: str | None = None
        self._sent = 0
        self._received = 0

    def _log(self, text: str) -> None:
        if self._name is None:
            self._name = f"#{self._channel}{next(_IDS[self._channel])}"
        _LOGGER.debug("%s %s", self._name, text)

    def event(self, name: str, show: Callable[[bool], str]) -> None:
        if enabled():
            self._log(f"{name}  {show(complete())}")

    def sent(self, size: int, show: Callable[[bool], str]) -> None:
        self._sent += size
        if enabled():
            self._log(f"HA->{_PEER[self._channel]}  n={size} {show(complete())}")

    def received(self, size: int, show: Callable[[bool], str]) -> None:
        self._received += size
        if enabled():
            self._log(f"{_PEER[self._channel]}->HA  n={size} {show(complete())}")

    def closed(self, detail: str = "") -> None:
        self.event("DISCONNECT", lambda _complete: f"{detail}up_bytes={self._sent} down_bytes={self._received}")
