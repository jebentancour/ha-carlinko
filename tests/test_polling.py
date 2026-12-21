"""Offline checks for the adaptive polling policy."""
from __future__ import annotations

import importlib
import pathlib
import sys
import types
import unittest

_PACKAGE = "carlinko_offline"
if _PACKAGE not in sys.modules:
    package = types.ModuleType(_PACKAGE)
    package.__path__ = [
        str(pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "carlinko")
    ]
    sys.modules[_PACKAGE] = package

AdaptivePolling = importlib.import_module(f"{_PACKAGE}.polling").AdaptivePolling

PARKED = {
    "ignition_on": False,
    "speed_kmh": 0,
    "charging_status": "idle",
    "charging_connector": "disconnected",
    "lock_unlocked": False,
    "source": "ble",
}


class TestAdaptivePolling(unittest.TestCase):
    def setUp(self):
        self.policy = AdaptivePolling(30, 300)

    def read(self, now, **fields):
        return self.policy.accepted({**PARKED, **fields}, now)

    def test_startup_and_independent_entries(self):
        self.assertEqual(self.read(0), 300)
        for fields, expected in (
            ({"ignition_on": True}, 30),
            ({"speed_kmh": 12}, 30),
            ({"charging_status": "hot_charging"}, 60),
        ):
            fresh = AdaptivePolling(30, 300)
            self.assertEqual(fresh.accepted({**PARKED, **fields}, 0), expected)
        self.assertEqual(self.policy.interval, 300)

    def test_ignition_and_backoff_boundaries(self):
        self.assertEqual(self.read(0, ignition_on=True), 30)
        self.assertEqual(self.read(600, ignition_on=True), 30)
        for elapsed, expected in (
            (0, 30), (299, 30), (300, 60), (301, 60), (419, 60), (420, 120),
            (540, 240), (660, 300), (10**10, 300),
        ):
            with self.subTest(elapsed=elapsed):
                self.assertEqual(self.read(601 + elapsed), expected)
        self.assertEqual(self.read(10**11, speed_kmh=1), 30)

    def test_charging_end_while_connected(self):
        for end in ("complete", "idle"):
            with self.subTest(end=end):
                self.assertEqual(self.read(0, charging_status="charging"), 60)
                self.assertEqual(self.read(1, charging_status=end, charging_connector="connected"), 30)
                self.assertEqual(self.read(301, charging_status=end, charging_connector="connected"), 60)

    def test_meaningful_changes_and_missing_fields(self):
        self.assertEqual(self.read(0), 300)
        self.assertEqual(self.read(10, soc=45, voltage_12v=14), 300)
        self.assertEqual(self.read(20, lock_unlocked=True), 30)
        self.assertEqual(self.read(320, lock_unlocked=True), 60)
        self.assertEqual(self.read(330, lock_unlocked=None), 60)
        self.assertEqual(self.read(340, lock_unlocked=True), 60)
        self.assertEqual(self.read(350, source="cloud", lock_unlocked=False), 60)
        self.assertEqual(self.read(360, source="cloud", lock_unlocked=True), 30)

    def test_push_activity_and_confirmation(self):
        for key, before, after in (
            ("lock_unlocked", False, True),
            ("door_front_left", False, True),
            ("window_rear_right", "closed", "open"),
            ("charging_connector", "disconnected", "connected"),
            ("ac_on", False, True),
        ):
            with self.subTest(key=key):
                self.policy = AdaptivePolling(30, 300)
                self.assertEqual(self.read(0, source="cloud", **{key: before}), 300)
                self.policy.accepted({"source": "websocket", key: None}, 1)
                push = {"source": "websocket", key: after}
                self.assertEqual(self.policy.accepted(push, 10), 30)
                self.assertEqual(self.read(60, source="cloud", **{key: after}), 30)
                self.assertEqual(self.policy.accepted(push, 200), 30)
                self.assertEqual(self.policy.accepted(push, 310), 60)

    def test_partial_transport_switch_keeps_field_provenance(self):
        self.assertEqual(self.read(0, source="ble", ac_on=True), 300)
        self.assertEqual(self.read(1, source="cloud"), 300)
        self.assertEqual(self.read(2, source="cloud", ac_on=False), 300)
        self.assertEqual(self.read(3, source="ble", ac_on=True), 300)

    def test_failure_and_recovery(self):
        self.assertEqual(self.read(0, ignition_on=True), 30)
        self.assertEqual([self.policy.failed() for _ in range(6)], [30, 60, 120, 240, 300, 300])
        self.assertEqual(self.read(1000, ignition_on=True), 30)
        self.assertEqual(self.policy.failures, 0)
        self.assertEqual(self.read(1001), 30)

    def test_custom_bounds_and_unknown_startup(self):
        self.policy = AdaptivePolling(45, 80)
        self.assertEqual(self.policy.accepted({}, 0), 45)
        self.assertEqual(self.policy.mode, "communication_failure")
        self.assertEqual(self.policy.failed(), 80)
        self.assertEqual(self.read(1, charging_status="charging"), 80)
        self.assertEqual(self.read(2), 45)
        self.assertEqual(self.read(302), 80)
        self.policy = AdaptivePolling(45, 45)
        self.assertEqual(self.policy.interval, 45)
        self.assertEqual([self.policy.failed() for _ in range(3)], [45, 45, 45])
        self.assertEqual(self.read(0, ignition_on=True), 45)
        self.assertEqual(self.read(1), 45)
        self.assertEqual(self.policy.failed(), 45)
