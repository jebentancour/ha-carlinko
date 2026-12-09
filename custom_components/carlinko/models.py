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


# Any car: electric and fuel sensors both (a battery EV reads 0 on the fuel ones), direct
# tyre-pressure sensors and no remote controls.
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
        "fuelConsumption": True,
    },
)

OMODA_E5 = VehicleModel(
    key="omoda_e5",
    brand="OMODA",
    name="E5",
    control_config={
        "Lock": True,
        "WindowsOpen": True,
        "WindowsClose": True,
        "WindowsVent": True,
        "Sunroof": True,
        "SunroofTilting": True,
        "TrunkType": 1,
        "Trunk": False,
        "PowerLiftgate": True,
        "Search": True,
        "Engine": False,
        "ChargingManagement": True,
        "chargingPower": True,
        "chargingCycle": 2,
        "ScheduledCharging": True,
        "ScheduledTravel": True,
        "SteeringWheelHeater": False,
        "FrontWindshieldHeater": False,
        "steeringWhee": 0,
        "powerConsumption": True,
        "appKpaFormula": "data * 1.373",
        "appPsiFormula": "data * 1.373 * 0.145",
        "appBarFormula": "data * 1.373 * 0.01",
        "webTirePressureFormula": "kPa：data * 1.373",
        "webConversionFormula1": "psi：data * 1.373 * 0.145",
        "webConversionFormula2": "bar：data * 1.373 * 0.01",
        "tireTempFormula": "data * 0.65 - 40",
        "tirePressureInvalid": ["FF"],
        "tireTempInvalid": ["FF"],
        "chargingTimeInvalidValue": ["3FE", "3FF", "7FE", "7FF"],
        "A/C": {
            "Switch": True,
            "SetTemperature": True,
            "SetTemperatureMin": 15,
            "SetTemperatureMax": 31,
            "TemperatureStepValue": 1,
            "TemperatureType": 0,
            "SetDuration": True,
            "RapidCool": True,
            "RapidHeat": True,
            "Defogging": True,
            "DriverHeater": True,
            "AssistantHeater": True,
            "DriverVent": True,
            "AssistantVent": True,
            "LeftHeaterList": [True, True, True],
            "RightHeaterList": [True, True, True],
            "LeftVentList": [True, True, True],
            "RightVentList": [True, True, True],
            "RearHeater": False,
            "RearHeaterList": [False, False, False],
            "RearVentList": [False, False, False],
            "AirPurification": False,
            "HighLowGear": False,
        },
    },
)

# Dropdown order: generic first, then the supported models.
MODELS: dict[str, VehicleModel] = {m.key: m for m in (GENERIC, OMODA_E5)}
DEFAULT_MODEL = GENERIC.key


def get_model(key: str | None) -> VehicleModel:
    """The model for ``key``, or the generic one if it is unknown."""
    return MODELS.get(key or "", GENERIC)
