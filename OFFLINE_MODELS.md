# Models for the setup without an account

The [setup without an account](README.md#without-an-account) has no CarLinko account to read
the car's configuration from, so you pick a model instead. Each model carries the configuration
the CarLinko cloud publishes for that car (its `vehicleControlConfig`), and the integration
uses it as if the cloud had sent it.

## What the model sets

Without an account only telemetry is read, so only these keys matter:

- `powerConsumption` — creates Power Consumption.
- `fuelConsumption` — creates Fuel Level, Fuel Range, Fuel Consumption and Engine RPM.
- `tirePressureType` — `1` (or missing): a pressure sensor per wheel. `2`: a status sensor per
  wheel and Tyre Warning. Both create a temperature sensor per wheel.
- `appKpaFormula` — the scale from the raw tyre value to pressure (1.373 if missing).
- `SetTemperatureMin` / `SetTemperatureMax` (under `A/C`) — readings with an A/C setpoint
  outside this range are dropped as corrupt. If missing, the check is skipped.

The control keys (`Lock`, `Engine`, `A/C` switches…) have no effect: without an account the
car can't be controlled.

## Available models

| Model | `powerConsumption` | `fuelConsumption` | `tirePressureType` | `appKpaFormula` | A/C setpoint | Reported by |
|---|---|---|---|---|---|---|
| Generic | `true` | `true` | `1` | `data * 1.373` | — | — |
| OMODA E5 | `true` | `false` | `1` | `data * 1.373` | 15–31 °C | [@jebentancour](https://github.com/jebentancour) |

Choose **Generic** if your car isn't listed. On a battery EV its fuel sensors read 0 (Fuel
Range repeats the battery range); disable them if you don't want them. It doesn't fit cars with
`tirePressureType` `2`: add yours.

## Add your car

You need your car's `vehicleControlConfig`. If you can set up the integration once **with an
account**, it is saved in the config entry: in your Home Assistant configuration folder, open
`.storage/core.config_entries`, find the `carlinko` entry and copy only the value of
`control_config`. That file also holds your CarLinko password, so don't share anything else
from it.

Then either:

- [Open an issue](https://github.com/jebentancour/ha-carlinko/issues) with your model, region
  and the `control_config` value, or
- Send a pull request that adds a `VehicleModel` to
  [`models.py`](custom_components/carlinko/models.py) (append it to `MODELS`) and a row to the
  table above.
