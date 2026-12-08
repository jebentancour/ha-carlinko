# Compatibility

Vehicles that owners have run with this integration, with the quirks they found. CarLinko cars
come in many models, regions and T-box firmware versions, and each one reports a slightly
different set of data, so this list grows with your reports.

## Add your car

Share your model, region, T-box firmware (shown in the integration's Firmware Version sensor or
in the CarLinko app) and what works or doesn't:

- [Open an issue](https://github.com/jebentancour/ha-carlinko/issues), or
- Send a pull request adding a row to the table below.

Both are welcome, even if everything works.

## Supported vehicles

| Model | Region | T-box firmware | Notes | Reported by |
|---|---|---|---|---|
| Omoda E5 (BEV) | Uruguay (`sam`) | 2.3.1_050501S | All features, over cloud and Bluetooth. Regen power reported while driving. | [@jebentancour](https://github.com/jebentancour) |
| Jaecoo J7 PHEV | Brazil (`sam`) | — | Reports `Engine: false` and `fuelConsumption: true`; gets Fuel Level, Fuel Range and Engine RPM. | [@alandebortolo](https://github.com/alandebortolo) ([#4](https://github.com/jebentancour/ha-carlinko/pull/4)) |
| Chery Q EV | South Africa (`saf`) | — | Sends a 72-byte status blob (accepted since v0.15.0). Odometer reads 0, also in the official app. Range is the rated range. | [@SwartBlixem](https://github.com/SwartBlixem) ([#5](https://github.com/jebentancour/ha-carlinko/issues/5)) |
| Chery Q EV | South Africa (`saf`) | — | Works over Bluetooth while the cloud link isn't activated (since v0.15.1). | [@rg2k](https://github.com/rg2k) ([#10](https://github.com/jebentancour/ha-carlinko/issues/10)) |
| Chery Q Elite | South Africa (`saf`) | 1.4.2_042E00F | Controls and most sensors work. Power and Regen Power read 0: the car doesn't report them. Charging power only during DC charging above ~15 kW. WLTP range equals battery range. Battery level and odometer in whole units. | [@NeillHerbst](https://github.com/NeillHerbst) ([#11](https://github.com/jebentancour/ha-carlinko/issues/11)) |
| iCAUR 03T | South Africa (`saf`) | 2.2.2_050903G | On this firmware only Bluetooth works; the cloud link started working after a later T-box update. | [@brett4holding](https://github.com/brett4holding) ([#3](https://github.com/jebentancour/ha-carlinko/issues/3)) |

## Not supported

These cars use their own app and backend instead of CarLinko, so the integration can't log in.

| Model | Region | App | Reported by |
|---|---|---|---|
| Ebro S800 PHEV (Chery Tiggo 8) | Spain | EbroAuto | [@DavidJuanes](https://github.com/DavidJuanes) ([#1](https://github.com/jebentancour/ha-carlinko/issues/1)) |
| Exeed TXL | China | 星途汽车 / Hi星途 | [@ayongcomcn](https://github.com/ayongcomcn) ([#2](https://github.com/jebentancour/ha-carlinko/issues/2)) |
