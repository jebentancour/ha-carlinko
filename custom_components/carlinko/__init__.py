"""The CarLinko integration (Jaecoo / Omoda / Chery EVs on the CarLinko cloud, with optional BLE)."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import ble
from .api import CarLinkoClient
from .ble import CarLinkoBleConnectFailed, CarLinkoBleUnavailable
from .cloud import AccountSession, CarLinkoConnectionError
from .const import (
    CONF_BLE_ADDRESS,
    CONF_CONTROL_CONFIG,
    CONF_DEVICE_SN,
    CONF_MODEL,
    CONF_REGION,
    CONF_SETUP_MODE,
    CONF_TELEMETRY_ONLY,
    CONF_TRANSPORT_MODE,
    CONF_USER_ID,
    CONF_VEHICLE_ID,
    CONF_VIN,
    CONF_WEBSOCKET,
    DEFAULT_REGION,
    DEFAULT_TELEMETRY_ONLY,
    DEFAULT_TRANSPORT_MODE,
    DEFAULT_WEBSOCKET,
    DOMAIN,
    SETUP_OFFLINE,
    TRANSPORT_BLE,
    TRANSPORT_BLE_CLOUD,
    TRANSPORT_CLOUD,
)
from .coordinator import CarLinkoCoordinator
from .models import get_model
from .presence import VehiclePresence
from .ws_monitor import WEBSOCKET_SENSOR_KEYS, WebSocketMonitor

_LOGGER = logging.getLogger(__name__)
_CONTROL_LOCK_TIMEOUT = 5.0

_ACCOUNTS = f"{DOMAIN}_accounts"

TELEMETRY_PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.IMAGE,
]
CONTROL_PLATFORMS = [
    Platform.BUTTON,
    Platform.LOCK,
    Platform.COVER,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.FAN,
    Platform.CLIMATE,
]


def _offline(entry: ConfigEntry) -> bool:
    """Set up without an account: Bluetooth telemetry only, capabilities from the chosen model."""
    return entry.data.get(CONF_SETUP_MODE) == SETUP_OFFLINE


def _telemetry_only(entry: ConfigEntry) -> bool:
    return _offline(entry) or entry.options.get(CONF_TELEMETRY_ONLY, DEFAULT_TELEMETRY_ONLY)


def _platforms(entry: ConfigEntry) -> list[Platform]:
    if _telemetry_only(entry):
        return TELEMETRY_PLATFORMS
    return TELEMETRY_PLATFORMS + CONTROL_PLATFORMS


def _account_session(hass: HomeAssistant, entry: ConfigEntry) -> AccountSession:
    """The session shared by the entries of one account, so their logins don't sign each other out."""
    accounts = hass.data.setdefault(_ACCOUNTS, WeakValueDictionary())
    key = (entry.data.get(CONF_REGION, DEFAULT_REGION), entry.data.get(CONF_EMAIL, "").strip().lower())
    account = accounts.get(key)
    if account is None:
        account = accounts[key] = AccountSession()
    return account


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_get_clientsession(hass)
    offline = _offline(entry)
    transport_mode = (
        TRANSPORT_BLE if offline else entry.options.get(CONF_TRANSPORT_MODE, DEFAULT_TRANSPORT_MODE)
    )
    telemetry_only = _telemetry_only(entry)
    client = CarLinkoClient(
        session,
        entry.data.get(CONF_EMAIL, ""),
        entry.data.get(CONF_PASSWORD, ""),
        entry.data.get(CONF_REGION, DEFAULT_REGION),
        hass.config.time_zone,
        transport_mode=transport_mode,
        device_sn=entry.data[CONF_DEVICE_SN],
        telemetry_only=telemetry_only,
        account=None if offline else _account_session(hass, entry),
    )
    if offline:
        client.set_fixed_control_config(get_model(entry.data.get(CONF_MODEL)).control_config)
    else:
        client.set_control_config_fallback(entry.data.get(CONF_CONTROL_CONFIG))

    if telemetry_only:
        vin, user_id = None, None
        _remove_control_entities(hass, entry)
    else:
        vin, user_id = await _resolve_identity(hass, entry, client)
        client.set_control_identity(vin, user_id)

    coordinator = CarLinkoCoordinator(hass, entry, client)
    if transport_mode != TRANSPORT_CLOUD:
        resolve_address = await _setup_ble_transport(
            hass, entry, coordinator, vin, user_id, telemetry_only,
            cloud_fallback=transport_mode == TRANSPORT_BLE_CLOUD,
        )

        def request_presence_refresh(departure: bool = False) -> None:
            entry.async_create_background_task(
                hass, coordinator.async_request_presence_refresh(departure), f"{DOMAIN} presence refresh"
            )

        def request_departure_refresh() -> None:
            _LOGGER.debug("Scheduling HTTPS telemetry after confirmed BLE departure")
            request_presence_refresh(departure=True)

        coordinator.presence = VehiclePresence(
            hass, resolve_address(), request_presence_refresh, resolve_address,
            on_departure=request_departure_refresh if transport_mode == TRANSPORT_BLE_CLOUD else None,
        )

    coordinator.telemetry_only = telemetry_only
    await coordinator.async_config_entry_first_refresh()

    if not _websocket(entry, transport_mode):
        _remove_websocket_entities(hass, entry)
    else:
        coordinator.ws_monitor = WebSocketMonitor(
            client._cloud,
            entry.data.get(CONF_REGION, DEFAULT_REGION),
            entry.data[CONF_VEHICLE_ID],
            entry.data[CONF_DEVICE_SN],
            on_status=coordinator.async_handle_push,
        )

    # Save the config the cloud sent this start (only when it changed) as the next offline fallback.
    raw = client.control_config_raw
    if raw is not None and raw != entry.data.get(CONF_CONTROL_CONFIG):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_CONTROL_CONFIG: raw}
        )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.async_on_unload(coordinator.cover_transitions.async_cancel)
    if coordinator.presence is not None:
        coordinator.presence.async_start()
        entry.async_on_unload(coordinator.presence.async_stop)

    # Kept so unload matches what was set up, even after the telemetry-only option changes.
    coordinator.platforms = _platforms(entry)
    await hass.config_entries.async_forward_entry_setups(entry, coordinator.platforms)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    if coordinator.ws_monitor is not None:
        entry.async_create_background_task(hass, coordinator.ws_monitor.run(), f"{DOMAIN} WebSocket monitor")
    return True


def _websocket(entry: ConfigEntry, transport_mode: str) -> bool:
    return transport_mode != TRANSPORT_BLE and entry.options.get(CONF_WEBSOCKET, DEFAULT_WEBSOCKET)


def _remove_websocket_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the WebSocket sensors left in the registry from before the WebSocket was turned off."""
    registry = er.async_get(hass)
    suffixes = tuple(f"_{key}" for key in WEBSOCKET_SENSOR_KEYS)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id.endswith(suffixes):
            registry.async_remove(entity.entity_id)


def _remove_control_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop control entities left in the registry from before telemetry-only was turned on."""
    registry = er.async_get(hass)
    control_domains = {str(p) for p in CONTROL_PLATFORMS}
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain in control_domains:
            registry.async_remove(entity.entity_id)


async def _resolve_identity(
    hass: HomeAssistant, entry: ConfigEntry, client: CarLinkoClient
) -> tuple[str | None, str | None]:
    """VIN and userId sealed into every control, over BLE and cloud alike.

    Values are stored at config-flow time; existing entries are backfilled here once.
    """
    vin = entry.data.get(CONF_VIN)
    user_id = entry.data.get(CONF_USER_ID)
    updates: dict[str, str] = {}

    if not vin:
        try:
            vehicles = await client.get_vehicles()
            match = next((v for v in vehicles if v.vehicle_id == entry.data[CONF_VEHICLE_ID]), None)
            vin = match.vin if match else ""
        except CarLinkoConnectionError:
            vin = ""
        if vin:
            updates[CONF_VIN] = vin

    if not user_id:
        try:
            user_id = await client.get_user_id()
            updates[CONF_USER_ID] = user_id
        except CarLinkoConnectionError:
            user_id = None

    if updates:
        hass.config_entries.async_update_entry(entry, data={**entry.data, **updates})

    if not (vin and user_id):
        _LOGGER.warning(
            "VIN/userId could not be resolved and controls need both; "
            "controls will fail until the next reload"
        )
    return vin or None, user_id or None


async def _setup_ble_transport(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: CarLinkoCoordinator,
    vin: str | None,
    user_id: str | None,
    telemetry_only: bool = False,
    cloud_fallback: bool = False,
) -> Callable[[], str | None]:
    """Resolve the BLE address and wire the BLE transport onto the client."""
    client = coordinator.client
    session_lock = asyncio.Lock()
    waiting_controls = 0
    reads_allowed = asyncio.Event()
    reads_allowed.set()

    @asynccontextmanager
    async def _session(*, control: bool) -> AsyncIterator[None]:
        nonlocal waiting_controls
        if control:
            waiting_controls += 1
            reads_allowed.clear()
            try:
                # Bound only lock acquisition. Never time out an in-flight command here.
                async with asyncio.timeout(_CONTROL_LOCK_TIMEOUT if cloud_fallback else None):
                    await session_lock.acquire()
            except TimeoutError as err:
                raise CarLinkoBleUnavailable("BLE session busy") from err
            finally:
                waiting_controls -= 1
                if not waiting_controls:
                    reads_allowed.set()
        else:
            # A control may have queued while this read was waiting for the lock.
            while True:
                await reads_allowed.wait()
                await session_lock.acquire()
                if not waiting_controls:
                    break
                session_lock.release()
        try:
            yield
        finally:
            session_lock.release()

    def _connected() -> None:
        if coordinator.presence:
            coordinator.presence.async_connection_changed(True)

    def _disconnected() -> None:
        if coordinator.presence:
            coordinator.presence.async_connection_changed(False)

    device_sn = entry.data[CONF_DEVICE_SN]
    address = entry.data.get(CONF_BLE_ADDRESS)

    if not address:
        address = _discover_address(hass, device_sn)
        if address:
            hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BLE_ADDRESS: address})

    # Re-resolve the address at call time too, so BLE starts working once the car is first seen.
    addr_state = {"address": address}

    def _resolve_address() -> str | None:
        if addr_state["address"]:
            return addr_state["address"]
        addr_state["address"] = _discover_address(hass, device_sn)
        return addr_state["address"]

    async def _ble_read() -> tuple[str, str | None, str | None] | None:
        addr = _resolve_address()
        if not addr:
            return None
        async with _session(control=False):
            try:
                replies = await ble.async_read_telemetry(hass, addr, device_sn, on_connected=_connected)
                if replies and replies[2] and coordinator.presence:
                    coordinator.presence.async_ble_success(addr)
                return replies
            finally:
                _disconnected()

    vehicle_id = entry.data[CONF_VEHICLE_ID]

    async def _get_authorization() -> tuple[str, int] | None:
        # ownerId and authorization seconds left, fetched only if the car refuses with 0x44 (enrol needed).
        return await client.enrol_authorization(vehicle_id)

    pause = {"until": 0.0}

    async def _ble_send(opcode: str) -> str | None:
        addr = _resolve_address()
        if not addr:
            raise CarLinkoBleUnavailable("car not discovered over BLE")
        if not (vin and user_id):
            raise CarLinkoBleUnavailable("BLE control unavailable: missing VIN/userId")
        async with _session(control=True):
            if cloud_fallback and time.monotonic() < pause["until"]:
                raise CarLinkoBleUnavailable("paused after a failed connection")
            try:
                budget = {"connect_budget": ble.FALLBACK_CONNECT_BUDGET} if cloud_fallback else {}
                result = await ble.async_send_control(
                    hass, addr, device_sn, vin, user_id, opcode, _get_authorization,
                    on_connected=_connected, settle=client._settle, **budget,
                )
                if coordinator.presence:
                    coordinator.presence.async_ble_success(addr)
                return result
            except CarLinkoBleConnectFailed:
                if cloud_fallback:
                    pause["until"] = time.monotonic() + ble.CONNECT_FAILURE_PAUSE
                raise
            finally:
                _disconnected()

    client.set_ble_transport(None if telemetry_only else _ble_send, _ble_read)
    return _resolve_address


def _discover_address(hass: HomeAssistant, device_sn: str) -> str | None:
    """Find the T-box's BLE address by its advertised local name (CHR + last 8 of deviceSn)."""
    name = ble.device_name_from_sn(device_sn)
    for info in bluetooth.async_discovered_service_info(hass, connectable=True):
        if info.name == name:
            return info.address
    return None


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator: CarLinkoCoordinator = hass.data[DOMAIN][entry.entry_id]
    unloaded = await hass.config_entries.async_unload_platforms(entry, coordinator.platforms)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unloaded
