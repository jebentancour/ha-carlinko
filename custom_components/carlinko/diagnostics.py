"""CarLinko diagnostics with no account or vehicle identifiers."""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import CarLinkoCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the current polling decision."""
    coordinator: CarLinkoCoordinator = hass.data[DOMAIN][entry.entry_id]
    polling = coordinator.polling
    return {
        "polling_mode": polling.mode if polling else "fixed",
        "poll_interval_seconds": coordinator.update_interval.total_seconds(),
        "adaptive": {
            "minimum_seconds": polling.minimum,
            "maximum_seconds": polling.maximum,
            "consecutive_failures": polling.failures,
        } if polling else None,
    }
