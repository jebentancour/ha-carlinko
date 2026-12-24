"""Offline checks for log redaction (no Home Assistant or network).

    python -m unittest discover tests
"""
from __future__ import annotations

import importlib.util
import pathlib
import unittest

_PATH = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "carlinko" / "redact.py"
_spec = importlib.util.spec_from_file_location("carlinko_redact", _PATH)
assert _spec and _spec.loader
redact = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(redact)


class Redact(unittest.TestCase):
    def test_identifier_shapes(self):
        for secret in ("AA:BB:CC:DD:EE:FF", "AA_BB_CC_DD_EE_FF", "CHR1234ABCD", "LVVDB21B0RD012345", "a.b@example.com"):
            self.assertNotIn(secret, redact.redact_text(f"dev_{secret} failed" if "_" in secret else f"to {secret}: failed"))

    def test_telemetry_is_untouched(self):
        for text in ("77" + "00ff12" * 30, "230002", "控车失败", "6e400002-b5a3-f393-e0a9-e50e24dcca9e"):
            self.assertEqual(redact.redact_text(text), text)

    def test_nested_keys(self):
        shown = redact.redact_json({"data": [{"deviceSn": "S", "user_id": 7, "code": 1}]})
        self.assertEqual(shown, {"data": [{"deviceSn": redact.REDACTED, "user_id": redact.REDACTED, "code": 1}]})

    def test_traceback_keeps_the_error_and_hides_the_address(self):
        try:
            raise ValueError("no path to AA:BB:CC:DD:EE:FF")
        except ValueError as err:
            text = redact.redact_traceback(err)
        self.assertIn("ValueError: no path to", text)
        self.assertNotIn("AA:BB", text)


if __name__ == "__main__":
    unittest.main()
