"""Offline checks for the BLE/cloud response-shape validation.

No Home Assistant, bleak or network. ``ble.py`` has no top-level HA/bleak/crypto imports, so it is
loaded straight from its file to avoid the package ``__init__`` (which pulls in Home Assistant)::

    python -m unittest discover tests
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import types
import unittest

# ble.py does `from .const import ...`, so load both under a synthetic package (the real
# custom_components.carlinko package __init__ pulls in Home Assistant).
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


const = _load("const")
ble = _load("ble")

# A synthetic status blob (73 bytes, parked and locked).
STATUS = (
    "7700000000000000000000000514000000000027100000000000000050012c00000000000000000000000000"
    "d2d2d2d26464646400000000000000000000000000000000012c012c00"
)
STATUS_BYTES = bytes.fromhex(STATUS)


def _reply(body: bytes, *, good_crc: bool = True) -> bytes:
    """Wrap a body as the car does (aa55 header). ``good_crc=False`` corrupts the trailing CRC."""
    buf = bytearray(ble.frame(body, header=b"\xaa\x55"))
    if not good_crc:
        buf[-1] ^= 0xFF
    return bytes(buf)


class _FakeClient:
    """Stands in for a bleak client: a write triggers the queued notification stream."""

    def __init__(self) -> None:
        self.session: ble._Session | None = None
        self.feed: bytes = b""

    async def start_notify(self, _char, _cb) -> None:
        pass

    async def write_gatt_char(self, _char, _data, response: bool = False) -> None:
        if self.feed and self.session is not None:
            stream, self.feed = self.feed, b""
            self.session._on_notify(None, bytearray(stream))


def _session_with(feed: bytes) -> tuple[ble._Session, _FakeClient]:
    client = _FakeClient()
    session = ble._Session(client)
    client.session = session
    client.feed = feed
    return session, client


class StatusShape(unittest.TestCase):
    def test_real_blob_lengths_accepted(self):
        self.assertTrue(ble.is_status_body(STATUS_BYTES))
        self.assertEqual(len(STATUS_BYTES), 73)
        self.assertTrue(ble.is_status_body(b"\x77\x00" + bytes(70)))  # 72-byte Chery Q EV blob
        self.assertTrue(ble.is_status_body(b"\x77\x00" + bytes(77)))  # 79-byte tail variant
        self.assertTrue(ble.is_status_body(b"\x77\x00" + bytes(80)))  # longer, unknown tail

    def test_log_frame_rejected(self):
        # 77 02 <ascii> debug log — right first byte, wrong second byte.
        self.assertFalse(ble.is_status_body(b"\x77\x02debug text"))

    def test_short_and_wrong_length_rejected(self):
        self.assertFalse(ble.is_status_body(b"\x77\x00" + bytes(25)))  # ~27-byte partial
        self.assertFalse(ble.is_status_body(b"\x77\x00" + bytes(69)))  # 71 bytes, one short

    def test_crc_gate(self):
        self.assertTrue(ble.is_status_blob(STATUS_BYTES, True))
        self.assertFalse(ble.is_status_blob(STATUS_BYTES, False))


class ControlAndEnrolShape(unittest.TestCase):
    def test_control_ack(self):
        self.assertTrue(ble.is_control_ack(bytes.fromhex("74040000"), True))
        self.assertFalse(ble.is_control_ack(bytes.fromhex("74040000"), False))  # bad CRC
        self.assertFalse(ble.is_control_ack(bytes.fromhex("740400"), True))  # too short
        self.assertFalse(ble.is_control_ack(b"\x74" + bytes(26), True))  # 27-byte frame

    def test_enrol_ack(self):
        self.assertTrue(ble.is_enrol_ack(bytes.fromhex("780100"), True))
        self.assertFalse(ble.is_enrol_ack(bytes.fromhex("780100"), False))  # bad CRC
        self.assertFalse(ble.is_enrol_ack(bytes.fromhex("7801"), True))  # too short
        self.assertTrue(ble.is_enrol_ack(bytes.fromhex("780101000000"), True))

    def test_enrol_accepted(self):
        for reply in ("780100", "780100000000"):
            self.assertTrue(ble.enrol_accepted(bytes.fromhex(reply)), reply)
        for reply in ("780101", "780101000000", "7801", ""):
            self.assertFalse(ble.enrol_accepted(bytes.fromhex(reply)), reply)

    def test_query_reply(self):
        self.assertTrue(ble.is_query_reply(0x24, bytes.fromhex("2401"), True))
        self.assertFalse(ble.is_query_reply(0x24, bytes.fromhex("2401"), False))  # bad CRC
        self.assertFalse(ble.is_query_reply(0x24, bytes.fromhex("24"), True))  # opcode only


class ReadStatusStream(unittest.TestCase):
    def test_only_the_real_blob_is_accepted(self):
        # A log frame, a 27-byte partial that also starts 0x77, then the real blob — in that order.
        log = _reply(b"\x77\x02OK status log line")
        partial = _reply(b"\x77\x00" + bytes(25))
        real = _reply(STATUS_BYTES)
        session, _client = _session_with(log + partial + real)
        body = asyncio.run(session.read_status(timeout=1.0))
        self.assertEqual(body, STATUS_BYTES)

    def test_no_real_blob_times_out(self):
        session, _client = _session_with(_reply(b"\x77\x02just a log"))
        with self.assertRaises(ble.CarLinkoBleUnavailable):
            asyncio.run(session.read_status(timeout=0.3))


class SendControlStream(unittest.TestCase):
    def test_good_ack_returns_result_code(self):
        session, _client = _session_with(_reply(bytes.fromhex("74040000")))
        code, status = asyncio.run(session.send_control(bytes.fromhex("66" + "00" * 24), timeout=1.0))
        self.assertEqual((code, status), (0x00, None))

    def test_status_pushed_with_ack_is_captured(self):
        # The car volunteers a 0x77 status in the same burst as the 0x74 ack: capture both.
        session, _client = _session_with(_reply(STATUS_BYTES) + _reply(bytes.fromhex("74020000")))
        code, status = asyncio.run(session.send_control(bytes.fromhex("66" + "00" * 24), timeout=1.0))
        self.assertEqual((code, status), (0x00, STATUS_BYTES))

    def test_bad_crc_74_frame_not_taken_as_ack(self):
        # A 74-prefixed frame with a corrupt CRC must not be mistaken for the control ACK.
        session, _client = _session_with(_reply(bytes.fromhex("74040000"), good_crc=False))
        with self.assertRaises(ble.CarLinkoBleUnavailable):
            asyncio.run(session.send_control(bytes.fromhex("66" + "00" * 24), timeout=0.3))

    def test_short_74_frame_skipped_until_real_ack(self):
        stray = _reply(b"\x74" + bytes(26))  # 27-byte frame starting 0x74
        good = _reply(bytes.fromhex("74050044"))  # 74 CMD SS code, code=0x44
        session, _client = _session_with(stray + good)
        code, _status = asyncio.run(session.send_control(bytes.fromhex("66" + "00" * 24), timeout=1.0))
        self.assertEqual(code, 0x44)


class _ScriptedSession:
    """A connected session whose control/status calls return or raise from a script."""

    def __init__(self, control, status=None) -> None:
        self.control = control
        self.status = status
        self.controls = 0
        self.reads = 0

    async def send_control(self, _body):
        self.controls += 1
        if isinstance(self.control, Exception):
            raise self.control
        return self.control, self.status

    async def read_status(self):
        self.reads += 1
        return STATUS_BYTES


class AdvertisementMaxAge(unittest.TestCase):
    """A car that stopped advertising is out of range well before Home Assistant forgets it."""

    def test_floor_without_learned_interval(self):
        self.assertEqual(ble.advertisement_max_age(None), 60)

    def test_floor_for_a_fast_advertiser(self):
        self.assertEqual(ble.advertisement_max_age(1.0), 60)

    def test_slow_advertiser_gets_three_intervals(self):
        self.assertEqual(ble.advertisement_max_age(30.0), 90)


class _ControlCase(unittest.TestCase):
    """async_send_control over a scripted session."""

    def setUp(self):
        from contextlib import asynccontextmanager

        if "bleak.exc" not in sys.modules:
            bleak_exc = types.ModuleType("bleak.exc")
            bleak_exc.BleakError = type("BleakError", (Exception,), {})
            sys.modules.setdefault("bleak", types.ModuleType("bleak"))
            sys.modules["bleak.exc"] = bleak_exc
        self._saved = (ble._connect, ble.encrypt_control, ble.POST_CONTROL_DELAY)
        ble.encrypt_control = lambda opcode, vin, user_id: bytes.fromhex(opcode)
        ble.POST_CONTROL_DELAY = 0
        self.session = None
        self.connect_error = None

        @asynccontextmanager
        async def fake_connect(_hass, _address, _sn, _budget):
            if self.connect_error:
                raise self.connect_error
            yield self.session

        ble._connect = fake_connect

    def tearDown(self):
        ble._connect, ble.encrypt_control, ble.POST_CONTROL_DELAY = self._saved


class SendControlOutcome(_ControlCase):
    """Only a failure before the control is written may be resent over the cloud."""

    def _send(self, settle=None):
        return asyncio.run(ble.async_send_control(None, "addr", "sn", "VIN", "1", "740600", settle=settle))

    def test_not_connected_is_unavailable(self):
        self.connect_error = ble.CarLinkoBleUnavailable("not in range")
        with self.assertRaises(ble.CarLinkoBleUnavailable):
            self._send()

    def test_sent_without_ack_is_no_reply(self):
        self.session = _ScriptedSession(ble.CarLinkoBleUnavailable("no valid 0x74 reply"))
        with self.assertRaises(ble.CarLinkoControlNoReply):
            self._send()
        self.assertEqual(self.session.controls, 1)

    def test_link_dropped_after_send_is_no_reply(self):
        self.session = _ScriptedSession(sys.modules["bleak.exc"].BleakError("disconnected"))
        with self.assertRaises(ble.CarLinkoControlNoReply):
            self._send()

    def test_executed_returns_status(self):
        self.session = _ScriptedSession(0x00)
        self.assertEqual(self._send(), STATUS)

    def test_refused_is_rejected(self):
        self.session = _ScriptedSession(0x97)
        with self.assertRaises(ble.CarLinkoBleRejected):
            self._send()

    def test_status_from_ack_skips_read(self):
        # When the ack carried the status, use it: no settle, no follow-up read.
        self.session = _ScriptedSession(0x00, STATUS_BYTES)
        self.assertEqual(self._send(), STATUS)
        self.assertEqual(self.session.reads, 0)

    def test_settle_ends_wait_without_read(self):
        # A WebSocket push during the wait ends the follow-up: no explicit read.
        self.session = _ScriptedSession(0x00, None)

        async def settle():
            return True

        self.assertIsNone(self._send(settle=settle))
        self.assertEqual(self.session.reads, 0)

    def test_settle_timeout_falls_back_to_read(self):
        self.session = _ScriptedSession(0x00, None)

        async def settle():
            return False

        self.assertEqual(self._send(settle=settle), STATUS)
        self.assertEqual(self.session.reads, 1)


class EnrolCommand(unittest.TestCase):
    def test_layout(self):
        seen = []
        saved = ble._aes_ecb
        ble._aes_ecb = lambda _key, data, decrypt=False: seen.append(data) or data
        try:
            body = ble.encrypt_activate_key("L" * 17, "12345", 67890, 0x11F0A101, rnd=bytes(8))
        finally:
            ble._aes_ecb = saved
        plain = b"\x78\x01" + b"L" * 17 + b"\x00" + b"12345" + b"\x00" + b"67890" + bytes.fromhex("000011f0a101")
        self.assertEqual(seen, [plain.ljust(48, b"\x00")])
        self.assertEqual(body, b"\x66" + bytes(8) + seen[0])


class EnrolRetry(_ControlCase):
    """A not-enrolled control enrolls the user and is sent again, at most ENROL_ATTEMPTS times."""

    def setUp(self):
        super().setUp()
        self._saved_enrol = (ble.encrypt_activate_key, ble.ENROL_RETRY_DELAY)
        ble.encrypt_activate_key = lambda vin, owner_id, user_id, remaining: (vin, owner_id, user_id, remaining)
        ble.ENROL_RETRY_DELAY = 0

    def tearDown(self):
        ble.encrypt_activate_key, ble.ENROL_RETRY_DELAY = self._saved_enrol
        super().tearDown()

    def _enrol(self, codes, acks, authorization=("7", 99)):
        codes, acks, sent = list(codes), list(acks), []

        class Session(_ScriptedSession):
            async def send_control(self, _body):
                sent.append("control")
                return codes.pop(0), STATUS_BYTES

            async def activate_key(self, body):
                sent.append(body)
                return acks.pop(0)

        async def get_authorization():
            return authorization

        self.session = Session(None)
        self.rejection = None
        try:
            result = asyncio.run(ble.async_send_control(None, "addr", "sn", "VIN", "1", "740600", get_authorization))
        except ble.CarLinkoBleRejected as err:
            self.rejection = err
            result = err.code
        return result, sent

    def test_accepted_first_time(self):
        enrol = ("VIN", "7", "1", 99)
        self.assertEqual(self._enrol([0x44, 0], [True]), (STATUS, ["control", enrol, "control"]))

    def test_refused_then_accepted(self):
        enrol = ("VIN", "7", "1", 99)
        self.assertEqual(
            self._enrol([0x44, 0x44, 0], [False, True]),
            (STATUS, ["control", enrol, "control", enrol, "control"]),
        )

    def test_refused_twice_gives_up(self):
        result, sent = self._enrol([0x44, 0x44], [False, False])
        self.assertEqual((result, len(sent)), (0x44, 4))

    def test_owner_retries_control_without_enrol(self):
        # The owner sentinel: no activate_key, the control is just resent, and it goes through.
        self.assertEqual(
            self._enrol([0x44, 0x00], [], authorization=ble.ENROL_OWNER),
            (STATUS, ["control", "control"]),
        )

    def test_owner_still_refused_is_owner_not_ready(self):
        result, sent = self._enrol([0x44, 0x44], [], authorization=ble.ENROL_OWNER)
        self.assertEqual((result, sent), (0x44, ["control", "control"]))
        self.assertEqual(self.rejection.reason, "owner_not_ready")

    def test_no_authorization_does_not_enrol(self):
        self.assertEqual(self._enrol([0x44], [], None), (0x44, ["control"]))


class RefusalReason(unittest.TestCase):
    def test_known_code_carries_reason(self):
        err = ble.CarLinkoBleRejected(0x97)
        self.assertEqual((err.code, err.reason), (0x97, "trunk_open"))
        self.assertIn("0x97", str(err))

    def test_unknown_code_has_no_reason(self):
        err = ble.CarLinkoBleRejected(0xEE)
        self.assertIsNone(err.reason)
        self.assertIn("0xee", str(err))

    def test_control_result_code(self):
        self.assertEqual(ble.control_result_code(bytes.fromhex("74050000")), 0x00)
        self.assertEqual(ble.control_result_code(bytes.fromhex("7405002b")), 0x2B)
        self.assertEqual(ble.control_result_code(bytes.fromhex("7404")), 0x04)
        self.assertIsNone(ble.control_result_code(bytes.fromhex("780100")))
        self.assertIsNone(ble.control_result_code(b""))

    def test_ble_refusal_is_a_control_refusal(self):
        self.assertIsInstance(ble.CarLinkoBleRejected(0x97), ble.CarLinkoControlRejected)

    def test_every_reason_is_translated(self):
        import json

        for lang in ("strings.json", "translations/en.json", "translations/es.json"):
            exceptions = json.loads((_DIR / lang).read_text())["exceptions"]
            for reason in set(const.CONTROL_RESULT_REASONS.values()):
                self.assertIn(f"refused_{reason}", exceptions, lang)


class CloudDefenseInDepth(unittest.TestCase):
    """The unified read (api._decode_candidate) gates on is_status_body before decoding — same function."""

    def test_non_status_cloud_response_rejected(self):
        # A `77 02 ...`-shaped hex payload (not a status blob) must not pass the decode gate.
        self.assertFalse(ble.is_status_body(bytes.fromhex("7702" + "41" * 20)))

    def test_real_cloud_blob_accepted(self):
        self.assertTrue(ble.is_status_body(STATUS_BYTES))



class DeviceName(unittest.TestCase):
    def test_normalize_accepts_full_name_or_serial_tail(self):
        self.assertEqual(ble.normalize_device_name("CHR12345678"), "CHR12345678")
        self.assertEqual(ble.normalize_device_name(" chr1234ABCD "), "CHR1234ABCD")
        self.assertEqual(ble.normalize_device_name("12345678"), "CHR12345678")

    def test_normalize_rejects_other_lengths_and_characters(self):
        for text in ("", "1234567", "123456789", "CHR1234567", "CHR12-45678", "XYZ12345678"):
            self.assertIsNone(ble.normalize_device_name(text), text)

    def test_normalized_name_matches_the_name_from_the_serial(self):
        self.assertEqual(ble.normalize_device_name("12345678"), ble.device_name_from_sn("SN0012345678"))

    def test_is_device_name(self):
        self.assertTrue(ble.is_device_name("CHR12345678"))
        for name in (None, "", "CHR1234567", "chr12345678", "Phone"):
            self.assertFalse(ble.is_device_name(name), name)

if __name__ == "__main__":
    unittest.main()
