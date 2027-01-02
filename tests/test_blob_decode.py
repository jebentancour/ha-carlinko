"""Offline checks for blob decoding and capabilities parsing.

``blob.py`` does ``from .capabilities import ...``, so both are loaded under a synthetic
package (the real ``custom_components.carlinko`` package ``__init__`` pulls in Home Assistant)::

    python -m unittest discover tests
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
import unittest

_DIR = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "carlinko"
_PKG = "carlinko_offline"
if _PKG not in sys.modules:
    _pkg = types.ModuleType(_PKG)
    _pkg.__path__ = [str(_DIR)]
    sys.modules[_PKG] = _pkg


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{_PKG}.{name}", _DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{_PKG}.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


capabilities = _load("capabilities")
blob = _load("blob")
models = _load("models")

# A synthetic status blob (73 bytes).
STATUS = (
    "7700000000000000000000000514000000000027100000000000000050012c00000000000000000000000000"
    "d2d2d2d26464646400000000000000000000000000000000012c012c00"
)


class BlobDecode(unittest.TestCase):
    def setUp(self) -> None:
        self.d = blob.decode_blob(STATUS)

    def test_known_values(self):
        self.assertFalse(self.d["lock_unlocked"])
        self.assertEqual(self.d["battery_pct"], 80)
        self.assertEqual(self.d["odometer_km"], 10000)
        self.assertEqual(self.d["volt12"], 13.0)
        self.assertEqual(self.d["tyre_psi"], [41.8, 41.8, 41.8, 41.8])
        self.assertEqual(self.d["charging_connector"], "disconnected")
        self.assertEqual(self.d["wltp_range_km"], 300)

    def test_window_states(self):
        def with_windows(b8: int, b11: int = 0x7F) -> dict:
            raw = bytearray.fromhex(STATUS)
            raw[8], raw[11] = b8, b11
            return blob.decode_blob(raw.hex())

        d = with_windows(0b01_10_00_00)
        self.assertEqual(
            [d["window_front_left"], d["window_front_right"], d["window_rear_left"], d["window_rear_right"]],
            ["open", "vent", "closed", "closed"],
        )
        self.assertEqual(d["windows"], "open")
        self.assertEqual(with_windows(0x00)["windows"], "closed")
        self.assertEqual(with_windows(0xAA)["windows"], "vent")
        self.assertEqual(with_windows(0x55)["windows"], "open")

    def test_binary_window_formula(self):
        raw = bytearray.fromhex(STATUS)
        raw[8], raw[11] = 0b10_00_00_00, 0xFF
        d = blob.decode_blob(raw.hex())
        self.assertEqual(d["window_front_left"], "open")
        self.assertEqual(d["window_front_right"], "closed")
        self.assertEqual(d["windows"], "open")

    def test_short_blob_returns_empty(self):
        self.assertEqual(blob.decode_blob("7700"), {})

    def test_72_byte_blob_decodes_without_tail(self):
        d = blob.decode_blob(STATUS[:144])
        self.assertEqual(d["battery_pct"], 80)
        self.assertEqual(d["range_km"], 300)
        self.assertNotIn("sunshade_open", d)
        self.assertNotIn("rear_window_defog", d)

    def test_longer_blob_decodes_tail(self):
        d = blob.decode_blob(STATUS + "0101" + "00" * 8)
        self.assertTrue(d["sunshade_open"])
        self.assertTrue(d["rear_window_defog"])

    def test_tpms_scale_applies(self):
        cfg = capabilities.parse_vehicle_control_config({"appKpaFormula": "data * 2.0"})
        scaled = blob.decode_blob(STATUS, cfg)
        # psi = raw * tpms_scale * 0.145; the config scale must be threaded through.
        raw = bytes.fromhex(STATUS)[44]
        self.assertEqual(scaled["tyre_psi"][0], round(raw * 2.0 * 0.145, 1))
        self.assertNotEqual(scaled["tyre_psi"][0], self.d["tyre_psi"][0])

    def test_tire_temp_formula_applies(self):
        raw = bytes.fromhex(STATUS)[48]
        # Every tireTempFormula the template allows, plus a missing key (E5 default 0.65/40).
        cases = {
            "℃：data - 40": raw - 40,
            "℃：data * 0.65 - 40": int(raw * 0.65 - 40),
            "℃：data - 60": raw - 60,
        }
        for formula, expected in cases.items():
            cfg = capabilities.parse_vehicle_control_config({"tireTempFormula": formula})
            self.assertEqual(blob.decode_blob(STATUS, cfg)["tyre_temp_c"][0], expected, formula)
        # No formula: the factory scale/offset, same as the hardcoded value before this change.
        default = capabilities.parse_vehicle_control_config({})
        self.assertEqual(blob.decode_blob(STATUS, default)["tyre_temp_c"][0], int(raw * 0.65 - 40))


class TyreState(unittest.TestCase):
    TAIL = "0000" + "01020400" + "07" * 3

    def test_indirect_tpms_decodes_states(self):
        cfg = capabilities.parse_vehicle_control_config({"tirePressureType": 2})
        d = blob.decode_blob(STATUS + self.TAIL, cfg)
        self.assertEqual(d["tyre_state"], ["insufficient", "incompatible", "under_inflated", "normal"])

    def test_unknown_state_is_none(self):
        cfg = capabilities.parse_vehicle_control_config({"tirePressureType": 2})
        d = blob.decode_blob(STATUS + "0000" + "08000000" + "00" * 3, cfg)
        self.assertEqual(d["tyre_state"], [None, "normal", "normal", "normal"])

    def test_direct_tpms_ignores_states(self):
        d = blob.decode_blob(STATUS + self.TAIL)
        self.assertNotIn("tyre_state", d)

    def test_short_blob_has_no_states(self):
        cfg = capabilities.parse_vehicle_control_config({"tirePressureType": 2})
        self.assertNotIn("tyre_state", blob.decode_blob(STATUS, cfg))

    def test_tpms_type_defaults_to_direct(self):
        self.assertEqual(capabilities.parse_vehicle_control_config({}).tpms_type, capabilities.TPMS_DIRECT)
        self.assertEqual(capabilities.parse_vehicle_control_config({"tirePressureType": "x"}).tpms_type, capabilities.TPMS_DIRECT)
        cfg = capabilities.parse_vehicle_control_config({"tirePressureType": "2"})
        self.assertEqual(blob.decode_control_config(cfg)["tpms_type"], capabilities.TPMS_INDIRECT)


class AcLevel(unittest.TestCase):
    def _blob(self, ac_on: int, level: int) -> str:
        b = bytearray.fromhex(STATUS)
        b[23], b[67] = ac_on, level
        return b.hex()

    def test_level_while_ac_on(self):
        self.assertEqual(blob.decode_blob(self._blob(1, 0))["ac_level"], "low")
        self.assertEqual(blob.decode_blob(self._blob(1, 2))["ac_level"], "high")

    def test_no_level_while_ac_off_or_unknown(self):
        self.assertIsNone(blob.decode_blob(self._blob(0, 2))["ac_level"])
        self.assertIsNone(blob.decode_blob(self._blob(1, 5))["ac_level"])

    def test_capability_flag(self):
        cfg = capabilities.parse_vehicle_control_config({"A/C": {"HighLowGear": True}})
        self.assertTrue(blob.decode_control_config(cfg)["control_ac_high_low_gear"])


class Plausibility(unittest.TestCase):
    def test_real_blob_is_plausible(self):
        self.assertTrue(blob.is_plausible(blob.decode_blob(STATUS)))

    def test_impossible_values_rejected(self):
        self.assertFalse(blob.is_plausible({"odometer_km": 9_000_000}))
        self.assertFalse(blob.is_plausible({"battery_pct": 250}))
        self.assertTrue(blob.is_plausible({"odometer_km": 7340}))

    def test_zero_battery_and_12v_rejected(self):
        self.assertTrue(blob.is_plausible({"odometer_km": 0}))
        self.assertFalse(blob.is_plausible({"battery_pct": 0}))
        self.assertFalse(blob.is_plausible({"volt12": 0}))

    def test_zero_ranges_rejected(self):
        self.assertFalse(blob.is_plausible({"battery_range_km": 0}))
        self.assertFalse(blob.is_plausible({"wltp_range_km": 0}))
        self.assertTrue(blob.is_plausible({"battery_range_km": 351, "wltp_range_km": 360}))

    def test_waking_frame_rejected(self):
        # Pushed as the car woke up: battery and A/C fine, both ranges 0.
        waking = "77000000000000000000FF7F0529000000000029340001001602000054000016000000000000000000000000C9D0CFAC59595959000000900100000000000000000000000000000002000000000000"
        self.assertFalse(blob.is_plausible(blob.decode_blob(waking)))

    def test_ac_setpoint_outside_config_range_rejected(self):
        cfg = capabilities.parse_vehicle_control_config(
            {"A/C": {"SetTemperatureMin": 15, "SetTemperatureMax": 31, "TemperatureStepValue": 1}}
        )
        self.assertTrue(blob.is_plausible({"ac_temp_c": 15}, cfg))
        self.assertTrue(blob.is_plausible({"ac_temp_c": 31}, cfg))
        self.assertFalse(blob.is_plausible({"ac_temp_c": 32}, cfg))
        self.assertFalse(blob.is_plausible({"ac_temp_c": 0}, cfg))
        self.assertTrue(blob.is_plausible({"ac_temp_c": 32}))

    def test_ac_setpoint_half_degree_step(self):
        cfg = capabilities.parse_vehicle_control_config(
            {"A/C": {"SetTemperatureMin": 16, "SetTemperatureMax": 32, "TemperatureStepValue": 0.5}}
        )
        self.assertTrue(blob.is_plausible({"ac_temp_c": 45}, cfg))
        self.assertFalse(blob.is_plausible({"ac_temp_c": 66}, cfg))


class OdometerGate(unittest.TestCase):
    def test_increasing_odometer_accepted(self):
        self.assertEqual(blob.odometer_gate(80_000, None), (True, 80_000))
        self.assertEqual(blob.odometer_gate(10_005, 10_000, 120), (True, 10_005))

    def test_stale_odometer_held(self):
        self.assertEqual(blob.odometer_gate(9_990, 10_000, 120), (False, 10_000))

    def test_jump_limit_grows_with_time(self):
        # Two minutes after the last reading, a 4000 km jump is a corrupt frame.
        self.assertEqual(blob.odometer_gate(14_000, 10_000, 120), (False, 10_000))
        # Three weeks without readings: a long trip is accepted.
        self.assertEqual(blob.odometer_gate(16_000, 10_000, 21 * 86_400), (True, 16_000))

    def test_car_that_always_reports_zero(self):
        self.assertEqual(blob.odometer_gate(0, None), (True, None))
        self.assertEqual(blob.odometer_gate(0, None), (True, None))

    def test_partial_zero_frame_held_once_odometer_known(self):
        self.assertEqual(blob.odometer_gate(0, 10_000), (False, 10_000))

    def test_zero_frame_first_does_not_freeze_the_gate(self):
        accepted, last = blob.odometer_gate(0, None)
        self.assertTrue(accepted)
        self.assertEqual(blob.odometer_gate(10_000, last), (True, 10_000))


class FirmwareVersion(unittest.TestCase):
    def test_decodes_ascii_string(self):
        # 24 00 <ascii> 00
        reply = bytes.fromhex("2400") + b"1.2.3_000000A" + b"\x00"
        self.assertEqual(blob.parse_fw_version(reply), "1.2.3_000000A")

    def test_without_trailing_null(self):
        reply = bytes.fromhex("2400") + b"1.0.0"
        self.assertEqual(blob.parse_fw_version(reply), "1.0.0")

    def test_rejects_wrong_opcode_or_short(self):
        self.assertIsNone(blob.parse_fw_version(bytes.fromhex("230002")))  # fw-location, not version
        self.assertIsNone(blob.parse_fw_version(b"\x24"))  # too short
        self.assertIsNone(blob.parse_fw_version(None))
        self.assertIsNone(blob.parse_fw_version(bytes.fromhex("240000")))  # empty string


class Capabilities(unittest.TestCase):
    def test_flags_and_defaults(self):
        cfg = capabilities.parse_vehicle_control_config(
            {"Lock": 1, "Search": 1, "A/C": {"Switch": 1, "RapidHeat": 1}}
        )
        self.assertTrue(cfg.capabilities.lock)
        self.assertTrue(cfg.capabilities.find)
        self.assertTrue(cfg.capabilities.ac_switch)
        self.assertTrue(cfg.capabilities.ac_rapid_heat)
        self.assertFalse(cfg.capabilities.ac_rapid_cool)
        self.assertEqual(cfg.tpms_scale, capabilities.DEFAULT_TPMS_SCALE)

    def test_config_as_json_string(self):
        cfg = capabilities.parse_vehicle_control_config('{"Lock": 1}')
        self.assertTrue(cfg.capabilities.lock)

    def test_garbage_config_is_defaults(self):
        cfg = capabilities.parse_vehicle_control_config("not json")
        self.assertFalse(cfg.capabilities.lock)

    def test_trunk_type_selects_flag(self):
        def liftgate(raw):
            return capabilities.parse_vehicle_control_config(raw).capabilities.liftgate

        self.assertTrue(liftgate({"TrunkType": 1, "PowerLiftgate": True, "Trunk": False}))
        self.assertFalse(liftgate({"TrunkType": 1, "PowerLiftgate": False, "Trunk": True}))
        self.assertTrue(liftgate({"TrunkType": 0, "Trunk": True, "PowerLiftgate": False}))
        self.assertFalse(liftgate({"TrunkType": 0, "Trunk": False, "PowerLiftgate": True}))
        self.assertFalse(liftgate({"PowerLiftgate": True, "Trunk": True}))
        self.assertFalse(liftgate({"TrunkType": 99, "PowerLiftgate": True, "Trunk": True}))

    def test_decode_control_config_prefixes_flags(self):
        cfg = capabilities.parse_vehicle_control_config({"Lock": 1})
        flat = blob.decode_control_config(cfg)
        self.assertTrue(flat["control_lock"])
        self.assertIn("has_fuel_consumption", flat)
        self.assertFalse(flat["control_engine"])

    def test_tire_temp_formula_parsed_to_scale_and_offset(self):
        def so(formula):
            c = capabilities.parse_vehicle_control_config({"tireTempFormula": formula})
            return c.tire_temp_scale, c.tire_temp_offset

        self.assertEqual(so("℃：data * 0.65 - 40"), (0.65, 40.0))
        # No `* scale`: scale is 1, not the default.
        self.assertEqual(so("℃：data - 40"), (1.0, 40.0))
        self.assertEqual(so("℃：data - 60"), (1.0, 60.0))
        # Missing / unparseable: the E5's factory scale/offset.
        default = capabilities.parse_vehicle_control_config({})
        self.assertEqual(
            (default.tire_temp_scale, default.tire_temp_offset),
            (capabilities.DEFAULT_TIRE_TEMP_SCALE, capabilities.DEFAULT_TIRE_TEMP_OFFSET),
        )
        self.assertEqual(so("garbage"), (capabilities.DEFAULT_TIRE_TEMP_SCALE, capabilities.DEFAULT_TIRE_TEMP_OFFSET))


class Models(unittest.TestCase):
    def test_generic_has_electric_and_fuel_sensors_direct_tpms_and_no_controls(self):
        cfg = capabilities.parse_vehicle_control_config(models.GENERIC.control_config)
        self.assertEqual(cfg.tpms_type, capabilities.TPMS_DIRECT)
        self.assertEqual(cfg.tpms_scale, capabilities.DEFAULT_TPMS_SCALE)
        self.assertTrue(cfg.has_power_consumption)
        self.assertTrue(cfg.has_fuel_consumption)
        self.assertEqual(cfg.capabilities, capabilities.ControlCapabilities())

    def test_omoda_e5(self):
        cfg = capabilities.parse_vehicle_control_config(models.OMODA_E5.control_config)
        self.assertEqual(cfg.tpms_type, capabilities.TPMS_DIRECT)
        self.assertEqual(cfg.tpms_scale, 1.373)
        self.assertTrue(cfg.has_power_consumption)
        self.assertFalse(cfg.has_fuel_consumption)
        self.assertEqual((cfg.ac_temp_min, cfg.ac_temp_max, cfg.ac_temp_step), (15, 31, 1))
        self.assertTrue(cfg.capabilities.lock)
        self.assertTrue(cfg.capabilities.liftgate)
        self.assertTrue(cfg.capabilities.sunroof_tilt)
        self.assertFalse(cfg.capabilities.ac_rear_heater)

    def test_unknown_key_falls_back_to_generic(self):
        self.assertIs(models.get_model("nope"), models.GENERIC)
        self.assertIs(models.get_model(None), models.GENERIC)
        self.assertIs(models.get_model(models.DEFAULT_MODEL), models.GENERIC)

if __name__ == "__main__":
    unittest.main()
