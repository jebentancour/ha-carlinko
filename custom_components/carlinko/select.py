"""Select entities for the CarLinko integration."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CMD_AC_LEVEL,
    CONF_DEVICE_SN,
    CONF_VEHICLE_BRAND,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_MODEL,
    CONF_VEHICLE_PLATE,
    DOMAIN,
)
from .coordinator import CarLinkoCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: CarLinkoCoordinator = hass.data[DOMAIN][entry.entry_id]
    data = coordinator.data or {}
    if data.get("control_ac_high_low_gear"):
        async_add_entities([CarLinkoAcLevelSelect(coordinator, entry)])


class CarLinkoAcLevelSelect(CoordinatorEntity[CarLinkoCoordinator], SelectEntity):
    """A/C Low / High level; reported only while the A/C is on."""

    _attr_has_entity_name = True
    _attr_translation_key = "ac_level"
    _attr_icon = "mdi:fan"

    def __init__(self, coordinator: CarLinkoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_options = list(CMD_AC_LEVEL)
        self._attr_unique_id = f"{entry.data[CONF_VEHICLE_ID]}_ac_level"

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
    def current_option(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("ac_level")

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.client.send_control(
            self._entry.data[CONF_VEHICLE_ID], self._entry.data[CONF_DEVICE_SN], CMD_AC_LEVEL[option]
        )
        await self.coordinator.async_request_refresh()
