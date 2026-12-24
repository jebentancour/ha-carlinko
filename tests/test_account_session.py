"""Which config entries share a CarLinko login."""
from __future__ import annotations

import importlib.util
import unittest
from types import SimpleNamespace

if importlib.util.find_spec("homeassistant"):
    from custom_components import carlinko


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "Home Assistant required")
class TestAccountSession(unittest.TestCase):
    def test_entries_share_a_session_only_within_an_account(self):
        hass = SimpleNamespace(data={})

        def session(email: str, region: str = "sam"):
            return carlinko._account_session(hass, SimpleNamespace(data={"email": email, "region": region}))

        first = session("a@b.c")
        self.assertIs(session("A@b.c "), first)
        self.assertIsNot(session("other@b.c"), first)
        self.assertIsNot(session("a@b.c", "emea"), first)


if __name__ == "__main__":
    unittest.main()
