"""BLE transport for the CarLinko T-box.

The pure helpers (:func:`frame`, :func:`parse`, :func:`crc16_arc`, :func:`encrypt_control`) have no
Home Assistant or bleak dependency; the connection helpers import them lazily.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from .const import (
    CONTROL_ACK_TIMEOUT,
    CONTROL_RESULT_NOT_ENROLLED,
    CONTROL_RESULT_OK,
    CONTROL_RESULT_REASONS,
    ENROL_ATTEMPTS,
    ENROL_RETRY_DELAY,
    FW_LOCATION_APP_MODE,
    POST_CONTROL_DELAY,
    REPLY_TIMEOUT,
)
from .redact import REDACTED, redact_body, redact_text, redact_traceback
from .traffic import BLE, Traffic

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# GATT characteristics used to talk to the T-box.
RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

CMD_STATUS = 0x77
CMD_FW_LOCATION = 0x23
CMD_FW_VERSION = 0x24
CMD_CONTROL = 0x74
CMD_ENROL = 0x78

# Returned by the enrol-authorization callback for the owner account (the userId equal to the ownerId).
# The car recognises the owner through the owner push it gets on each connection, not a BLE
# sub-permission, so no 7801 is sent: on a 0x44 the control is simply retried while that push lands.
ENROL_OWNER = object()

AES_KEY = bytes.fromhex("A0F47CB6677BE6A3")

STATUS_START_MARKER = 0x77
STATUS_SECOND_BYTE = 0x00
# A full status blob is at least 72 bytes; longer variants append fields (e.g. the sunshade/rear-defog tail).
STATE_BLOB_MIN_LEN = 72
# Reply lengths (opcode byte included) for the non-status exchanges.
CONTROL_REPLY_LEN = 4  # 74 CMD SS code
ENROL_REPLY_MIN_LEN = 3  # 78 01 code <...>: the code may be followed by more bytes
QUERY_REPLY_MIN_LEN = 2  # 23/24 <...>: opcode plus at least one byte


# ---- response-shape validation (shared by BLE matchers and the cloud path) ----


def is_status_body(body: bytes) -> bool:
    """Structural check for a status blob: starts with ``77 00`` and is at least full length.

    Shared by BLE (:func:`is_status_blob`, which also demands a good CRC) and the cloud path, which
    carries the same body without the 55AA/CRC wrapper. Log frames start with ``77 02``; requiring
    both marker bytes keeps them out of telemetry, and the minimum length rejects short/partial frames.
    """
    return (
        len(body) >= STATE_BLOB_MIN_LEN
        and body[0] == STATUS_START_MARKER
        and body[1] == STATUS_SECOND_BYTE
    )


def is_status_blob(body: bytes, crc_ok: bool) -> bool:
    """A real BLE status frame: good CRC plus a valid status body."""
    return crc_ok and is_status_body(body)


def is_control_ack(body: bytes, crc_ok: bool) -> bool:
    """A control reply: good CRC and ``74 CMD SS code`` (4 bytes)."""
    return crc_ok and len(body) == CONTROL_REPLY_LEN and body[0] == CMD_CONTROL


def control_result_code(reply: bytes) -> int | None:
    """Result byte of a control reply: ``74 CMD SS code``, or ``74 code`` for a plain-text control."""
    if len(reply) == CONTROL_REPLY_LEN and reply[0] == CMD_CONTROL:
        return reply[3]
    if len(reply) == 2 and reply[0] == CMD_CONTROL:
        return reply[1]
    return None


def enrol_accepted(reply: bytes) -> bool:
    """True when the code (third byte) of a ``78 01 code <...>`` user-enroll reply is 0x00."""
    return reply[:3] == bytes((CMD_ENROL, 0x01, 0x00))


def is_enrol_ack(body: bytes, crc_ok: bool) -> bool:
    """A user-enroll reply: good CRC and ``78 01 code``, optionally followed by more bytes."""
    return crc_ok and len(body) >= ENROL_REPLY_MIN_LEN and body[0] == CMD_ENROL


def is_query_reply(opcode: int, body: bytes, crc_ok: bool) -> bool:
    """A firmware query reply (``0x23``/``0x24``): good CRC and opcode plus at least one byte."""
    return crc_ok and len(body) >= QUERY_REPLY_MIN_LEN and body[0] == opcode

_CONNECT_TIMEOUT = 20.0
# Total time for every connect attempt together; the retries otherwise run past a minute.
_CONNECT_BUDGET = 45.0
# Shorter limit for a control the cloud can take over, so a weak signal doesn't hold it up.
FALLBACK_CONNECT_BUDGET = 15.0
# After a control fails to connect, the next ones go straight to the cloud for this long.
CONNECT_FAILURE_PAUSE = 60.0
# Home Assistant keeps a device as connectable for minutes after its last advertisement, so a car
# that drove off is still offered. An advertisement older than this means the car is out of range.
_ADVERTISEMENT_MAX_AGE = 60.0
_ADVERTISEMENT_MAX_AGE_INTERVALS = 3


def advertisement_max_age(learned_interval: float | None) -> float:
    """Oldest last advertisement still taken as in range, given the learned advertising interval."""
    return max(_ADVERTISEMENT_MAX_AGE, _ADVERTISEMENT_MAX_AGE_INTERVALS * (learned_interval or 0))


class CarLinkoBleError(Exception):
    """Base class for BLE transport errors."""


class CarLinkoBleUnavailable(CarLinkoBleError):
    """The car could not be reached over BLE: out of range, no scanner, or busy with another client."""


class CarLinkoBleConnectFailed(CarLinkoBleUnavailable):
    """The car looked in range but the connection could not be opened."""


class CarLinkoControlRejected(Exception):
    """The car received a control but refused it; ``code`` is the result byte, ``reason`` its key."""

    def __init__(self, code: int | None, reason: str | None = None) -> None:
        self.code = code
        self.reason = reason or (None if code is None else CONTROL_RESULT_REASONS.get(code))
        super().__init__(f"car refused control (code={code_hex(code)}): {self.reason or 'unknown reason'}")


class CarLinkoControlNoReply(Exception):
    """A control reached the car but no result came back, so it may or may not have run.

    Never resent over another transport: a retry could run the action twice.
    """


class CarLinkoBleRejected(CarLinkoBleError, CarLinkoControlRejected):
    """A control refused by the car over BLE."""


# ---- pure protocol helpers (no HA / bleak) ----


def code_hex(code: int | None) -> str:
    return "None" if code is None else f"0x{code:02x}"


def crc16_arc(data: bytes) -> int:
    """CRC-16/ARC: reflected polynomial 0xA001, init 0."""
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def frame(body: bytes, header: bytes = b"\x55\xaa") -> bytes:
    """Wrap a body in a frame with its length and CRC."""
    return header + len(body).to_bytes(2, "big") + body + crc16_arc(body).to_bytes(2, "big")


def parse(buf: bytes) -> tuple[list[tuple[bytes, bool]], bytes]:
    """Split a buffer into frames. Returns ``([(body, crc_ok), ...], leftover)``."""
    out: list[tuple[bytes, bool]] = []
    while True:
        hits = [j for j in (buf.find(b"\x55\xaa"), buf.find(b"\xaa\x55")) if j >= 0]
        i = min(hits) if hits else -1
        if i < 0 or len(buf) - i < 6:
            return out, buf[i:] if i >= 0 else b""
        n = int.from_bytes(buf[i + 2 : i + 4], "big")
        if len(buf) - i < 6 + n:
            return out, buf[i:]
        body = bytes(buf[i + 4 : i + 4 + n])
        crc = int.from_bytes(buf[i + 4 + n : i + 6 + n], "big")
        if n:
            out.append((body, crc == crc16_arc(body)))
        buf = buf[i + 6 + n :]


def _aes_ecb(key: bytes, data: bytes, decrypt: bool = False) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    cipher = Cipher(algorithms.AES(key), modes.ECB())
    op = cipher.decryptor() if decrypt else cipher.encryptor()
    return op.update(data) + op.finalize()


def encrypt_control(opcode: str, vin: str, user_id: str | int, rnd: bytes | None = None) -> bytes:
    """Build the encrypted control body (the ``0x66`` envelope), identical over BLE and the cloud."""
    rnd = rnd or os.urandom(8)
    pt = bytes.fromhex(opcode) + vin.encode() + str(user_id).encode()
    pt += b"\x00" * (-len(pt) % 16)
    return b"\x66" + rnd + _aes_ecb(AES_KEY + rnd, pt)


def encrypt_activate_key(
    vin: str, owner_id: str | int, user_id: str | int, remaining: int, rnd: bytes | None = None
) -> bytes:
    """Build the user-enroll command (enrolment persists).

    Layout: ``78 01 | VIN | 00 | ownerId | 00 | userId | 00 00 | remaining:u32``, where ``owner_id`` is
    the vehicle's owner account and ``remaining`` the authorization seconds left.
    """
    rnd = rnd or os.urandom(8)
    pt = (
        bytes.fromhex("7801")
        + vin.encode()
        + b"\x00"
        + str(owner_id).encode()
        + b"\x00"
        + str(user_id).encode()
        + b"\x00\x00"
        + int(remaining).to_bytes(4, "big")
    )
    pt += b"\x00" * (-len(pt) % 16)
    return b"\x66" + rnd + _aes_ecb(AES_KEY + rnd, pt)


def decrypt_control(body: bytes) -> bytes:
    """Inverse of :func:`encrypt_control`."""
    if len(body) < 25 or body[0] != 0x66 or (len(body) - 9) % 16:
        raise ValueError("not a control body")
    return _aes_ecb(AES_KEY + body[1:9], body[9:], decrypt=True)


def device_name_from_sn(device_sn: str) -> str:
    """The car advertises as ``CHR`` + the last 8 characters of its deviceSn."""
    return "CHR" + device_sn[-8:]


_DEVICE_NAME_RE = re.compile(r"^CHR([0-9A-Za-z]{8})$")
_DEVICE_NAME_INPUT_RE = re.compile(r"^(?:CHR)?([0-9A-Za-z]{8})$", re.IGNORECASE)


def is_device_name(name: str | None) -> bool:
    """Whether an advertised local name is a T-box's (``CHR`` + 8 characters)."""
    return bool(name and _DEVICE_NAME_RE.match(name))


def normalize_device_name(text: str) -> str | None:
    """``CHR`` + the 8 serial characters from either the full name or just those 8; None if neither."""
    m = _DEVICE_NAME_INPUT_RE.match(text.strip())
    return "CHR" + m.group(1) if m else None


# ---- connection layer (HA bluetooth stack + bleak) ----


def _redacted_frames(frames: list[tuple[bytes, bool]]) -> str:
    """Frame bodies for the log without identifiers; ``(partial)`` while a frame is still arriving."""
    shown = [redact_body(body.hex()) + ("" if crc_ok else " (bad CRC)") for body, crc_ok in frames]
    return " ".join(shown) or "(partial)"


class _Session:
    """One open BLE connection: feeds notifications through :func:`parse` into a queue."""

    def __init__(self, client, traffic: Traffic | None = None) -> None:
        self._client = client
        self._traffic = traffic or Traffic(BLE)
        self._buf = bytearray()
        self._queue: asyncio.Queue[tuple[bytes, bool]] = asyncio.Queue()

    def _on_notify(self, _char, data: bytearray) -> None:
        self._buf += bytes(data)
        frames, leftover = parse(bytes(self._buf))
        self._buf = bytearray(leftover)
        self._traffic.received(len(data), lambda complete: data.hex() if complete else _redacted_frames(frames))
        for body, ok in frames:
            self._queue.put_nowait((body, ok))

    async def start(self) -> None:
        await self._client.start_notify(TX, self._on_notify)

    def _drain(self) -> None:
        """Drop frames queued by a previous request, so this one can't match a stale reply."""
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover
                break

    async def _write(self, *bodies: bytes) -> None:
        """Write each body in its own frame, all of them in one GATT write."""
        payload = b"".join(frame(body) for body in bodies)
        self._traffic.sent(
            len(payload),
            lambda complete: payload.hex() if complete else _redacted_frames([(body, True) for body in bodies if body]),
        )
        await self._client.write_gatt_char(RX, payload, response=False)

    async def _wait_for(
        self,
        prefix: int,
        timeout: float,
        validate: Callable[[bytes, bool], bool] | None = None,
    ) -> tuple[bytes, bool]:
        """Return the first frame starting with `prefix` that passes `validate`; others are skipped."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise CarLinkoBleUnavailable(f"no valid 0x{prefix:02x} reply within {timeout:.0f}s")
            try:
                body, ok = await asyncio.wait_for(self._queue.get(), remaining)
            except TimeoutError as err:
                raise CarLinkoBleUnavailable(f"no valid 0x{prefix:02x} reply within {timeout:.0f}s") from err
            if body and body[0] == prefix and (validate is None or validate(body, ok)):
                return body, ok

    async def query(self, opcode: int, timeout: float = REPLY_TIMEOUT) -> tuple[bytes, bool]:
        self._drain()
        await self._write(bytes([opcode]))
        return await self._wait_for(
            opcode, timeout, validate=lambda body, ok: is_query_reply(opcode, body, ok)
        )

    async def read_status(self, timeout: float = REPLY_TIMEOUT) -> bytes:
        self._drain()
        await self._write(bytes([CMD_STATUS]))
        body, _ok = await self._wait_for(CMD_STATUS, timeout, validate=is_status_blob)
        return body

    async def send_control(self, control_body: bytes, timeout: float = CONTROL_ACK_TIMEOUT) -> tuple[int | None, bytes | None]:
        """Write a control; return (result code, status blob the car pushed with the ack or None).

        The car usually pushes a fresh 0x77 status in the same burst as the 0x74 ack; capturing it
        here lets the caller skip the follow-up read and the settle delay.
        """
        self._drain()
        await self._write(b"", control_body)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        status: bytes | None = None
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise CarLinkoBleUnavailable(f"no 0x74 control ack within {timeout:.0f}s")
            try:
                body, ok = await asyncio.wait_for(self._queue.get(), remaining)
            except TimeoutError as err:
                raise CarLinkoBleUnavailable(f"no 0x74 control ack within {timeout:.0f}s") from err
            if body and body[0] == CMD_STATUS and is_status_blob(body, ok):
                status = body  # fresh state the car volunteered alongside the ack
            elif body and body[0] == CMD_CONTROL and is_control_ack(body, ok):
                # is_control_ack guarantees a good-CRC, 4-byte `74 CMD SS code`, so body[3] is the result.
                return body[3], status

    async def activate_key(self, activate_body: bytes, timeout: float = REPLY_TIMEOUT) -> bool:
        self._drain()
        await self._write(b"", activate_body)
        # is_enrol_ack guarantees a good-CRC `78 01 code <...>`; code 0x00 means enrolled, 0x01 refused.
        body, _ok = await self._wait_for(CMD_ENROL, timeout, validate=is_enrol_ack)
        return enrol_accepted(body)


def _last_advertisement(hass: HomeAssistant, address: str):
    """The last connectable advertisement from ``address`` and its age in seconds, or (None, None)."""
    from homeassistant.components import bluetooth

    info = bluetooth.async_last_service_info(hass, address, connectable=True)
    if info is None:
        return None, None
    return info, bluetooth.MONOTONIC_TIME() - info.time


def _in_range(hass: HomeAssistant, address: str, age: float) -> bool:
    from homeassistant.components import bluetooth

    return age <= advertisement_max_age(bluetooth.async_get_learned_advertising_interval(hass, address))


@asynccontextmanager
async def _connect(
    hass: HomeAssistant, address: str, device_sn: str, connect_budget: float = _CONNECT_BUDGET
) -> AsyncIterator[_Session]:
    """Open a short-lived connection, yield a ready session, and always disconnect afterwards.

    The car accepts only one BLE client, so we connect, work and disconnect quickly, leaving it
    free for other clients between polls.
    """
    info, age = _last_advertisement(hass, address)
    if info is None:
        raise CarLinkoBleUnavailable("car not in BLE range")
    if not _in_range(hass, address, age):
        raise CarLinkoBleUnavailable(f"car not in BLE range (last advertisement {age:.0f}s ago)")

    from bleak_retry_connector import (
        BleakClientWithServiceCache,
        establish_connection,
    )

    traffic = Traffic(BLE)

    def car(complete: bool) -> str:
        return f"car={address} name={device_name_from_sn(device_sn)}" if complete else f"car={REDACTED}"

    def failed(err: Exception) -> None:
        traffic.event(
            "CONNECT-FAIL",
            lambda complete: f"{car(complete)} err={type(err).__name__}: {err if complete else redact_text(err, address)}",
        )

    try:
        async with asyncio.timeout(connect_budget):
            client = await establish_connection(
                BleakClientWithServiceCache,
                info.device,
                device_name_from_sn(device_sn),
                timeout=_CONNECT_TIMEOUT,
            )
    except TimeoutError as err:
        failed(err)
        raise CarLinkoBleConnectFailed(f"connection timed out after {connect_budget:.0f}s") from err
    except Exception as err:
        failed(err)
        raise CarLinkoBleConnectFailed(f"connection failed: {redact_text(err, address)}") from err

    traffic.event("CONNECT", car)
    session = _Session(client, traffic)
    try:
        await session.start()
        yield session
    finally:
        try:
            await client.disconnect()
        except Exception as err:
            _LOGGER.debug("BLE disconnect failed\n%s", redact_traceback(err))
        traffic.closed()


async def async_read_telemetry(
    hass: HomeAssistant, address: str, device_sn: str,
    on_connected: Callable[[], None] | None = None,
) -> tuple[str, str | None, str | None] | None:
    """One telemetry read: connect, run ``0x23`` -> ``0x24`` -> ``0x77``, disconnect.

    Returns the three replies as hex ``(fw_location, fw_version, status)`` — the same sequence the
    cloud runs over ``/remoteControl``. Outside app mode the read stops after ``0x23`` and the other
    two are None. Raises :class:`CarLinkoBleUnavailable` if unreachable.
    """
    from bleak.exc import BleakError

    try:
        async with _connect(hass, address, device_sn) as session:
            if on_connected:
                on_connected()
            r23, _ = await session.query(CMD_FW_LOCATION)
            if r23.hex() != FW_LOCATION_APP_MODE:
                return r23.hex(), None, None
            r24, _ = await session.query(CMD_FW_VERSION)
            blob = await session.read_status()
            return r23.hex(), r24.hex(), blob.hex()
    except BleakError as err:
        raise CarLinkoBleUnavailable(f"BLE read failed: {redact_text(err, address)}") from err


async def async_send_control(
    hass: HomeAssistant,
    address: str,
    device_sn: str,
    vin: str,
    user_id: str | int,
    opcode: str,
    get_authorization: Callable[[], Awaitable[tuple[str, int] | object | None]] | None = None,
    connect_budget: float = _CONNECT_BUDGET,
    on_connected: Callable[[], None] | None = None,
    settle: Callable[[], Awaitable[bool]] | None = None,
) -> str | None:
    """One sporadic control: connect, send, enrol if needed, read result, close.

    On a not-enrolled reply the userId is enrolled (ownerId and seconds from ``get_authorization``) and
    the control retried, up to ``ENROL_ATTEMPTS`` times; for the owner (``ENROL_OWNER``) the control is
    retried without enrolling, and a still-refused owner raises with the ``owner_not_ready`` reason.
    Returns the follow-up status hex (or None if it didn't arrive — the control still
    succeeded). A failure before the control is written raises :class:`CarLinkoBleUnavailable` (safe
    to send over the cloud); after it, :class:`CarLinkoControlNoReply`. A refusal raises
    :class:`CarLinkoBleRejected`.
    """
    from bleak.exc import BleakError

    sent = False
    try:
        async with _connect(hass, address, device_sn, connect_budget) as session:
            if on_connected:
                on_connected()
            control = encrypt_control(opcode, vin, user_id)
            sent = True
            code, status = await session.send_control(control)
            _LOGGER.debug("BLE control %s: car ack code=%s", opcode, code_hex(code))

            owner_path = False
            for attempt in range(1, ENROL_ATTEMPTS + 1):
                if code != CONTROL_RESULT_NOT_ENROLLED or get_authorization is None:
                    break
                authorization = await get_authorization()
                if authorization is None:
                    _LOGGER.debug("BLE control %s: not enrolled and no authorization available", opcode)
                    break
                if authorization is ENROL_OWNER:
                    owner_path = True
                    _LOGGER.debug("BLE control %s: owner not recognised yet (attempt %d); retrying", opcode, attempt)
                    if attempt == ENROL_ATTEMPTS:
                        break
                    await asyncio.sleep(ENROL_RETRY_DELAY)
                    code, status = await session.send_control(control)
                    continue
                owner_id, remaining = authorization
                _LOGGER.debug(
                    "BLE control %s: not enrolled, enrolling (attempt %d, remaining=%s)", opcode, attempt, remaining
                )
                if not await session.activate_key(encrypt_activate_key(vin, owner_id, user_id, remaining)):
                    _LOGGER.debug("BLE control %s: enrol refused", opcode)
                    if attempt == ENROL_ATTEMPTS:
                        break
                    await asyncio.sleep(ENROL_RETRY_DELAY)
                code, status = await session.send_control(control)
                _LOGGER.debug("BLE control %s: car ack after enrol code=%s", opcode, code_hex(code))

            if code != CONTROL_RESULT_OK:
                if owner_path and code == CONTROL_RESULT_NOT_ENROLLED:
                    raise CarLinkoBleRejected(code, "owner_not_ready")
                raise CarLinkoBleRejected(code)

            if status is not None:
                # The car volunteered the new state with the ack: use it, no delay, no extra read.
                _LOGGER.debug("BLE control %s: status arrived with the ack (%d bytes)", opcode, len(status))
                return status.hex()

            _LOGGER.debug("BLE control %s: executed; waiting for follow-up status", opcode)
            if settle is not None:
                if await settle():  # a WebSocket push delivered the new state during the wait
                    _LOGGER.debug("BLE control %s: fresh status arrived on the WebSocket", opcode)
                    return None
            else:
                await asyncio.sleep(POST_CONTROL_DELAY)
            try:
                blob = await session.read_status()
                _LOGGER.debug("BLE control %s: follow-up status read (%d bytes)", opcode, len(blob))
                return blob.hex()
            except (CarLinkoBleUnavailable, BleakError):
                _LOGGER.debug("BLE control %s: follow-up status not captured; next poll will refresh", opcode)
                return None
    except (CarLinkoBleUnavailable, BleakError) as err:
        if sent:
            raise CarLinkoControlNoReply(f"BLE control {opcode} sent but not confirmed: {redact_text(err, address)}") from err
        if isinstance(err, CarLinkoBleUnavailable):
            raise
        raise CarLinkoBleUnavailable(f"BLE control failed: {redact_text(err, address)}") from err
