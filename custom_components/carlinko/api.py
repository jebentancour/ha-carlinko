"""CarLinko client facade: orchestrates the cloud and BLE transports for one account/vehicle.

The heavy lifting lives in the layers this ties together:

- :mod:`.cloud` — request signing, login and signed GET/POST (the cloud pipe).
- :mod:`.ble` — the BLE pipe (55AA framing, CRC, control/enrol/status exchanges).
- :mod:`.blob` — decoding the status blob (identical from either pipe).
- :mod:`.capabilities` — per-model metadata and capability flags from `/user/vehicle`.

This module only decides *which pipe* carries a command or telemetry read: BLE first when both are
enabled, the cloud only when BLE can't serve it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import Enum
from typing import Any

import aiohttp
from homeassistant.exceptions import HomeAssistantError

from .ble import (
    ENROL_OWNER,
    CarLinkoBleError,
    CarLinkoBleUnavailable,
    CarLinkoControlNoReply,
    CarLinkoControlRejected,
    code_hex,
    control_result_code,
    encrypt_activate_key,
    encrypt_control,
    enrol_accepted,
    is_status_body,
)
from .blob import decode_blob, decode_control_config, is_plausible, parse_fw_version
from .capabilities import (
    VehicleControlConfig,
    VehicleInfo,
    parse_vehicle_control_config,
)
from .cloud import (
    AccountSession,
    CarLinkoAuthError,
    CarLinkoConnectionError,
    CarLinkoDeviceOfflineError,
    CarLinkoNoReplyError,
    CarLinkoTimeoutError,
    CloudTransport,
)
from .const import (
    CMD_AC_SET_TEMPERATURE_PREFIX,
    CONTROL_ACK_TIMEOUT,
    CONTROL_RESULT_NOT_ENROLLED,
    CONTROL_RESULT_OK,
    DEFAULT_TRANSPORT_MODE,
    DOMAIN,
    ENROL_ATTEMPTS,
    ENROL_RETRY_DELAY,
    FW_LOCATION_APP_MODE,
    POST_CONTROL_DELAY,
    TRANSPORT_BLE,
    TRANSPORT_BLE_CLOUD,
    TRANSPORT_CLOUD,
)
from .redact import describe_response, redact_traceback

_LOGGER = logging.getLogger(__name__)

# Source tag -> name used in log messages.
_LABEL = {"ble": "BLE", "cloud": "Cloud", "websocket": "WebSocket"}

# How long a status blob read back right after a control stays usable for the follow-up poll.
_FRESH_BLOB_TTL = 20.0


class PollResult(Enum):
    """A response was received but did not contain usable telemetry."""

    REJECTED = "rejected"


def _control_error(err: Exception) -> HomeAssistantError:
    """Map a transport failure on a control to a translated error shown to the user."""
    if isinstance(err, CarLinkoControlRejected):
        if err.reason:
            return HomeAssistantError(translation_domain=DOMAIN, translation_key=f"refused_{err.reason}")
        code = "None" if err.code is None else f"0x{err.code:02X}"
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key="refused_unknown", translation_placeholders={"code": code}
        )
    if isinstance(err, CarLinkoControlNoReply):
        return HomeAssistantError(translation_domain=DOMAIN, translation_key="no_reply")
    if isinstance(err, CarLinkoDeviceOfflineError):
        return HomeAssistantError(translation_domain=DOMAIN, translation_key="device_offline")
    key = "ble_unavailable" if isinstance(err, CarLinkoBleUnavailable) else "command_failed"
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders={"error": str(err)}
    )


class CarLinkoClient:
    """Talks to a single CarLinko account over the cloud and (optionally) BLE transports."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        region: str,
        time_zone: str,
        transport_mode: str = DEFAULT_TRANSPORT_MODE,
        device_sn: str | None = None,
        telemetry_only: bool = False,
        ble_send: Callable[[str], Awaitable[str | None]] | None = None,
        ble_read: Callable[[], Awaitable[tuple[str, str | None, str | None] | None]] | None = None,
        account: AccountSession | None = None,
    ) -> None:
        self._cloud = CloudTransport(session, email, password, region, time_zone, account)
        self._transport_mode = transport_mode
        self.live_ble_read = False
        self._departure_read: float | None = None
        self.fallback_started_at: float | None = None
        self._device_sn = device_sn
        self._telemetry_only = telemetry_only
        # BLE transport callables, injected by __init__.py (keep this client HA/bleak-free).
        self._ble_send = ble_send
        self._ble_read = ble_read
        # Status blob a control read back right after acting (with its source + monotonic timestamp):
        # the next telemetry poll uses it instead of opening a fresh read.
        self._fresh_blob: tuple[float, str, str] | None = None
        # A control's follow-up wait ends early when a fresh status arrives on the WebSocket.
        self._fresh_event = asyncio.Event()
        self._command_active = False
        # Last decoded firmware version, reused when a poll can't re-read it (e.g. the post-control blob).
        self._last_fw: str | None = None
        self._control_config: VehicleControlConfig | None = None
        self._control_config_raw: Any = None
        # Last vehicleControlConfig saved in the config entry, used when the cloud can't be reached.
        self._control_config_fallback: Any = None
        # VIN + userId sealed into every control (the 0x66 envelope), set by __init__.py.
        self._vin: str | None = None
        self._user_id: str | None = None

    def set_ble_transport(
        self,
        ble_send: Callable[[str], Awaitable[str | None]] | None,
        ble_read: Callable[[], Awaitable[tuple[str, str | None, str | None] | None]] | None,
    ) -> None:
        """Wire the BLE transport callables (built in __init__.py, which has the hass/bleak context)."""
        self._ble_send = ble_send
        self._ble_read = ble_read

    def set_control_identity(self, vin: str | None, user_id: str | None) -> None:
        """Set the VIN and userId the car checks inside each encrypted control."""
        self._vin = vin or None
        self._user_id = user_id or None

    async def login(self) -> str:
        """Log in with the stored account, return + cache the new session token."""
        return await self._cloud.login()

    async def get_user_id(self) -> str:
        """Fetch the account's userId (`/user/info` -> data.id), needed for BLE control."""
        data = await self._cloud.signed_get("/user/info")
        info = data.get("data") or {}
        user_id = info.get("id") if isinstance(info, dict) else None
        if user_id is None:
            raise CarLinkoConnectionError(f"/user/info has no id: {describe_response(data)}")
        return str(user_id)

    # ---- /user/vehicle/remoteControl — actuation commands ----

    def notify_external_status(self, blob: str, source: str) -> None:
        """A status arrived out of band (a WebSocket push). During a control it ends the follow-up
        wait and feeds the next poll so no extra read is made; outside one it is ignored here."""
        if self._command_active:
            self._stash_fresh_blob(blob, source)
            self._fresh_event.set()

    async def _settle(self) -> bool:
        """Wait up to POST_CONTROL_DELAY for a WebSocket push to deliver the new state; True if one did."""
        try:
            await asyncio.wait_for(self._fresh_event.wait(), POST_CONTROL_DELAY)
            return True
        except TimeoutError:
            return False

    def _stash_fresh_blob(self, blob: str | None, source: str) -> None:
        """Remember the status a control read back, so the next poll reflects it without re-reading."""
        if blob:
            self._fresh_blob = (time.monotonic(), blob, source)

    def _take_fresh_blob(self) -> tuple[str, str] | None:
        """Pop the post-control (blob, source) if it is still recent; it is consumed either way."""
        if self._fresh_blob is None:
            return None
        timestamp, blob, source = self._fresh_blob
        self._fresh_blob = None
        if time.monotonic() - timestamp <= _FRESH_BLOB_TTL:
            return blob, source
        return None

    async def _cloud_post(self, vehicle_id: str, device_sn: str, body: bytes, timeout: int) -> bytes:
        """Post an encrypted body over ``/remoteControl`` and return the car's reply (empty if none)."""
        reply = await self._cloud.post_remote_control(vehicle_id, device_sn, body.hex(), timeout)
        try:
            return bytes.fromhex(reply) if reply else b""
        except ValueError:
            return b""

    async def _cloud_post_control(self, vehicle_id: str, device_sn: str, control: bytes, timeout: int) -> int | None:
        """Post an encrypted control and return the car's result code; a timeout means it went unconfirmed."""
        try:
            return control_result_code(await self._cloud_post(vehicle_id, device_sn, control, timeout))
        except CarLinkoTimeoutError as err:
            raise CarLinkoControlNoReply(f"cloud control sent but not confirmed: {err}") from err

    async def _cloud_control(self, vehicle_id: str, device_sn: str, opcode: str, timeout: int) -> None:
        """Post a control over the cloud, then read state back so the next poll reflects the action.

        The HTTP code only confirms delivery; the car's own result comes back in the reply, like the
        BLE ACK. On a not-enrolled reply the userId is enrolled and the control retried, up to
        ``ENROL_ATTEMPTS`` times. Unlike BLE (where the car pushes a status update on its own), the
        cloud sends nothing further, so we wait for the car to actuate and read the status explicitly.
        """
        if not (self._vin and self._user_id):
            raise CarLinkoConnectionError("cloud control unavailable: missing VIN/userId")
        control = encrypt_control(opcode, self._vin, self._user_id)
        code = await self._cloud_post_control(vehicle_id, device_sn, control, timeout)
        _LOGGER.debug("Cloud control %s: car ack code=%s", opcode, code_hex(code))

        owner_path = False
        for attempt in range(1, ENROL_ATTEMPTS + 1):
            if code != CONTROL_RESULT_NOT_ENROLLED:
                break
            authorization = await self.enrol_authorization(vehicle_id)
            if authorization is None:
                _LOGGER.debug("Cloud control %s: not enrolled and no authorization available", opcode)
                break
            if authorization is ENROL_OWNER:
                owner_path = True
                _LOGGER.debug("Cloud control %s: owner not recognised yet (attempt %d); retrying", opcode, attempt)
                if attempt == ENROL_ATTEMPTS:
                    break
                await asyncio.sleep(ENROL_RETRY_DELAY)
                code = await self._cloud_post_control(vehicle_id, device_sn, control, timeout)
                continue
            owner_id, remaining = authorization
            _LOGGER.debug(
                "Cloud control %s: not enrolled, enrolling (attempt %d, remaining=%s)", opcode, attempt, remaining
            )
            enrol = encrypt_activate_key(self._vin, owner_id, self._user_id, remaining)
            if not enrol_accepted(await self._cloud_post(vehicle_id, device_sn, enrol, timeout)):
                _LOGGER.debug("Cloud control %s: enrol refused", opcode)
                if attempt == ENROL_ATTEMPTS:
                    break
                await asyncio.sleep(ENROL_RETRY_DELAY)
            code = await self._cloud_post_control(vehicle_id, device_sn, control, timeout)
            _LOGGER.debug("Cloud control %s: car ack after enrol code=%s", opcode, code_hex(code))

        if code is None:
            raise CarLinkoControlNoReply(f"cloud control {opcode} delivered but not confirmed by the car")
        if code != CONTROL_RESULT_OK:
            if owner_path and code == CONTROL_RESULT_NOT_ENROLLED:
                raise CarLinkoControlRejected(code, "owner_not_ready")
            raise CarLinkoControlRejected(code)
        _LOGGER.debug("Cloud control %s: executed; waiting for follow-up status", opcode)
        if await self._settle():  # a WebSocket push delivered the new state during the wait
            _LOGGER.debug("Cloud control %s: fresh status arrived on the WebSocket", opcode)
            return
        try:
            blob = await self._cloud.query(vehicle_id, device_sn, "77")
        except CarLinkoConnectionError:
            blob = None
        if blob:
            _LOGGER.debug("Cloud control %s: follow-up status read (%d bytes)", opcode, len(blob) // 2)
            self._stash_fresh_blob(blob, "cloud")
        else:
            _LOGGER.debug("Cloud control %s: follow-up status not captured; next poll will refresh", opcode)

    async def _send_remote_command(
        self, vehicle_id: str, device_sn: str, opcode: str, timeout: int = CONTROL_ACK_TIMEOUT
    ) -> None:
        """Send a remote-control opcode over the configured transport.

        - ``cloud``: cloud only.
        - ``ble_cloud``: BLE when the car is in range, cloud when it is out of range.
        - ``ble``: BLE only (no cloud fallback — for when the cloud account is not enabled).
        """
        mode = self._transport_mode
        _LOGGER.debug("Control %s: transport mode %s", opcode, mode)
        self._fresh_event.clear()
        self._command_active = True
        try:
            await self._dispatch_command(vehicle_id, device_sn, opcode, timeout)
        finally:
            self._command_active = False

    async def _dispatch_command(
        self, vehicle_id: str, device_sn: str, opcode: str, timeout: int = CONTROL_ACK_TIMEOUT
    ) -> None:
        """Route a control to the configured transport (wrapped by _send_remote_command)."""
        mode = self._transport_mode

        if mode in (TRANSPORT_BLE, TRANSPORT_BLE_CLOUD) and self._ble_send is not None:
            try:
                self._stash_fresh_blob(await self._ble_send(opcode), "ble")
                return
            except CarLinkoBleUnavailable as err:
                if mode == TRANSPORT_BLE:
                    _LOGGER.debug("BLE control %s: unavailable (%s); BLE-only mode, no fallback", opcode, err)
                    raise
                _LOGGER.debug("BLE control %s: unavailable (%s); falling back to cloud", opcode, err)
                await self._cloud_control(vehicle_id, device_sn, opcode, timeout)
                return

        if mode == TRANSPORT_BLE:
            raise CarLinkoBleUnavailable("BLE-only mode but the BLE transport is not configured")

        # Cloud only.
        await self._cloud_control(vehicle_id, device_sn, opcode, timeout)

    async def _actuate(self, vehicle_id: str, device_sn: str, opcode: str) -> None:
        """Send a control, turning transport failures and car refusals into user-facing errors."""
        if self._telemetry_only:
            _LOGGER.debug("Control %s refused: telemetry-only mode", opcode)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="telemetry_only")
        try:
            await self._send_remote_command(vehicle_id, device_sn, opcode)
        except (
            CarLinkoAuthError,
            CarLinkoBleError,
            CarLinkoConnectionError,
            CarLinkoControlNoReply,
            CarLinkoControlRejected,
        ) as err:
            _LOGGER.debug("Control %s failed: %s", opcode, err)
            raise _control_error(err) from err

    async def send_control(self, vehicle_id: str, device_sn: str, opcode: str) -> None:
        """Send a remote-control opcode (the actuation entry point for every platform entity)."""
        await self._actuate(vehicle_id, device_sn, opcode)

    async def set_ac_temperature(self, vehicle_id: str, device_sn: str, target_temp_c: float) -> None:
        """Send an A/C target temperature: raw °C, or (°C × 2) | 0x80 on half-degree-step cars."""
        step = self._control_config.ac_temp_step if self._control_config else None
        raw = int(round(target_temp_c * 2)) | 0x80 if step == 0.5 else int(round(target_temp_c))
        opcode = f"{CMD_AC_SET_TEMPERATURE_PREFIX}{raw & 0xFF:02x}"
        await self._actuate(vehicle_id, device_sn, opcode)

    # ---- /user/vehicle — vehicle list + per-model vehicleControlConfig ----

    async def get_vehicles(self) -> list[VehicleInfo]:
        """List vehicles on this account."""
        data = await self._cloud.signed_get("/user/vehicle")
        raw = data.get("data")
        items = raw if isinstance(raw, list) else ([raw] if raw else [])
        vehicles = []
        for v in items:
            if not v.get("vehicleId"):
                continue
            img_cfg = json.loads(v["vehicleImgConfig"])
            vehicles.append(
                VehicleInfo(
                    vehicle_id=str(v.get("vehicleId")),
                    device_sn=v.get("deviceId"),
                    model=v.get("model"),
                    brand=v.get("brand"),
                    plate=v.get("licenseNumber"),
                    img_front=img_cfg["Front"],
                    img_side=img_cfg["Side"],
                    img_top=img_cfg["Top"],
                    vin=v.get("vin") or "",
                )
            )
        return vehicles

    @property
    def control_config_raw(self) -> Any:
        """The vehicleControlConfig as the cloud sent it, or None if not fetched."""
        return self._control_config_raw

    def set_fixed_control_config(self, raw: Any) -> None:
        """Use this vehicleControlConfig and never ask the cloud for one (setups without an account)."""
        self._control_config = parse_vehicle_control_config(raw)

    def set_control_config_fallback(self, raw: Any) -> None:
        """A saved vehicleControlConfig to use if the cloud can't be reached."""
        self._control_config_fallback = raw

    async def get_vehicle_control_config(self, vehicle_id: str) -> VehicleControlConfig:
        """Fetch vehicleControlConfig once per start, falling back to the saved copy."""
        if self._control_config is not None:
            return self._control_config
        try:
            data = await self._cloud.signed_get("/user/vehicle")
        except (CarLinkoAuthError, CarLinkoConnectionError) as err:
            if self._control_config_fallback is None:
                raise
            _LOGGER.debug("Vehicle config: cloud unavailable (%s); using the saved copy", err)
            self._control_config = parse_vehicle_control_config(self._control_config_fallback)
            return self._control_config
        raw = data.get("data")
        items = raw if isinstance(raw, list) else ([raw] if raw else [])
        vehicle = next((v for v in items if str(v.get("vehicleId")) == str(vehicle_id)), None)
        self._control_config_raw = (vehicle or {}).get("vehicleControlConfig")
        self._control_config = parse_vehicle_control_config(
            self._control_config_raw if self._control_config_raw is not None else self._control_config_fallback
        )
        return self._control_config

    async def enrol_authorization(self, vehicle_id: str) -> tuple[str, int] | object | None:
        """The vehicle's ownerId and the authorization seconds for the user-enroll command.

        Both come from ``/user/vehicle``. The user-enroll (``7801``) command is the shared-account path
        only: the car recognises the owner (the userId equal to the ownerId) through the owner push it
        receives on each connection, not through a BLE sub-permission, so the owner is never enrolled.
        Returns :data:`~.ble.ENROL_OWNER` for the owner, None when the authorization can't be fetched or
        parsed, and ``(ownerId, seconds)`` for a shared account (the seconds its master granted,
        ``endTime - now``, UTC). An already-enrolled userId still controls fine, since enrolment
        persists in the car.
        """
        try:
            data = await self._cloud.signed_get("/user/vehicle")
        except CarLinkoConnectionError:
            return None
        raw = data.get("data")
        items = raw if isinstance(raw, list) else ([raw] if raw else [])
        vehicle = next((v for v in items if str(v.get("vehicleId")) == str(vehicle_id)), None)
        if vehicle is None:
            return None
        owner_id = str(vehicle.get("ownerId") or "")
        if vehicle.get("owner") or (owner_id and owner_id == str(self._user_id)):
            return ENROL_OWNER
        end_time = vehicle.get("endTime")
        if not end_time:
            return None
        try:
            end = datetime.strptime(end_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        except (ValueError, TypeError):
            return None
        seconds = int((end - datetime.now(UTC)).total_seconds())
        return owner_id, max(0, seconds)

    # ---- telemetry read: 23 (fw location / app mode) -> 24 (fw version) -> 77 (status) ----

    def _decode_candidate(
        self, r23: str | None, r24: str | None, r77: str | None, source: str
    ) -> dict[str, Any] | PollResult | None:
        """Decode a unified read, distinguishing rejected replies from missing ones.

        The ``0x23`` reply gates on app mode (``230002``); any other value means the car isn't
        serving normal telemetry, so the read is dropped. ``0x24`` carries the firmware version
        (cached), and ``0x77`` is the status blob, validated before decoding (same body as the BLE
        path, no 55AA/CRC wrapper on the cloud side).
        """
        if r23 is None:
            return None
        if r23 != FW_LOCATION_APP_MODE:
            _LOGGER.debug("%s telemetry: not in app mode (23=%s); read stopped", _LABEL[source], r23)
            return PollResult.REJECTED
        _LOGGER.debug("%s telemetry", _LABEL[source])
        if not r77:
            return None
        try:
            raw = bytes.fromhex(r77)
        except ValueError:
            return PollResult.REJECTED
        if not is_status_body(raw):
            return PollResult.REJECTED
        data = decode_blob(r77, self._control_config)
        if not data or not is_plausible(data, self._control_config):
            # A corrupt / misaligned frame: drop it so it never reaches the sensors or poisons the
            # odometer freshness gate.
            _LOGGER.debug("%s telemetry: implausible status; dropped", _LABEL[source])
            return PollResult.REJECTED
        fw = parse_fw_version(bytes.fromhex(r24)) if r24 else None
        if fw:
            self._last_fw = fw
        data.update(decode_control_config(self._control_config))
        data["fw_version"] = fw or self._last_fw
        data["source"] = source
        return data

    async def _cloud_state_candidate(self, vehicle_id: str) -> dict[str, Any] | PollResult | None:
        """Decoded cloud telemetry for this cycle, tagged source='cloud'. None if unreachable/offline.

        Runs the same 23 -> 24 -> 77 sequence as BLE over ``/remoteControl`` (the cloud echoes each
        reply in ``data`` as ``deviceSn__<hex>``). Network errors are swallowed only when BLE is
        configured (BLE already had its turn this cycle); with no BLE source they propagate so the
        coordinator surfaces UpdateFailed. Auth errors always propagate.
        """
        if not self._device_sn:
            return None
        try:
            r23 = await self._cloud.query(vehicle_id, self._device_sn, "23")
            if r23 != FW_LOCATION_APP_MODE:
                return self._decode_candidate(r23, None, None, "cloud")
            r24 = await self._cloud.query(vehicle_id, self._device_sn, "24")
            r77 = await self._cloud.query(vehicle_id, self._device_sn, "77")
        except (CarLinkoDeviceOfflineError, CarLinkoNoReplyError) as err:
            # The T-box has no cellular link or did not answer: no state, but not a failure — the
            # coordinator keeps the last-known values and flags the car offline.
            _LOGGER.debug("Cloud telemetry: device offline (%s)", err)
            return None
        except CarLinkoConnectionError as err:
            if self._ble_read is not None:
                _LOGGER.debug("Cloud telemetry: unreachable (%s)", err)
                return None
            raise
        return self._decode_candidate(r23, r24, r77, "cloud")

    def _decode_fresh_blob(self, blob: str, source: str) -> dict[str, Any] | None:
        """Decode a status blob a just-completed control read back (last-known firmware, no app gate)."""
        return self._decode_status(blob, source, f"{_LABEL[source]} telemetry after control")

    def decode_push(self, blob: str) -> dict[str, Any] | None:
        """Decode a status blob pushed on the WebSocket, tagged source='websocket'."""
        return self._decode_status(blob, "websocket", "WebSocket telemetry")

    def _decode_status(self, blob: str, source: str, label: str) -> dict[str, Any] | None:
        """Decode a bare status blob (last-known firmware, no app gate); None if it shouldn't be trusted."""
        _LOGGER.debug("%s", label)
        try:
            raw = bytes.fromhex(blob)
        except ValueError:
            return None
        if not is_status_body(raw):
            return None
        data = decode_blob(blob, self._control_config)
        if not data or not is_plausible(data, self._control_config):
            _LOGGER.debug("%s: implausible status; dropped", label)
            return None
        data.update(decode_control_config(self._control_config))
        data["fw_version"] = self._last_fw
        data["source"] = source
        return data

    async def _ble_state_candidate(self, vehicle_id: str) -> dict[str, Any] | PollResult | None:
        """Decoded BLE telemetry for this cycle, tagged source='ble'. None if out of range.

        Runs the full 23 -> 24 -> 77 read over a short-lived connection.
        """
        if self._ble_read is None:
            return None
        try:
            replies = await self._ble_read()
        except CarLinkoBleError as err:
            _LOGGER.debug("BLE telemetry: unavailable (%s)", err)
            return None
        except Exception as err:
            # BLE is best-effort: a stray bleak/proxy error must not fail the whole update, so the
            # cloud fallback and the last-known values survive it.
            _LOGGER.warning("BLE telemetry: read failed unexpectedly\n%s", redact_traceback(err))
            return None
        if not replies:
            _LOGGER.debug("BLE telemetry: car not discovered")
            return None
        r23, r24, r77 = replies
        return self._decode_candidate(r23, r24, r77, "ble")

    def set_departure_read(self, departed_at: float | None) -> None:
        """Only a pending departure in combined mode can override BLE priority."""
        self._departure_read = (
            departed_at if self._transport_mode == TRANSPORT_BLE_CLOUD else None
        )

    # ---- one update cycle ----

    async def poll_telemetry(self, vehicle_id: str) -> dict[str, Any] | PollResult | None:
        """Poll one cycle and return telemetry, a rejection, or None for no response.

        The per-model control config lives on `/user/vehicle`, which answers even while the car
        has no signal, so fetch (and cache) it first. That way capability flags are available
        even when only BLE responds.

        ``cloud`` reads cloud only and ``ble`` BLE only. ``ble_cloud`` reads BLE first and asks the
        cloud only when BLE gave no usable state, so each cycle makes a single read.
        """
        self.live_ble_read = False
        departure = self._departure_read
        self._departure_read = None
        self.fallback_started_at = None
        await self.get_vehicle_control_config(vehicle_id)
        # Reuse a current control readback, but never use a pre-departure snapshot.
        rejected = False
        readback_at = self._fresh_blob[0] if self._fresh_blob else None
        fresh = self._take_fresh_blob()
        if fresh is not None and (
            departure is None or (readback_at is not None and readback_at >= departure)
        ):
            state = self._decode_fresh_blob(*fresh)
            if state is not None:
                return state
            rejected = True
        if departure is not None:
            return await self._cloud_state_candidate(vehicle_id)
        mode = self._transport_mode
        if mode != TRANSPORT_CLOUD:
            state = await self._ble_state_candidate(vehicle_id)
            if isinstance(state, dict):
                self.live_ble_read = True
                return state
            rejected |= state is PollResult.REJECTED
            if mode == TRANSPORT_BLE:
                return PollResult.REJECTED if rejected else None
            if self._ble_read is not None:
                _LOGGER.debug("BLE telemetry: no usable state; falling back to cloud")
        if mode == TRANSPORT_BLE_CLOUD:
            self.fallback_started_at = time.monotonic()
        state = await self._cloud_state_candidate(vehicle_id)
        return PollResult.REJECTED if state is None and rejected else state
