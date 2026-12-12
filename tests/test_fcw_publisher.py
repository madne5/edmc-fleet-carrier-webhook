# -*- coding: utf-8 -*-
"""Publishing tests for the EDMC integration layer (no EDMC, no network)."""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_PLUGIN = os.path.abspath(os.path.join(_HERE, ".."))
if _PLUGIN not in sys.path:
    sys.path.insert(0, _PLUGIN)

import fcw_core as core  # noqa: E402
import load  # noqa: E402


class FakeClient:
    instances = []

    def __init__(self, url, session=None, timeout=10.0, min_interval=2.0):
        self.url = url
        self.created = []
        self.edited = []
        self.deleted = []
        self.fail_edit_with = None
        self.fail_create_with = None
        FakeClient.instances.append(self)

    def create(self, payload):
        if self.fail_create_with:
            raise self.fail_create_with
        self.created.append(payload)
        return {"id": f"msg{len(self.created)}"}

    def edit(self, message_id, payload):
        if self.fail_edit_with:
            raise self.fail_edit_with
        self.edited.append((message_id, payload))
        return {"id": message_id}

    def delete(self, message_id):
        self.deleted.append(message_id)

    def validate(self):
        return {"channel_id": "1", "guild_id": "2"}

    def close(self):
        pass


class FakePlugin:
    def __init__(self, store):
        self.store = store
        self.errors = []
        self.status = []

    def enabled(self):
        return True

    def webhook_url(self):
        return "https://discord.com/api/webhooks/1/token"

    def publish_squadron(self):
        return True

    def scan_days(self):
        return 1

    def arrival_delay(self):
        return 120

    def stale_hours(self):
        return 48

    def history_len(self):
        return 3

    def ignore_beta(self):
        return True

    def delete_on_remove(self):
        return True

    def predict(self):
        return True

    def debounce_seconds(self):
        return 0.0

    def min_interval_seconds(self):
        return 0.0

    def journal_dir(self):
        return os.path.join(_HERE, "fixtures")

    def render_opts(self):
        return {
            "time_mode": "utc",
            "style": "text",
            "history_len": 3,
            "publisher": "CMDR Test",
            "arrival_delay": 120,
            "stale_hours": 48,
        }

    def set_status(self, text):
        self.status.append(text)

    def set_error(self, text):
        self.errors.append(text)

    def clear_error(self):
        pass

    def refresh_ui(self):
        pass


class TestPublisher(unittest.TestCase):
    def setUp(self):
        FakeClient.instances = []
        path = os.path.join(_HERE, "fixtures", "state_test.json")
        self.store = load.StateStore(path)
        self.store.state = core.new_state()
        self.store.state["webhook"] = {
            "url": "https://discord.com/api/webhooks/1/token",
            "webhook_id": "1",
        }
        core.upsert_carrier(
            self.store.state, 3700000000, callsign="V3G-N1H", name="Spirula"
        )
        carrier = core.get_carrier(self.store.state, 3700000000)
        carrier["location"] = {
            "system": "Sol",
            "system_address": 1,
            "body_id": 0,
            "source": "journal",
            "updated_at": core.now_iso(),
        }
        self.plugin = FakePlugin(self.store)
        self.patcher = mock.patch.object(load.core, "DiscordClient", FakeClient)
        self.patcher.start()
        self.worker = load.PublisherWorker(self.plugin)

    def tearDown(self):
        self.patcher.stop()
        try:
            os.remove(self.store.path)
        except OSError:
            pass

    def test_create_then_edit_in_place(self):
        key = "3700000000"
        self.worker._publish(key)
        client = FakeClient.instances[-1]
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(client.edited), 0)
        carrier = core.get_carrier(self.store.state, 3700000000)
        self.assertEqual(carrier["discord"]["message_id"], "msg1")
        self.assertEqual(carrier["discord"]["webhook_id"], "1")

        # Nothing changed -> no request at all.
        self.worker._publish(key)
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(client.edited), 0)

        # Data changed -> PATCH, same message.
        carrier["name"] = "Spirula II"
        self.store.state["carriers"][key]["discord"]["content_hash"] = None
        carrier["discord"]["last_edit_at"] = None
        self.worker._publish(key)
        self.assertEqual(len(client.created), 1)
        self.assertEqual(len(client.edited), 1)
        self.assertEqual(client.edited[0][0], "msg1")

    def test_recreate_on_404(self):
        key = "3700000000"
        self.worker._publish(key)
        client = FakeClient.instances[-1]
        carrier = core.get_carrier(self.store.state, 3700000000)
        carrier["name"] = "Renamed"
        carrier["discord"]["content_hash"] = None
        carrier["discord"]["last_edit_at"] = None
        client.fail_edit_with = core.NotFound("gone", 404)
        self.worker._publish(key)
        self.assertEqual(len(client.created), 2)
        carrier = core.get_carrier(self.store.state, 3700000000)
        self.assertEqual(carrier["discord"]["message_id"], "msg2")

    def test_auth_error_stops(self):
        key = "3700000000"
        self.worker._publish(key)
        client = FakeClient.instances[-1]
        carrier = core.get_carrier(self.store.state, 3700000000)
        carrier["name"] = "Renamed"
        carrier["discord"]["content_hash"] = None
        carrier["discord"]["last_edit_at"] = None
        client.fail_edit_with = core.AuthError("bad", 401)
        self.worker._publish(key)
        self.assertTrue(self.worker.auth_failed)
        self.assertTrue(self.plugin.errors)

    def test_payload_has_allowed_mentions(self):
        self.worker._publish("3700000000")
        payload = FakeClient.instances[-1].created[0]
        self.assertEqual(payload["allowed_mentions"], {"parse": []})

    def test_migration_deletes_old(self):
        key = "3700000000"
        self.worker._publish(key)
        with self.store.lock:
            self.store.state["webhook"]["migrate_from"] = "https://discord.com/api/webhooks/1/token"
            self.store.state["webhook"]["url"] = "https://discord.com/api/webhooks/2/newtoken"
            self.store.state["webhook"]["webhook_id"] = "2"
        self.worker._run_migration()
        self.assertTrue(any(client.deleted == ["msg1"] for client in FakeClient.instances))
        carrier = core.get_carrier(self.store.state, 3700000000)
        self.assertIsNone(carrier["discord"]["message_id"])


if __name__ == "__main__":
    unittest.main()
