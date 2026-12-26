"""Binary sensors for the CarLinko integration."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .capabilities import TPMS_INDIRECT
from .const import (
    CONF_COMBINE_WINDOWS,
    CONF_DEVICE_SN,
    CONF_TRANSPORT_MODE,
    CONF_VEHICLE_BRAND,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_MODEL,
    CONF_VEHICLE_PLATE,
    DEFAULT_COMBINE_WINDOWS,
    DEFAULT_TRANSPORT_MODE,
    DOMAIN,
    TRANSPORT_CLOUD,
)
from .coordinator import CarLinkoCoordinator
from .cover import WINDOW_KEYS, WINDOWS_KEY


def _tyre_warning(states: list[str | None] | None) -> bool | None:
    """On if any wheel reports a state other than normal."""
    known = [s for s in states or () if s is not None]
    if not known:
        return None
    return any(s != "normal" for s in known)


@dataclass(frozen=True, kw_only=True)
class CarLinkoBinarySensorDescription(BinarySensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any] = lambda data: None
    enabled_if: Callable[[dict[str, Any]], bool] | None = None


BINARY_SENSORS: tuple[CarLinkoBinarySensorDescription, ...] = (
    CarLinkoBinarySensorDescription(
        key="door_front_left",
        translation_key="door_front_left",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda d: d.get("door_front_left"),
    ),
    CarLinkoBinarySensorDescription(
        key="door_front_right",
        translation_key="door_front_right",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda d: d.get("door_front_right"),
    ),
    CarLinkoBinarySensorDescription(
        key="door_rear_left",
        translation_key="door_rear_left",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda d: d.get("door_rear_left"),
    ),
    CarLinkoBinarySensorDescription(
        key="door_rear_right",
        translation_key="door_rear_right",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda d: d.get("door_rear_right"),
    ),
    CarLinkoBinarySensorDescription(
        key="ignition",
        translation_key="ignition",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=lambda d: d.get("ignition_on"),
    ),
    CarLinkoBinarySensorDescription(
        key="charging",
        translation_key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value_fn=lambda d: d.get("charging"),
    ),
    CarLinkoBinarySensorDescription(
        key="ac_compressor",
        translation_key="ac_compressor",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:air-conditioner",
        value_fn=lambda d: d.get("ac_compressor"),
    ),
    CarLinkoBinarySensorDescription(
        key="tyre_warning",
        translation_key="tyre_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:car-tire-alert",
        value_fn=lambda d: _tyre_warning(d.get("tyre_state")),
        enabled_if=lambda d: d.get("tpms_type") == TPMS_INDIRECT,
    ),
)


def _window_open(state: str | None) -> bool | None:
    return None if state is None else state != "closed"


# Per-window state, used when there are no per-window covers to carry it.
WINDOW_SENSORS: tuple[CarLinkoBinarySensorDescription, ...] = tuple(
    CarLinkoBinarySensorDescription(
        key=key,
        translation_key=key,
        device_class=BinarySensorDeviceClass.WINDOW,
        value_fn=lambda d, key=key: _window_open(d.get(key)),
    )
    for key in WINDOW_KEYS
)

# The four windows as one, used in telemetry-only mode when the windows are combined (there is no
# combined cover then): open if any window is not closed.
WINDOWS_SENSOR = CarLinkoBinarySensorDescription(
    key=WINDOWS_KEY,
    translation_key=WINDOWS_KEY,
    device_class=BinarySensorDeviceClass.WINDOW,
    value_fn=lambda d: _window_open(d.get(WINDOWS_KEY)),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: CarLinkoCoordinator = hass.data[DOMAIN][entry.entry_id]
    data = coordinator.data or {}
    entities: list[BinarySensorEntity] = [CarLinkoOnlineSensor(coordinator, entry)]
    entities += [
        CarLinkoBinarySensor(coordinator, entry, desc)
        for desc in BINARY_SENSORS
        if desc.enabled_if is None or desc.enabled_if(data)
    ]
    vehicle_id = entry.data[CONF_VEHICLE_ID]
    registry = er.async_get(hass)
    combine = entry.options.get(CONF_COMBINE_WINDOWS, DEFAULT_COMBINE_WINDOWS)
    if coordinator.telemetry_only:
        # No window covers: these sensors carry the state, combined or per window.
        window_sensors = (WINDOWS_SENSOR,) if combine else WINDOW_SENSORS
    else:
        # The combined cover gets per-window sensors; per-window covers carry the state themselves.
        window_sensors = WINDOW_SENSORS if combine else ()
    entities += [CarLinkoBinarySensor(coordinator, entry, desc) for desc in window_sensors]
    # Drop the window sensors left over from another layout.
    for desc in (*WINDOW_SENSORS, WINDOWS_SENSOR):
        if desc in window_sensors:
            continue
        if entity_id := registry.async_get_entity_id("binary_sensor", DOMAIN, f"{vehicle_id}_{desc.key}"):
            registry.async_remove(entity_id)
    # "At home" presence = car in BLE range; only when BLE is enabled.
    if entry.options.get(CONF_TRANSPORT_MODE, DEFAULT_TRANSPORT_MODE) != TRANSPORT_CLOUD:
        entities.append(CarLinkoPresenceSensor(coordinator, entry))
    async_add_entities(entities)


class _CarLinkoBinaryBase(CoordinatorEntity[CarLinkoCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry

    @property
    def device_info(self) -> DeviceInfo:
        return _vehicle_device_info(self._entry)


def _vehicle_device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.data[CONF_VEHICLE_ID])},
        name=entry.data[CONF_VEHICLE_PLATE],
        manufacturer=entry.data[CONF_VEHICLE_BRAND],
        model=entry.data[CONF_VEHICLE_MODEL],
        serial_number=entry.data[CONF_DEVICE_SN],
    )


class CarLinkoOnlineSensor(_CarLinkoBinaryBase):
    _attr_translation_key = "online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_online"

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        return bool(self.coordinator.data.get("online"))


class CarLinkoPresenceSensor(BinarySensorEntity):
    """Report vehicle proximity independently of the telemetry coordinator."""

    _attr_translation_key = "at_home"
    _attr_device_class = BinarySensorDeviceClass.PRESENCE
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        self._presence = coordinator.presence
        self._attr_device_info = _vehicle_device_info(entry)
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_at_home"

    async def async_added_to_hass(self) -> None:
        if self._presence is not None:
            self.async_on_remove(self._presence.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        return self._presence.is_home if self._presence else None


class CarLinkoBinarySensor(_CarLinkoBinaryBase):
    entity_description: CarLinkoBinarySensorDescription

    def __init__(
        self, coordinator: CarLinkoCoordinator, entry: ConfigEntry, description: CarLinkoBinarySensorDescription
    ) -> None:
        super().__init__(coordinator, entry)
        self.entity_description = description
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        return self.entity_description.value_fn(self.coordinator.data)
