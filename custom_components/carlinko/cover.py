"""Cover entity for the CarLinko integration."""
from __future__ import annotations

from typing import Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CMD_LIFTGATE_CLOSE,
    CMD_LIFTGATE_OPEN,
    CMD_ROOF_SUNSHADE_CLOSE,
    CMD_ROOF_SUNSHADE_OPEN,
    CMD_SUNROOF_CLOSE,
    CMD_SUNROOF_OPEN,
    CMD_SUNROOF_TILT,
    CMD_WINDOWS_CLOSE,
    CMD_WINDOWS_OPEN,
    CMD_WINDOWS_VENT,
    CONF_COMBINE_WINDOWS,
    CONF_DEVICE_SN,
    CONF_VEHICLE_BRAND,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_MODEL,
    CONF_VEHICLE_PLATE,
    DEFAULT_COMBINE_WINDOWS,
    DOMAIN,
)
from .coordinator import CarLinkoCoordinator

# Vent / tilt has no graduated position: it reads as this much open.
VENT_POSITION = 10
# Highest requested position that maps to vent / tilt; anything above opens fully.
VENT_MAX_POSITION = 50

# Telemetry key (also the translation key and unique-id suffix) per window.
WINDOW_KEYS: tuple[str, ...] = ("window_front_left", "window_front_right", "window_rear_left", "window_rear_right")
# The four windows combined into one.
WINDOWS_KEY = "windows"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: CarLinkoCoordinator = hass.data[DOMAIN][entry.entry_id]
    data = coordinator.data or {}
    entities: list[CoverEntity] = []
    if data.get("control_liftgate"):
        entities.append(CarLinkoLiftgateCover(coordinator, entry))
    if data.get("control_sunroof"):
        entities.append(CarLinkoSunroofCover(coordinator, entry))
    if data.get("control_roof_sunshade"):
        entities.append(CarLinkoSunshadeCover(coordinator, entry))
    combine = entry.options.get(CONF_COMBINE_WINDOWS, DEFAULT_COMBINE_WINDOWS)
    if data.get("control_windows_open") or data.get("control_windows_close"):
        keys = (WINDOWS_KEY,) if combine else WINDOW_KEYS
        entities += [CarLinkoWindowCover(coordinator, entry, key) for key in keys]
    # Drop the covers left over from the other window layout.
    registry = er.async_get(hass)
    vehicle_id = entry.data[CONF_VEHICLE_ID]
    for key in WINDOW_KEYS if combine else (WINDOWS_KEY,):
        if entity_id := registry.async_get_entity_id("cover", DOMAIN, f"{vehicle_id}_{key}"):
            registry.async_remove(entity_id)
    async_add_entities(entities)


def _position_opcode(position: int, close: str, open_: str, vent: str | None) -> str:
    """Opcode for a requested position: 0 closes, up to VENT_MAX_POSITION vents, above opens."""
    if position == 0:
        return close
    if vent and position <= VENT_MAX_POSITION:
        return vent
    return open_


class CarLinkoLiftgateCover(CoordinatorEntity[CarLinkoCoordinator], CoverEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "liftgate"
    _attr_device_class = CoverDeviceClass.DOOR
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_liftgate"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.data[CONF_VEHICLE_ID])},
            name=self._entry.data[CONF_VEHICLE_PLATE],
            manufacturer=self._entry.data[CONF_VEHICLE_BRAND],
            model=self._entry.data[CONF_VEHICLE_MODEL],
            serial_number=self._entry.data[CONF_DEVICE_SN],
        )

    @property
    def is_closed(self) -> bool | None:
        if not self.coordinator.data:
            return None
        open_ = self.coordinator.data.get("liftgate_open")
        return None if open_ is None else not open_

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_LIFTGATE_OPEN
        )
        await self.coordinator.async_request_refresh()

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_LIFTGATE_CLOSE
        )
        await self.coordinator.async_request_refresh()


class CarLinkoSunroofCover(CoordinatorEntity[CarLinkoCoordinator], CoverEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "sunroof"
    _attr_device_class = CoverDeviceClass.WINDOW

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_sunroof"
        self._tilt = bool(coordinator.data and coordinator.data.get("control_sunroof_tilt"))
        self._attr_supported_features = (
            CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.SET_POSITION
        )

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.data[CONF_VEHICLE_ID])},
            name=self._entry.data[CONF_VEHICLE_PLATE],
            manufacturer=self._entry.data[CONF_VEHICLE_BRAND],
            model=self._entry.data[CONF_VEHICLE_MODEL],
            serial_number=self._entry.data[CONF_DEVICE_SN],
        )

    @property
    def is_closed(self) -> bool | None:
        if not self.coordinator.data:
            return None
        state = self.coordinator.data.get("sunroof_state")
        return None if state is None else state == "closed"

    @property
    def current_cover_position(self) -> int | None:
        if not self.coordinator.data:
            return None
        state = self.coordinator.data.get("sunroof_state")
        if state is None:
            return None
        return {"closed": 0, "tilted": VENT_POSITION}.get(state, 100)

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_SUNROOF_OPEN
        )
        await self.coordinator.async_request_refresh()

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_SUNROOF_CLOSE
        )
        await self.coordinator.async_request_refresh()

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        opcode = _position_opcode(
            kwargs[ATTR_POSITION], CMD_SUNROOF_CLOSE, CMD_SUNROOF_OPEN, CMD_SUNROOF_TILT if self._tilt else None
        )
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], opcode
        )
        await self.coordinator.async_request_refresh()


class CarLinkoSunshadeCover(CoordinatorEntity[CarLinkoCoordinator], CoverEntity):
    """Powered roof sunshade."""

    _attr_has_entity_name = True
    _attr_translation_key = "roof_sunshade"
    _attr_device_class = CoverDeviceClass.SHADE
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_roof_sunshade"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.data[CONF_VEHICLE_ID])},
            name=self._entry.data[CONF_VEHICLE_PLATE],
            manufacturer=self._entry.data[CONF_VEHICLE_BRAND],
            model=self._entry.data[CONF_VEHICLE_MODEL],
            serial_number=self._entry.data[CONF_DEVICE_SN],
        )

    @property
    def is_closed(self) -> bool | None:
        if not self.coordinator.data:
            return None
        open_ = self.coordinator.data.get("sunshade_open")
        return None if open_ is None else not open_

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_ROOF_SUNSHADE_OPEN
        )
        await self.coordinator.async_request_refresh()

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_ROOF_SUNSHADE_CLOSE
        )
        await self.coordinator.async_request_refresh()


class CarLinkoWindowCover(CoordinatorEntity[CarLinkoCoordinator], CoverEntity):
    """One window's state, or all four combined. Commands always move all four windows."""

    _attr_has_entity_name = True
    _attr_device_class = CoverDeviceClass.WINDOW

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry, data_key: str) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._data_key = data_key
        self._attr_translation_key = data_key
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_{data_key}"
        data = coordinator.data or {}
        self._vent = bool(data.get("control_windows_vent"))
        features = CoverEntityFeature(0)
        if data.get("control_windows_open"):
            features |= CoverEntityFeature.OPEN
        if data.get("control_windows_close"):
            features |= CoverEntityFeature.CLOSE
        if data.get("control_windows_open") and data.get("control_windows_close"):
            features |= CoverEntityFeature.SET_POSITION
        self._attr_supported_features = features

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.data[CONF_VEHICLE_ID])},
            name=self._entry.data[CONF_VEHICLE_PLATE],
            manufacturer=self._entry.data[CONF_VEHICLE_BRAND],
            model=self._entry.data[CONF_VEHICLE_MODEL],
            serial_number=self._entry.data[CONF_DEVICE_SN],
        )

    @property
    def is_closed(self) -> bool | None:
        if not self.coordinator.data:
            return None
        state = self.coordinator.data.get(self._data_key)
        return None if state is None else state == "closed"

    @property
    def current_cover_position(self) -> int | None:
        if not self.coordinator.data:
            return None
        state = self.coordinator.data.get(self._data_key)
        if state is None:
            return None
        return {"closed": 0, "vent": VENT_POSITION}.get(state, 100)

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_WINDOWS_OPEN
        )
        await self.coordinator.async_request_refresh()

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_WINDOWS_CLOSE
        )
        await self.coordinator.async_request_refresh()

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        opcode = _position_opcode(
            kwargs[ATTR_POSITION], CMD_WINDOWS_CLOSE, CMD_WINDOWS_OPEN, CMD_WINDOWS_VENT if self._vent else None
        )
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], opcode
        )
        await self.coordinator.async_request_refresh()
