"""Constants for the CarLinko integration."""

DOMAIN = "carlinko"

CONF_REGION = "region"
DEFAULT_REGION = "sam"

# CarLinko API regions (cqr-api-<region>.hzhjcl.com), in config-flow dropdown order.
REGIONS: tuple[str, ...] = ("sam", "sea", "ap", "emea", "me", "naf", "saf", "kaz", "uzb", "vn")
# How the entry was set up: with a CarLinko account, or offline (Bluetooth only, no account).
CONF_SETUP_MODE = "setup_mode"
SETUP_ACCOUNT = "account"
SETUP_OFFLINE = "offline"
# Offline setup: the T-box's advertised name and the model whose capabilities it uses.
CONF_BLE_NAME = "ble_name"
CONF_MODEL = "model"

CONF_VEHICLE_ID = "vehicle_id"
CONF_DEVICE_SN = "device_sn"
CONF_VEHICLE_MODEL = "vehicle_model"
CONF_VEHICLE_BRAND = "vehicle_brand"
CONF_VEHICLE_PLATE = "vehicle_plate"
CONF_VEHICLE_IMG_FRONT = "vehicle_img_front"
CONF_VEHICLE_IMG_SIDE = "vehicle_img_side"
CONF_VEHICLE_IMG_TOP = "vehicle_img_top"

CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 120
MIN_SCAN_INTERVAL = 30

# Per-vehicle data needed for BLE control and device discovery.
CONF_VIN = "vin"
CONF_USER_ID = "user_id"
CONF_BLE_ADDRESS = "ble_address"
# Raw vehicleControlConfig from /user/vehicle, stored so Bluetooth-only setups start without the cloud.
CONF_CONTROL_CONFIG = "control_config"

# 0x23 reply when the T-box is in app mode; any other reply ends the telemetry read there.
FW_LOCATION_APP_MODE = "230002"

# How long to wait for the car to answer a read (0x23 / 0x24 / 0x77) or an enrol, over BLE and cloud.
REPLY_TIMEOUT = 20

# How long to wait for the car to ack a control, over BLE and cloud alike. Some controls (e.g. the
# sunroof) only ack once the actuator stops.
CONTROL_ACK_TIMEOUT = 20

# Wait after a control before reading state back, so slow actuators (windows, sunroof) have finished.
POST_CONTROL_DELAY = 10

# Longest a cover shows as opening / closing without a reading that confirms it got there.
COVER_TRANSITION_TIMEOUT = 60

# Show the four windows as a single cover instead of one per window.
CONF_COMBINE_WINDOWS = "combine_windows"
DEFAULT_COMBINE_WINDOWS = False

# Read telemetry only: no control entities, and every control command is refused.
CONF_TELEMETRY_ONLY = "telemetry_only"
DEFAULT_TELEMETRY_ONLY = False

# How remote commands + telemetry are transported.
CONF_TRANSPORT_MODE = "transport_mode"
TRANSPORT_CLOUD = "cloud"  # cloud only
TRANSPORT_BLE_CLOUD = "ble_cloud"  # BLE in range, cloud when out of range
TRANSPORT_BLE = "ble"  # BLE only
TRANSPORT_MODES: tuple[str, ...] = (TRANSPORT_CLOUD, TRANSPORT_BLE_CLOUD, TRANSPORT_BLE)
DEFAULT_TRANSPORT_MODE = TRANSPORT_CLOUD

# Keep the cloud WebSocket open; needs a transport that uses the cloud.
CONF_WEBSOCKET = "websocket"
DEFAULT_WEBSOCKET = False

# Cloud response codes that mean the T-box has no cellular link (BLE may still reach it).
CODES_DEVICE_OFFLINE: frozenset[str] = frozenset({"50043", "50008"})

# The cloud delivered the payload but the car sent nothing back within the request's `timeOut`.
CODE_NO_REPLY = "50006"

# Request-signing key shared by every CarLinko account.
SIGN_KEY = b"mYj3fzMpn77bir66"

# Remote-control opcodes for `POST /user/vehicle/remoteControl`'s `data` field.
CMD_STOP_CHARGING = "742701"
CMD_FIND_CAR = "740400"
CMD_LOCK = "740100"
CMD_UNLOCK = "740200"
CMD_LIFTGATE_OPEN = "740300"
CMD_LIFTGATE_CLOSE = "740A00"
CMD_SUNROOF_CLOSE = "740F00"
CMD_SUNROOF_OPEN = "740F01"
CMD_SUNROOF_TILT = "740F02"
CMD_WINDOWS_CLOSE = "740500"
CMD_WINDOWS_OPEN = "740600"
CMD_WINDOWS_VENT = "740E00"
CMD_ENGINE_START = "740700"
CMD_ENGINE_STOP = "740800"
CMD_DEFOG_FRONT_ON = "741201"
CMD_DEFOG_FRONT_OFF = "741200"
# Roof sunshade and rear defog entities are created only when the car reports the
# sunroofSunshade / rearWindowDefog capability, so cars without them never get the entity.
CMD_ROOF_SUNSHADE_OPEN = "742801"
CMD_ROOF_SUNSHADE_CLOSE = "742800"
CMD_DEFOG_REAR_ON = "742901"
CMD_DEFOG_REAR_OFF = "742900"
CMD_WINDSHIELD_HEAT_ON = "742301"
CMD_WINDSHIELD_HEAT_OFF = "742300"
CMD_STEERING_WHEEL_HEAT_ON = "742401"
CMD_STEERING_WHEEL_HEAT_OFF = "742400"
CMD_AIR_PURIFIER_ON = "742501"
CMD_AIR_PURIFIER_OFF = "742500"
CMD_AC_LEVEL: dict[str, str] = {"low": "742600", "high": "742602"}

# Seat opcodes keyed by SEAT_LEVELS' values in blob.py. Left = driver, right = assistant.
CMD_SEAT_HEAT_LEFT: dict[str, str] = {"off": "741500", "low": "741501", "medium": "741502", "high": "741503"}
CMD_SEAT_HEAT_RIGHT: dict[str, str] = {"off": "741600", "low": "741601", "medium": "741602", "high": "741603"}
CMD_SEAT_VENT_LEFT: dict[str, str] = {"off": "741A00", "low": "741A01", "medium": "741A02", "high": "741A03"}
CMD_SEAT_VENT_RIGHT: dict[str, str] = {"off": "741B00", "low": "741B01", "medium": "741B02", "high": "741B03"}
CMD_SEAT_HEAT_REAR_LEFT: dict[str, str] = {"off": "741700", "low": "741701", "medium": "741702", "high": "741703"}
CMD_SEAT_HEAT_REAR_RIGHT: dict[str, str] = {"off": "741900", "low": "741901", "medium": "741902", "high": "741903"}
CMD_SEAT_VENT_REAR_LEFT: dict[str, str] = {"off": "741C00", "low": "741C01", "medium": "741C02", "high": "741C03"}
CMD_SEAT_VENT_REAR_RIGHT: dict[str, str] = {"off": "741E00", "low": "741E01", "medium": "741E02", "high": "741E03"}

CMD_QUICK_HEAT_ON = "741F01"
CMD_QUICK_HEAT_OFF = "741F00"
CMD_QUICK_COOL_ON = "742001"
CMD_QUICK_COOL_OFF = "742000"

# `7411` + 2-hex-digit temperature payload, see CarLinkoClient.set_ac_temperature().
CMD_AC_SET_TEMPERATURE_PREFIX = "7411"

CMD_AC_ON = "741001"
CMD_AC_OFF = "741000"

# Control-result byte of a `74 CMD SS code` reply (BLE ACK or cloud `data`): 0x00 = executed,
# 0x44 = userId not enrolled (the only two the integration acts on); any other non-zero value is a
# refusal with the reason below.
CONTROL_RESULT_OK = 0x00
CONTROL_RESULT_NOT_ENROLLED = 0x44

# User-enroll commands sent for one control, and the wait before trying again after a refused one.
ENROL_ATTEMPTS = 2
ENROL_RETRY_DELAY = 7

# Refusal reason per result byte, as the suffix of the `refused_<reason>` exception translation key.
# A code not listed here is reported through `refused_unknown` with its hex value.
CONTROL_RESULT_REASONS: dict[int, str] = {
    0x04: "not_supported",
    0x21: "door_open",
    0x22: "door_unlocked",
    0x23: "vehicle_on",
    0x25: "lock_vehicle_on",
    0x2A: "vehicle_moving",
    0x2B: "hood_open",
    0x35: "trunk_ajar",
    0x44: "not_enrolled",
    0x4D: "maintenance_mode",
    0x66: "control_system_error",
    0x75: "firmware_updating",
    0x91: "driver_seated",
    0x92: "ac_temperature_not_set",
    0x93: "not_remote_mode",
    0x94: "high_voltage_fault",
    0x95: "low_12v_battery",
    0x96: "key_inside",
    0x97: "trunk_open",
    0x98: "vin_mismatch",
    0x99: "tbox_auth_failed",
    0x9A: "not_in_park",
    0x9B: "hazard_lights_on",
    0x9C: "vehicle_fault",
    0x9D: "high_voltage_fault",
    0x9E: "low_state_of_charge",
    0x9F: "vehicle_unlocked",
    0xA0: "battery_abnormal",
    0xA1: "vehicle_fault",
    0xA2: "engine_not_off",
    0xA3: "remote_start_limit",
    0xA4: "remote_start_limit",
    0xA5: "vehicle_fault",
    0xA6: "low_oil_level",
    0xA7: "high_temperature",
    0xA8: "low_battery",
    0xA9: "not_in_park",
    0xAB: "not_charging",
    0xAC: "fast_charging_stop",
    0xB0: "child_presence",
}

# Response code for an expired/invalidated session token: log in again and retry.
CODE_TOKEN_EXPIRED = "9997"

USER_AGENT = "Dart/3.10 (dart:io)"
APP_VERSION = "1.14.0"
# Static part of the /user/login body; `timeZone` and `dateTime` both carry the IANA time zone.
APP_LOGIN_BODY = {
    "method": "PASSWORD",
    "appType": "APP",
    "osType": "ANDROID",
    "appName": "CarLinko",
    "appVersion": APP_VERSION,
    "osVersion": "13",
    "language": "en",
    "phoneBrand": "Google",
    "phoneModel": "Pixel 7 Pro",
    "md5": "",
    "verifyCode": "",
}

CONF_ADAPTIVE_POLLING = "adaptive_polling"
CONF_MIN_POLL_INTERVAL = "min_poll_interval"
CONF_MAX_POLL_INTERVAL = "max_poll_interval"
DEFAULT_MAX_POLL_INTERVAL = 300
POLL_INACTIVITY_GRACE = 300
POLL_BACKOFF_STAGE = 120
POLL_BACKOFF_MULTIPLIER = 2
POLL_CHARGING_MULTIPLIER = 2
