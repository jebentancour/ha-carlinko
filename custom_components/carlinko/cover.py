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
from .cover_transitions import (
    CLOSED_POSITION,
    OPEN_POSITION,
    VENT_POSITION,
    cover_position,
)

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


class CarLinkoCover(CoordinatorEntity[CarLinkoCoordinator], CoverEntity):
    """A cover that shows as opening / closing from a command until a reading confirms it."""

    _attr_has_entity_name = True
    # Opcode per position the car can be sent to.
    _opcodes: dict[int, str]

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry, data_key: str) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._data_key = data_key
        # Telemetry keys of every cover this one's commands move.
        self._moved_keys: tuple[str, ...] = (data_key,)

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
    def _position(self) -> int | None:
        return cover_position((self.coordinator.data or {}).get(self._data_key))

    @property
    def is_closed(self) -> bool | None:
        position = self._position
        return None if position is None else position == CLOSED_POSITION

    @property
    def is_opening(self) -> bool:
        return self.coordinator.cover_transitions.is_opening(self._data_key)

    @property
    def is_closing(self) -> bool:
        return self.coordinator.cover_transitions.is_closing(self._data_key)

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self._async_move(OPEN_POSITION)

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self._async_move(CLOSED_POSITION)

    async def async_toggle(self, **kwargs: Any) -> None:
        # The default remembers the last direction shown, so after a failed close it would open.
        if self.is_closed or self.is_closing:
            await self.async_open_cover()
        else:
            await self.async_close_cover()

    async def _async_move(self, target: int) -> None:
        transitions = self.coordinator.cover_transitions
        data = self.coordinator.data or {}
        command = transitions.async_start({key: data.get(key) for key in self._moved_keys}, target)
        try:
            await self.coordinator.client.send_control(
                self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], self._opcodes[target]
            )
        except BaseException:  # cancellation included
            transitions.async_discard(command)
            raise
        await self.coordinator.async_request_refresh()


class CarLinkoPositionCover(CarLinkoCover):
    """A cover with a vent / tilt position between closed and open."""

    @property
    def current_cover_position(self) -> int | None:
        return self._position

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """0 closes, up to VENT_MAX_POSITION vents if the car can, above opens."""
        position = kwargs[ATTR_POSITION]
        if position == 0:
            target = CLOSED_POSITION
        elif position <= VENT_MAX_POSITION and VENT_POSITION in self._opcodes:
            target = VENT_POSITION
        else:
            target = OPEN_POSITION
        await self._async_move(target)


class CarLinkoLiftgateCover(CarLinkoCover):
    _attr_translation_key = "liftgate"
    _attr_device_class = CoverDeviceClass.DOOR
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "liftgate_open")
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_liftgate"
        self._opcodes = {CLOSED_POSITION: CMD_LIFTGATE_CLOSE, OPEN_POSITION: CMD_LIFTGATE_OPEN}


class CarLinkoSunroofCover(CarLinkoPositionCover):
    _attr_translation_key = "sunroof"
    _attr_device_class = CoverDeviceClass.WINDOW
    _attr_supported_features = (
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.SET_POSITION
    )

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "sunroof_state")
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_sunroof"
        self._opcodes = {CLOSED_POSITION: CMD_SUNROOF_CLOSE, OPEN_POSITION: CMD_SUNROOF_OPEN}
        if (coordinator.data or {}).get("control_sunroof_tilt"):
            self._opcodes[VENT_POSITION] = CMD_SUNROOF_TILT


class CarLinkoSunshadeCover(CarLinkoCover):
    """Powered roof sunshade."""

    _attr_translation_key = "roof_sunshade"
    _attr_device_class = CoverDeviceClass.SHADE
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "sunshade_open")
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_roof_sunshade"
        self._opcodes = {CLOSED_POSITION: CMD_ROOF_SUNSHADE_CLOSE, OPEN_POSITION: CMD_ROOF_SUNSHADE_OPEN}


class CarLinkoWindowCover(CarLinkoPositionCover):
    """One window's state, or all four combined. Commands always move all four windows."""

    _attr_device_class = CoverDeviceClass.WINDOW

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry, data_key: str) -> None:
        super().__init__(coordinator, entry, data_key)
        self._moved_keys = (*WINDOW_KEYS, WINDOWS_KEY)
        self._attr_translation_key = data_key
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_{data_key}"
        data = coordinator.data or {}
        self._opcodes = {CLOSED_POSITION: CMD_WINDOWS_CLOSE, OPEN_POSITION: CMD_WINDOWS_OPEN}
        if data.get("control_windows_vent"):
            self._opcodes[VENT_POSITION] = CMD_WINDOWS_VENT
        features = CoverEntityFeature(0)
        if data.get("control_windows_open"):
            features |= CoverEntityFeature.OPEN
        if data.get("control_windows_close"):
            features |= CoverEntityFeature.CLOSE
        if data.get("control_windows_open") and data.get("control_windows_close"):
            features |= CoverEntityFeature.SET_POSITION
        self._attr_supported_features = features
