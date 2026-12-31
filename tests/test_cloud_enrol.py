"""User enrolment for controls sent over the cloud."""
from __future__ import annotations

import importlib.util
import unittest
from unittest.mock import AsyncMock, Mock, patch

if importlib.util.find_spec("homeassistant"):
    from custom_components.carlinko import api, ble

VIN = "L" * 17


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "Home Assistant required")
class TestCloudEnrol(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        delay = patch.object(api, "ENROL_RETRY_DELAY", 0)
        delay.start()
        self.addCleanup(delay.stop)
        self.client = api.CarLinkoClient(Mock(), "", "", "sam", "UTC", transport_mode="cloud")
        self.client._vin, self.client._user_id = VIN, "67890"
        self.client._settle = AsyncMock(return_value=True)
        self.vehicle = {"vehicleId": "car", "ownerId": 12345, "endTime": "2099-01-01 00:00:00"}
        self.client._cloud.signed_get = AsyncMock(side_effect=lambda _path: {"data": [self.vehicle]})

    async def control(self, *replies):
        self.client._cloud.post_remote_control = AsyncMock(side_effect=replies)
        await self.client._cloud_control("car", "123", "740200", 1)

    def sent(self):
        calls = self.client._cloud.post_remote_control.await_args_list
        return [ble.decrypt_control(bytes.fromhex(call.args[2])) for call in calls]

    async def test_enrol_carries_the_owner(self):
        await self.control("74020044", "780100", "74020000")
        control, enrol, again = self.sent()
        self.assertTrue(enrol.startswith(b"\x78\x01" + VIN.encode() + b"\x00" + b"12345\x00" + b"67890\x00\x00"))
        self.assertEqual(control, again)

    async def test_refused_enrol_is_retried(self):
        await self.control("74020044", "780101000000", "74020044", "780100", "74020000")
        self.assertEqual([body[0] for body in self.sent()], [0x74, 0x78, 0x74, 0x78, 0x74])

    async def test_gives_up_after_second_refusal(self):
        with self.assertRaises(ble.CarLinkoControlRejected) as caught:
            await self.control("74020044", "780101000000", "74020044", "780101000000")
        self.assertEqual(caught.exception.code, 0x44)

    async def test_owner_account_is_not_enrolled(self):
        # The owner (owner flag, or userId == ownerId) takes the owner path, not 7801.
        self.vehicle = {"vehicleId": "car", "ownerId": 12345, "owner": True}
        self.assertIs(await self.client.enrol_authorization("car"), ble.ENROL_OWNER)
        self.vehicle = {"vehicleId": "car", "ownerId": 67890}  # userId (67890) == ownerId
        self.assertIs(await self.client.enrol_authorization("car"), ble.ENROL_OWNER)

    async def test_owner_retries_the_control_without_enrolling(self):
        # The owner is not recognised yet: the control is resent (no 7801) and goes through.
        self.vehicle = {"vehicleId": "car", "ownerId": 67890, "owner": True}
        await self.control("74020044", "74020000")
        self.assertEqual([body[0] for body in self.sent()], [0x74, 0x74])

    async def test_owner_still_refused_is_owner_not_ready(self):
        self.vehicle = {"vehicleId": "car", "ownerId": 67890, "owner": True}
        with self.assertRaises(ble.CarLinkoControlRejected) as caught:
            await self.control("74020044", "74020044")
        self.assertEqual((caught.exception.code, caught.exception.reason), (0x44, "owner_not_ready"))
        self.assertEqual([body[0] for body in self.sent()], [0x74, 0x74])
