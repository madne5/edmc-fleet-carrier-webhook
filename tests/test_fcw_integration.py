# -*- coding: utf-8 -*-
"""End-to-end integration test: plugin hooks -> worker -> fake Discord."""

from __future__ import annotations

import os
import sys
import time
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_PLUGIN = os.path.abspath(os.path.join(_HERE, ".."))
if _PLUGIN not in sys.path:
    sys.path.insert(0, _PLUGIN)

import fcw_core as core  # noqa: E402
import load  # noqa: E402
from test_fcw_publisher import FakeClient  # noqa: E402


class FakeConfig:
    def __init__(self, data):
        self.data = dict(data)

    def get_str(self, key, default=None):
        value = self.data.get(key)
        return default if value is None else str(value)

    def get_int(self, key, default=None):
        value = self.data.get(key)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def get_bool(self, key, default=None):
        value = self.data.get(key)
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    def set(self, key, value):
        self.data[key] = value

    def save(self):
        pass


def wait_until(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class TestPluginIntegration(unittest.TestCase):
    def setUp(self):
        FakeClient.instances = []
        self.state_path = os.path.join(_HERE, "fixtures", "state_integration.json")
        try:
            os.remove(self.state_path)
        except OSError:
            pass
        self.config = FakeConfig(
            {
                "fcw_webhook_url": "https://discord.com/api/webhooks/1/token",
                "fcw_enabled": True,
                "fcw_publish_squadron": True,
                "fcw_history_len": 3,
                "fcw_time_mode": "utc",
                "fcw_style": "text",
                "fcw_predict": True,
                "fcw_arrival_delay": 120,
                "fcw_stale_hours": 48,
                "fcw_min_interval": "0",
                "fcw_debounce": "0.3",
                "fcw_scan_days": 1,
                "fcw_ignore_beta": True,
                "fcw_delete_on_remove": True,
                "fcw_journal_dir": os.path.join(_HERE, "fixtures"),
                "fcw_state_path": self.state_path,
            }
        )
        self.config_patch = mock.patch.object(load, "config", self.config)
        self.client_patch = mock.patch.object(load.core, "DiscordClient", FakeClient)
        self.interval_patch = mock.patch.object(load, "PER_CARD_INTERVAL", 0.1)
        self.config_patch.start()
        self.client_patch.start()
        self.interval_patch.start()
        self.plugin = load.FleetCarrierPlugin(_PLUGIN)
        self.plugin.start()

    def tearDown(self):
        self.plugin.stop()
        self.interval_patch.stop()
        self.client_patch.stop()
        self.config_patch.stop()
        try:
            os.remove(self.state_path)
        except OSError:
            pass

    def _send(self, event):
        self.plugin.journal_entry("CMDR Test", False, "Sol", "", event, {})

    def test_create_and_update(self):
        now = core.now_iso()
        self._send(
            {
                "timestamp": now,
                "event": "CarrierStats",
                "CarrierID": 3700000000,
                "Callsign": "V3G-N1H",
                "Name": "Spirula",
            }
        )
        self._send(
            {
                "timestamp": now,
                "event": "CarrierLocation",
                "CarrierID": 3700000000,
                "CarrierType": "FleetCarrier",
                "StarSystem": "Sol",
                "SystemAddress": 1,
                "BodyID": 0,
            }
        )

        self.assertTrue(
            wait_until(lambda: any(client.created for client in FakeClient.instances)),
            "message was not created",
        )
        client = next(c for c in FakeClient.instances if c.created)
        self.assertEqual(len(client.created), 1)
        self.assertIn("Sol", client.created[0]["content"])
        carrier = core.get_carrier(self.plugin.store.state, 3700000000)
        self.assertIsNotNone(carrier["discord"]["message_id"])

        # Schedule a jump -> same message, edited in place.
        departure = core.to_iso(core.utcnow() + core.timedelta(minutes=10))
        self._send(
            {
                "timestamp": core.now_iso(),
                "event": "CarrierJumpRequest",
                "CarrierID": 3700000000,
                "SystemName": "HIP 12345",
                "SystemAddress": 2,
                "DepartureTime": departure,
            }
        )
        self.assertTrue(
            wait_until(lambda: any(client.edited for client in FakeClient.instances)),
            "message was not edited",
        )
        self.assertEqual(len(client.created), 1)
        edited = client.edited[-1][1]["content"]
        self.assertIn("Ожидается отправление", edited)

        # Cancel -> edited again, no new message.
        self._send(
            {
                "timestamp": core.now_iso(),
                "event": "CarrierJumpCancelled",
                "CarrierID": 3700000000,
            }
        )
        self.assertTrue(
            wait_until(
                lambda: any("Отправление не ожидается" in p["content"] for _, p in client.edited)
            )
        )
        self.assertEqual(len(client.created), 1)


if __name__ == "__main__":
    unittest.main()
