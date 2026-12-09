"""Vehicle models for setups without a CarLinko account.

Each model carries the vehicleControlConfig the cloud would publish for it on ``/user/vehicle``, in
the same shape, so it goes through :func:`.capabilities.parse_vehicle_control_config` unchanged.

Pure data: no Home Assistant, bleak or network dependency.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class VehicleModel:
    key: str
    brand: str
    name: str
    control_config: dict[str, Any] = field(default_factory=dict)


# Battery EV with direct tyre-pressure sensors and no remote controls.
GENERIC = VehicleModel(
    key="generic",
    brand="CarLinko",
    name="Generic",
    control_config={
        "tirePressureType": 1,
        "appKpaFormula": "data * 1.373",
        "tirePressureInvalid": ["FF"],
        "tireTempInvalid": ["FF"],
        "powerConsumption": True,
        "fuelConsumption": False,
        "Engine": False,
    },
)

# Dropdown order: generic first, then the supported models.
MODELS: dict[str, VehicleModel] = {m.key: m for m in (GENERIC,)}
DEFAULT_MODEL = GENERIC.key


def get_model(key: str | None) -> VehicleModel:
    """The model for ``key``, or the generic one if it is unknown."""
    return MODELS.get(key or "", GENERIC)
