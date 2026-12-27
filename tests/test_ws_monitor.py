"""Offline checks for the WebSocket monitor's frame handling (no Home Assistant, aiohttp or network).

    python -m unittest discover tests
"""
from __future__ import annotations

import importlib.util
import json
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
sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))


def _load(name: str):
    if f"{_PKG}.{name}" in sys.modules:
        return sys.modules[f"{_PKG}.{name}"]
    spec = importlib.util.spec_from_file_location(f"{_PKG}.{name}", _DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{_PKG}.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


_load("const")
_load("cloud")
ws_monitor = _load("ws_monitor")
traffic = sys.modules[f"{_PKG}.traffic"]

BLOB = "77000000000000000000ff7f0514000000000029990001001602000049012f16"


def _status(msg: str, data: str = BLOB) -> str:
    return json.dumps({"action": 6, "code": "0000", "data": data, "msg": msg}, ensure_ascii=False)


class StatusFrames(unittest.TestCase):
    def setUp(self):
        self.received: list[str] = []
        self.monitor = ws_monitor.WebSocketMonitor(None, "sam", "1", "SN", on_status=self.received.append)

    def test_push_is_handed_on(self):
        self.monitor._frame(_status(ws_monitor.MSG_PUSH))
        self.assertEqual(self.received, [BLOB])

    def test_reply_to_our_request_is_not_handed_on(self):
        self.monitor._frame(_status(ws_monitor.MSG_REPLY))
        self.assertEqual(self.received, [])

    def test_failing_handler_does_not_raise(self):
        def boom(_blob: str) -> None:
            raise ValueError("bad frame")

        monitor = ws_monitor.WebSocketMonitor(None, "sam", "1", "SN", on_status=boom)
        with self.assertLogs(ws_monitor._LOGGER, "WARNING"):
            monitor._frame(_status(ws_monitor.MSG_PUSH))

    def test_keepalive_reply_sets_cellular_signal(self):
        self.monitor._frame(json.dumps({"action": 0, "code": "0000", "data": 28}))
        self.assertEqual(self.monitor.cellular_signal, 28)
        self.assertEqual(self.received, [])


class FrameLog(unittest.TestCase):
    def test_identifiers_are_hidden_and_the_blob_kept(self):
        monitor = ws_monitor.WebSocketMonitor(None, "sam", "987654321", "LONGSERIAL1", on_status=lambda _blob: None)
        frame = {"action": 9, "data": {"sn": "x1", "vehicleId": 5, "note": "LONGSERIAL1", "raw": f"LONGSERIAL1__{BLOB}"}}
        with self.assertLogs(ws_monitor._LOGGER.parent, "DEBUG") as logs:
            monitor._frame(json.dumps(frame))
            monitor._frame("hello LONGSERIAL1 987654321")
            monitor._frame(_status(ws_monitor.MSG_PUSH))
        text = "\n".join(logs.output)
        for secret in ("LONGSERIAL1", "987654321", "x1", '"vehicleId": 5'):
            self.assertNotIn(secret, text)
        self.assertEqual(text.count(BLOB), 2)


if __name__ == "__main__":
    unittest.main()
