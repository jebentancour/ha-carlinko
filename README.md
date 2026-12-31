# ha-carlinko

A native Home Assistant integration for cars connected to the **CarLinko** cloud — the
connected-car service behind the Jaecoo, Omoda and Chery apps (Jaecoo J5 EV, Omoda E5 and
other Chery-group vehicles). See the [compatibility list](COMPATIBILITY.md) for the cars
owners have tried.

It brings your car into Home Assistant as a single device with live telemetry (battery,
range, charging, doors, windows, tyres…) and remote controls (lock, A/C, windows, sunroof,
seat heating…), so you can build dashboards, get notifications and automate your car
alongside the rest of your home.
See [Dashboards and automations](#dashboards-and-automations) for ready-made cards and ideas.

[![Open your Home Assistant instance and open this repository in the Marketplace (HACS).](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=jebentancour&repository=ha-carlinko&category=integration)

## Features

- **UI setup** — no YAML. Log in with your CarLinko account, pick your region, and the car
  is detected automatically. Or set it up without an account, for Bluetooth telemetry only.
- **Adapts to your car** — the integration reads your vehicle's capabilities from CarLinko
  and only creates the entities your model actually supports. A BEV won't get fuel sensors;
  a car without a sunroof won't get a sunroof cover.
- **Telemetry**
  - Battery level, electric range, WLTP range, total range, odometer, speed, 12V battery
  - Charging status, connector type (AC / DC), charging power, time remaining
  - Power, regen power and energy consumption
  - Fuel level, fuel consumption and engine RPM (on cars with an engine)
  - Doors, ignition, A/C compressor
  - Tyre pressure and temperature for each wheel; on cars with indirect TPMS, a per-wheel
    tyre status (normal / insufficient / incompatible / under-inflated) and a tyre warning
  - Online / offline status of the car's connectivity module, and its firmware version
  - Vehicle photos (front, side, top) from your CarLinko account
  - Data source (Cloud / WebSocket / Bluetooth) when Bluetooth or the WebSocket is enabled,
    and an "at home" presence sensor when Bluetooth is enabled
  - Time of the last reading, to tell fresh values from ones held while the car is unreachable
- **Remote controls**
  - Lock / unlock
  - Liftgate open / close
  - Sunroof open / close / tilt
  - Roof sunshade open / close
  - Windows open / close / vent
  - A/C on / off, target temperature, Quick Heat and Quick Cool, Low / High level (on cars that offer it)
  - Seat heating and ventilation (front and rear, off / low / medium / high)
  - Front and rear defroster
  - Windshield heating, steering wheel heating and air purifier
  - Find Vehicle (horn and lights) and Stop Charging
  - Remote engine start / stop (on cars that offer it)
- **Local Bluetooth (optional)** — when the car is in range of a Home Assistant Bluetooth
  adapter, commands and telemetry can go directly to the car over BLE: either alongside the
  cloud (Bluetooth in range, cloud when out of range) or Bluetooth-only for when the cloud
  account isn't available. See [Bluetooth](#bluetooth-local-control--telemetry).
- **Live updates (optional)** — the CarLinko WebSocket pushes each change while the car is
  awake, so doors, lock, speed and the rest update within seconds instead of at the next poll.
  See [WebSocket](#websocket-live-updates).
- **Clear feedback** — when the car refuses a command, Home Assistant tells you why (a door
  is open, the vehicle is on…).
- **Translations** — English and Spanish, including entity names and error messages.

## Dashboards and automations

### Dashboard cards

[ha-carlinko-cards](https://github.com/NeillHerbst/ha-carlinko-cards) by
[@NeillHerbst](https://github.com/NeillHerbst) is a community collection of dashboard cards that
work with this integration, including trip estimates.

### Automation ideas

- Notify when charging completes or is interrupted (`Charging Status`).
- Alert if the car is left unlocked or with a window open at night.
- Pre-condition the cabin with the A/C before your morning commute.
- Stop charging automatically when the battery reaches a target level.
- Feed the charging power into the Energy dashboard.

## Requirements

- Home Assistant 2024.1 or newer (on 2026.11+ the Marketplace, formerly HACS, is built in)
- A CarLinko account with your car paired to it (not needed for the
  [setup without an account](#without-an-account))
- Your car's connectivity module online (the same requirement as the official app)

## Installation

### Marketplace / HACS (recommended)

Starting with Home Assistant **2026.11**, HACS is built into Home Assistant as the
**Marketplace** (**Settings → Marketplace**). On earlier versions, install HACS first and
use it the same way — the steps below only differ in where you find the menu.

1. Click the button above, or add this repository by hand:
   - **Home Assistant 2026.11+:** go to **Settings → Marketplace → Add from link** (top
     right), enter `jebentancour/ha-carlinko`, and select **Add**. Choose type
     **Integration** if asked.
   - **HACS (older versions):** open the HACS menu → **Custom repositories**, add
     `https://github.com/jebentancour/ha-carlinko` with category **Integration**.
2. Open the **CarLinko** entry and select **Install**.
3. Restart Home Assistant.

### Manual

1. Copy `custom_components/carlinko/` into the `custom_components/` folder of your Home
   Assistant configuration directory.
2. Restart Home Assistant.

## Setup

1. Go to **Settings → Devices & services → Add integration**, search for **CarLinko** and
   choose **With a CarLinko account**.
2. Enter your CarLinko email and password, and choose the **region** your account was
   created in (e.g. South America, Europe/Middle East/Africa, Southeast Asia…).
3. If your account has more than one car, pick the one to add. Repeat the flow to add more
   cars.

> **Tip: use a second account.** CarLinko allows only one active session per account, so
> logging in from Home Assistant can sign you out of the official app. Share the car with a
> second CarLinko account from the official app and use that one in Home Assistant.

If you see *"No CarLinko account with that email in this region"*, your account lives in a
different region — try another one from the list.

### Without an account

Choose **Without an account** to read the car over Bluetooth with no CarLinko account and no
cloud. The car must be in range of a Home Assistant Bluetooth adapter.

1. Enter the car's Bluetooth name — `CHR` followed by the last 8 characters of the T-box
   serial number — or just those 8 characters. Leave it empty to pick from the cars Home
   Assistant currently sees over Bluetooth.
2. Pick the model. The model sets the car's features (powertrain, tyre-pressure sensors) that
   the account would otherwise provide; choose **Generic** if yours isn't listed. See the
   [available models](OFFLINE_MODELS.md), and open an issue or pull request to add yours.

Without an account there is no VIN or user to authorize commands, so the car can't be
controlled and the cloud isn't used: the entry is fixed to **Bluetooth only** and
**Telemetry only**, and only the poll interval and window layout can be changed. Vehicle
photos aren't available.

## Options

**Settings → Devices & services → CarLinko → Configure**

- **Poll interval** — how often the car's status is refreshed. Default 120 s, minimum 30 s.
  CarLinko doesn't publish a rate limit, so keep it reasonable.
- **Adaptive polling** — off by default. When enabled, set a minimum (default 30 s)
  and maximum (default 300 s). The minimum must be at least 30 s, and the maximum
  must be at least the minimum. Equal values keep the scheduled interval constant.
  Turning adaptive polling off restores the saved **Poll interval**.
  Ignition or movement selects the minimum, and active charging selects twice the
  minimum up to the maximum. After activity ends, the minimum continues for five
  minutes, then the interval doubles every two minutes up to the maximum as telemetry
  arrives. The first valid reading selects the interval
  immediately, including the maximum for an already parked car. Until that reading
  arrives, retries start at the minimum. Missing, rejected or stale poll responses
  keep the current interval on the first failure, then double it up to the maximum.
  Accepted WebSocket changes such as unlocking can restart the five-minute grace
  period. Rejected pushes leave the retry count alone. Longer parked intervals
  reduce T-box wake-ups and may delay detection of new activity until the next poll.
  Adaptive polling works with all transports, including account-free Bluetooth, and
  can be used alongside the independently enabled WebSocket option.
- **Transport** — how commands and telemetry travel:
  - **Cloud only** (default) — always use the CarLinko cloud.
  - **Bluetooth and cloud** — use Bluetooth when the car is in range of a Home Assistant
    Bluetooth adapter, and fall back to the cloud when the car is out of range.
  - **Bluetooth only** — use only Bluetooth, never the cloud (for when the cloud account isn't
    available). Commands and telemetry need the car in BLE range.
- **Telemetry only** — read the car's data without controlling it: no control entities are
  created and every command is refused.
  Window state then comes from read-only sensors: one per window, or a single Windows
  sensor (open when any window is open) with *Combine windows into one entity*.
- **WebSocket** — receive the car's changes as they happen (off by default). Needs the
  *Cloud only* or *Bluetooth and cloud* transport. See [WebSocket](#websocket-live-updates),
  including its security warning.

## Bluetooth (local control & telemetry)

When the car is near a Home Assistant Bluetooth adapter, the integration can talk to the car's
T-box directly over Bluetooth Low Energy. This is handy when the cloud link is unreliable or
absent.

- **Enable it** in **Configure → Transport** (see above). No extra setup: the car is found by
  its advertised name, and the details needed for local control are fetched automatically.
- **Commands** use BLE when the car is in range; in *Bluetooth and cloud* they fall back to the
  cloud when it isn't, while *Bluetooth only* has no cloud fallback. If the car seems in range but
  doesn't connect within 15 seconds, the command goes over the cloud, and so do the commands of
  the next minute. Queued controls take priority over telemetry once the current BLE
  session finishes. In *Bluetooth and cloud*, a command that waits five seconds for
  the session goes over HTTPS without starting the one-minute pause. *Bluetooth only*
  waits its turn and keeps the 45-second connection budget.
- **Telemetry** works the same way: in *Bluetooth and cloud* each poll reads over BLE first and
  asks the cloud only when BLE can't answer, so the car is never queried twice. The sensors never
  jump backwards.
- **Offline:** the vehicle configuration is read from the cloud at each start and a copy is
  saved. If the cloud can't be reached, the saved copy is used, so *Bluetooth only* keeps
  working offline.
  Because the odometer only ever increases, it's used as a simple freshness clock — a reading
  is accepted only if its odometer is at least the last one seen. So a stale cloud reply (for
  example after you drive out of Bluetooth range) is ignored instead of snapping the battery
  and other sensors back to an old value.
- **At Home** tracks proximity to Home Assistant's Bluetooth adapters and proxies.
  The integration listens for connectable advertisements and checks Home Assistant's
  local advertisement cache every 15 seconds, including while waiting to discover the
  address. It uses the original observation time. These checks make no vehicle requests.
  *Data Source* and *Last Reading* reflect telemetry only.
- **Arrival and departure:** a return from Away requests a telemetry refresh. Returns
  within 60 seconds of the previous arrival request are deferred while the car stays
  home. After 60 seconds or three learned advertisement intervals (whichever is longer)
  without evidence of proximity, the sensor switches to Away. In *Bluetooth and cloud*
  this requests one direct HTTPS read so a departure can be detected between scheduled
  polls. *Bluetooth only* stays local. *Cloud only* has no presence monitor.
- **Reception gaps:** a successful BLE read or acknowledged command renews presence.
  An established session can delay expiry by up to 30 seconds beyond the usual timeout.
  A quiet registered proxy keeps an Away vehicle Away. If all connectable scanners
  disconnect, presence becomes unavailable. After recovery a fresh
  advertisement restores Home, or a full observation window leads to Away without a
  departure read. Older Home Assistant versions expose only registered scanner counts,
  so some outages can go undetected.
- **Limitations:** a sleeping vehicle can stop advertising while parked at home.
  Intermittent reception can also produce a departure read. An advertisement does
  not guarantee that a connection will succeed.
- **Requirements:** a working Bluetooth adapter or ESPHome Bluetooth proxy within range of
  where the car is parked, and the Home Assistant **Bluetooth** integration set up.

## WebSocket (live updates)

> **Warning:** in testing, the WebSocket CarLinko exposes is plain text, without encryption, and
> your account's session token is sent over it. It can expose your credentials to anyone on the
> network path. Turn it on at your own risk.

With **Configure → WebSocket** on, the integration keeps a connection open to the CarLinko
cloud WebSocket. While the car is awake it pushes every change — unlocking, a door opening,
the ignition, speed, odometer, tyres — every couple of seconds, and the entities update right
away instead of waiting for the next poll. Short events that fall between two polls, like
unlocking the car for a minute, are no longer missed.

- **Same checks as a poll:** each push must have a valid status shape, plausible values and an
  odometer at least the last one seen. The frame the car sends while waking up (ranges at 0)
  is dropped.
- **Polling continues:** the car pushes nothing while it sleeps, so polls keep the parked state
  fresh. Each accepted push restarts the poll timer, so there are few polls while driving.
- **Entities:** *Data Source* shows *WebSocket* when the state came from the WebSocket. The
  *WebSocket* diagnostic sensor shows the connection status, and *Cellular Signal* the signal of
  the car's connectivity module. Turning the option off removes them.

## Using the controls

- After each command the integration refreshes the car's status, so entity states catch up
  within a few seconds. If the car refuses a command, you get an error with the reason.
- **Windows:** the car only supports opening, closing or venting all windows at once. There's
  one entity per window so each can show its own state, but controlling any of them moves
  all four. The *Combine windows into one entity* option replaces them with a single Windows
  cover (closed only when all four are closed, open when any is open, vented otherwise) plus a
  read-only sensor per window.
- **Vent and tilt:** windows and sunroof report position 0 when closed, 10 when vented or
  tilted, and 100 when open. Setting a position from 1 to 50 vents (or tilts), above 50 opens.
- **Opening and closing:** the liftgate, sunroof, roof sunshade and windows show `opening` or
  `closing` only for commands sent from Home Assistant, because the car doesn't report movement.
  With the physical buttons they go straight from one state to the other, as before. The movement
  ends when a reading shows the requested position. After 60 seconds without one, the cover
  returns to its last known state and the car is read again.

  > **Check your automations:** a state trigger with `from: closed` and `to: open` may stop firing,
  > because the cover now goes through `opening`. Use `from: [closed, opening]`, and
  > `from: [open, closing]` for `to: closed`.
- **A/C:** the `climate` entity offers *Off*, *Auto*, and — where the car supports them —
  *Heat* and *Cool*, which trigger Quick Heat and Quick Cool. Target temperature follows the
  range and step size of your model.
- When the car goes offline (e.g. parked without signal), entities keep their last known
  values instead of becoming unavailable.

## Known limitations

- Without the WebSocket, the car is read once per poll interval, whether over the cloud or
  Bluetooth, so a drive is recorded as one data point per interval rather than a continuous
  stream. The WebSocket fixes this, with the security trade-off described above.
- Bluetooth needs the car in range of a Home Assistant Bluetooth adapter or proxy, and the car
  accepts a single BLE client at a time — if the official app is connected, Home Assistant waits.
- There's no per-window control (see above).
- The *Charging* binary sensor shows that the cable is plugged in, so it stays on after charging
  stops or completes. To know whether the car is charging, use *Charging Status* or the charging
  power.
- Only one active session per CarLinko account (see the setup tip).

## Security & privacy

Your credentials are stored only in Home Assistant's own config entry storage and are sent
only to CarLinko's servers over HTTPS — exactly like the official app. The one exception is the
optional [WebSocket](#websocket-live-updates), which CarLinko serves without encryption: it
sends the session token in plain text, and it is off by default. There is no third-party
backend, no analytics and no telemetry sent anywhere else. Use this integration only with your
own account and car.

## Debug logging

**Enable debug logging** on the integration's page logs what the integration does plus every message
it exchanges, one line each, whatever the channel. Bluetooth, API and WebSocket messages come from
the logger `custom_components.carlinko.traffic`:

```
#ble3 CONNECT  car=**REDACTED**
#ble3 HA->CAR  n=7 77
#ble3 CAR->HA  n=79 7700000000…
#ble3 DISCONNECT  up_bytes=7 down_bytes=79
#api8 HA->CLOUD  n=93 POST /user/vehicle/remoteControl data=77
#api8 CLOUD->HA  n=231 200 code=0000 msg=成功 data=7700000000…
#ws1 CLOUD->HA  n=213 {"action": 6, "code": "0000", "data": "7700000000…", "msg": "来新消息了"}
```

`n` is the size in bytes, and the number after the channel identifies the connection (Bluetooth,
WebSocket) or the request (API). Identifiers are hidden, so these logs can be attached to an issue.

To see the messages complete — raw Bluetooth bytes with header and CRC, full request and response
bodies — set that logger itself to debug:

```yaml
logger:
  logs:
    custom_components.carlinko: debug
    custom_components.carlinko.traffic: debug
```

> **Warning:** complete messages include your email, the VIN, serial number, user ID and SIM
> identifiers, and controls whose encryption can be undone. Only the password and the session token
> stay hidden. Don't share those logs.

## AI disclaimer

This integration was written largely with the help of AI coding tools, under my supervision
and with testing on my own car. Every feature my car supports is checked against it before
it ships; the rest follow the same patterns but rely on owners of other models to confirm
them. CarLinko cars come in many models and regions, and I can only test the ones I have
access to.

The [compatibility list](COMPATIBILITY.md) collects the cars owners have tried, with their
region, firmware and quirks. If something doesn't work as expected on your car — or works
great — please add it: [open an issue](https://github.com/jebentancour/ha-carlinko/issues) or
send a pull request with a new row. Feedback from other owners is what makes the integration
better for everyone.

## Credits

Developed alongside
[j5-ev-dashboard](https://github.com/GodrezJr2/j5-ev-dashboard), a standalone dashboard for
the same cars.

This is an unofficial hobby project, not affiliated with CarLinko, Chery, Jaecoo or Omoda,
and comes with no warranty — see [LICENSE](LICENSE).
