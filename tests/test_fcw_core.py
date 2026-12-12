# -*- coding: utf-8 -*-
"""Unit tests for the Fleet Carrier Webhook core (no EDMC required)."""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_PLUGIN = os.path.abspath(os.path.join(_HERE, ".."))
if _PLUGIN not in sys.path:
    sys.path.insert(0, _PLUGIN)

import fcw_core as core  # noqa: E402


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


NOW = datetime(2026, 12, 12, 18, 40, tzinfo=timezone.utc)


class TestCallsigns(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(core.normalize_callsign("v3gn1h"), "V3G-N1H")
        self.assertEqual(core.normalize_callsign("V3G-N1H"), "V3G-N1H")
        self.assertEqual(core.normalize_callsign(" kss0 "), "KSS0")
        self.assertEqual(core.normalize_callsign(None), "")

    def test_classify(self):
        self.assertEqual(core.classify_callsign("V3G-N1H"), "personal")
        self.assertEqual(core.classify_callsign("KSS0"), "squadron")
        self.assertEqual(core.classify_callsign("ABC"), "unknown")

    def test_carrier_line(self):
        c = core.new_carrier(1, "V3G-N1H", "", publish_squadron=True)
        self.assertEqual(core._carrier_line(c, True), "V3G-N1H")
        c["name"] = "Spirula"
        self.assertEqual(core._carrier_line(c, True), "Spirula / V3G-N1H")


class TestWebhookUrl(unittest.TestCase):
    def test_valid(self):
        url = "https://discord.com/api/webhooks/123456789/abcDEF-_."
        self.assertEqual(core.normalize_webhook_url(url), url)
        self.assertEqual(core.webhook_id(url), "123456789")

    def test_variants(self):
        for host in ("discordapp.com", "ptb.discord.com", "canary.discord.com"):
            url = f"https://{host}/api/webhooks/1/token"
            self.assertEqual(
                core.normalize_webhook_url(url), "https://discord.com/api/webhooks/1/token"
            )

    def test_query_stripped(self):
        url = "https://discord.com/api/webhooks/1/token?wait=true"
        self.assertEqual(
            core.normalize_webhook_url(url), "https://discord.com/api/webhooks/1/token"
        )

    def test_invalid(self):
        self.assertIsNone(core.normalize_webhook_url(""))
        self.assertIsNone(core.normalize_webhook_url("https://example.com/hook"))


class TestEvents(unittest.TestCase):
    def test_stats_and_location(self):
        state = core.new_state()
        changed = core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 3700000000,
                "Callsign": "V3G-N1H",
                "Name": "Spirula",
            },
            cmdr="Vasya",
        )
        self.assertIn("3700000000", changed)
        c = core.get_carrier(state, 3700000000)
        self.assertEqual(c["callsign"], "V3G-N1H")
        self.assertEqual(c["name"], "Spirula")
        self.assertEqual(c["type"], "personal")
        self.assertTrue(c["publish"])
        self.assertIsNone(c["location"])

        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW + timedelta(minutes=1)),
                "event": "CarrierLocation",
                "CarrierID": 3700000000,
                "CarrierType": "FleetCarrier",
                "StarSystem": "Paesui Xena",
                "SystemAddress": 123,
                "BodyID": 1,
            },
        )
        self.assertEqual(c["location"]["system"], "Paesui Xena")
        self.assertEqual(c["location"]["source"], "carrierlocation")

    def test_squadron_publish_flag(self):
        state = core.new_state()
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 3700000001,
                "Callsign": "KSS0",
                "Name": "KSSN Carrier",
                "CarrierType": "SquadronCarrier",
            },
            publish_squadron=False,
        )
        c = core.get_carrier(state, 3700000001)
        self.assertEqual(c["type"], "squadron")
        self.assertTrue(c["type_confirmed"])
        self.assertFalse(c["publish"])

    def test_location_before_stats(self):
        state = core.new_state()
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierLocation",
                "CarrierID": 3700000002,
                "CarrierType": "SquadronCarrier",
                "StarSystem": "Sol",
                "SystemAddress": 1,
                "BodyID": 0,
            },
        )
        self.assertIn("3700000002", state["orphan_locations"])
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW + timedelta(seconds=5)),
                "event": "CarrierStats",
                "CarrierID": 3700000002,
                "Callsign": "KSS0",
                "Name": "KSSN Carrier",
                "CarrierType": "SquadronCarrier",
            },
        )
        c = core.get_carrier(state, 3700000002)
        self.assertEqual(c["location"]["system"], "Sol")
        self.assertEqual(c["callsign"], "KSS0")
        self.assertEqual(c["type"], "squadron")
        self.assertNotIn("3700000002", state["orphan_locations"])


class TestPendingAndPrediction(unittest.TestCase):
    def setUp(self):
        self.state = core.new_state()
        core.apply_event(
            self.state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 3700000000,
                "Callsign": "V3G-N1H",
                "Name": "Spirula",
            },
        )
        core.apply_event(
            self.state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierLocation",
                "CarrierID": 3700000000,
                "StarSystem": "A",
                "SystemAddress": 1,
                "BodyID": 0,
            },
        )
        self.carrier = core.get_carrier(self.state, 3700000000)
        self.departure = datetime(2026, 12, 12, 18, 45, tzinfo=timezone.utc)
        core.apply_event(
            self.state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierJumpRequest",
                "CarrierID": 3700000000,
                "SystemName": "B",
                "SystemAddress": 2,
                "Body": "B 1",
                "BodyID": 1,
                "DepartureTime": _iso(self.departure),
            },
        )

    def test_status_before_departure(self):
        text = core.status_text(self.carrier, self.departure - timedelta(minutes=5))
        self.assertIn("Ожидается отправление", text)
        self.assertIn("18:45", text)

    def test_status_in_transit(self):
        text = core.status_text(self.carrier, self.departure + timedelta(minutes=1))
        self.assertIn("В пути", text)

    def test_prediction(self):
        changed = core.apply_prediction(
            self.state, 3700000000, arrival_delay=120, now=self.departure + timedelta(minutes=3)
        )
        self.assertTrue(changed)
        self.assertEqual(self.carrier["location"]["system"], "B")
        self.assertIsNone(self.carrier["pending_jump"])
        last = self.carrier["history"][-1]
        self.assertEqual(last["from"], "A")
        self.assertEqual(last["to"], "B")
        self.assertEqual(last["source"], "predicted")
        self.assertFalse(last["confirmed"])

    def test_no_prediction_before_arrival(self):
        changed = core.apply_prediction(
            self.state, 3700000000, arrival_delay=120, now=self.departure + timedelta(seconds=30)
        )
        self.assertFalse(changed)
        self.assertIsNotNone(self.carrier["pending_jump"])

    def test_cancel(self):
        core.apply_event(
            self.state,
            {
                "timestamp": _iso(NOW + timedelta(minutes=2)),
                "event": "CarrierJumpCancelled",
                "CarrierID": 3700000000,
            },
        )
        self.assertIsNone(self.carrier["pending_jump"])

    def test_real_jump_confirms_prediction(self):
        core.apply_prediction(
            self.state, 3700000000, arrival_delay=120, now=self.departure + timedelta(minutes=3)
        )
        core.apply_event(
            self.state,
            {
                "timestamp": _iso(self.departure + timedelta(minutes=5)),
                "event": "CarrierLocation",
                "CarrierID": 3700000000,
                "StarSystem": "B",
                "SystemAddress": 2,
                "BodyID": 1,
            },
        )
        last = self.carrier["history"][-1]
        self.assertTrue(last["confirmed"])
        self.assertEqual(last["source"], "carrierlocation")


class TestHistory(unittest.TestCase):
    def test_dedupe(self):
        state = core.new_state()
        base = {
            "event": "CarrierJump",
            "CarrierID": 1,
            "MarketID": 1,
            "StarSystem": "A",
            "SystemAddress": 1,
        }
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 1,
                "Callsign": "ABC-123",
                "Name": "N",
            },
        )
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW + timedelta(seconds=1)),
                "event": "CarrierLocation",
                "CarrierID": 1,
                "StarSystem": "Start",
                "SystemAddress": 9,
            },
        )
        c = core.get_carrier(state, 1)
        core.apply_event(
            state,
            dict(base, timestamp=_iso(NOW + timedelta(seconds=2)), StarSystem="A", SystemAddress=1),
        )
        core.apply_event(
            state,
            dict(base, timestamp=_iso(NOW + timedelta(seconds=3)), StarSystem="B", SystemAddress=2),
        )
        core.apply_event(
            state,
            dict(base, timestamp=_iso(NOW + timedelta(seconds=4)), StarSystem="B", SystemAddress=2),
        )
        self.assertEqual([h["to"] for h in c["history"]], ["A", "B"])

    def test_history_cap(self):
        c = core.new_carrier(1, "ABC-123")
        for i in range(20):
            core._push_history(c, f"S{i}", f"S{i+1}", _iso(NOW + timedelta(hours=i)), "journal", True)
        self.assertEqual(len(c["history"]), core.MAX_HISTORY)


class TestCapi(unittest.TestCase):
    def test_merge_itinerary(self):
        state = core.new_state()
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 3700000000,
                "Callsign": "V3G-N1H",
                "Name": "Spirula",
            },
        )
        data = {
            "name": {"callsign": "V3G-N1H", "vanityName": "53706972756c61"},
            "market": {"id": 3700000000},
            "currentStarSystem": "C",
            "fuel": 500,
            "state": "normalOperation",
            "itinerary": {
                "completed": [
                    {"starsystem": "A", "departureTime": _iso(NOW - timedelta(days=2))},
                    {
                        "starsystem": "B",
                        "arrivalTime": _iso(NOW - timedelta(days=1)),
                        "departureTime": _iso(NOW - timedelta(days=1)),
                    },
                    {"starsystem": "C", "arrivalTime": _iso(NOW - timedelta(hours=2))},
                ],
                "currentJump": "D",
                "totalDistanceJumpedLY": 100,
            },
        }
        key = core.merge_capi(state, data)
        self.assertEqual(key, "3700000000")
        c = core.get_carrier(state, 3700000000)
        self.assertEqual(c["name"], "Spirula")
        self.assertEqual(c["location"]["system"], "C")
        self.assertEqual([h["to"] for h in c["history"]], ["B", "C"])
        self.assertEqual(c["history"][-1]["source"], "capi")
        self.assertEqual(c["pending_jump"]["system"], "D")
        self.assertTrue(c["pending_jump"]["unknown_time"])

    def test_no_market_id_matches_callsign(self):
        state = core.new_state()
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 42,
                "Callsign": "V3G-N1H",
                "Name": "Spirula",
            },
        )
        data = {"name": {"callsign": "V3G-N1H"}, "currentStarSystem": "Sol"}
        self.assertEqual(core.merge_capi(state, data), "42")

    def test_capi_unknown_pending_replaced_by_journal_request(self):
        state = core.new_state()
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 42,
                "Callsign": "V3G-N1H",
                "Name": "Spirula",
            },
        )
        with mock.patch("fcw_core.now_iso", return_value=_iso(NOW + timedelta(hours=2))):
            core.merge_capi(
                state,
                {
                    "name": {"callsign": "V3G-N1H"},
                    "market": {"id": 42},
                    "itinerary": {"currentJump": "D"},
                },
            )
        carrier = core.get_carrier(state, 42)
        self.assertTrue(carrier["pending_jump"]["unknown_time"])
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierJumpRequest",
                "CarrierID": 42,
                "SystemName": "D",
                "SystemAddress": 4,
                "DepartureTime": _iso(NOW + timedelta(minutes=15)),
            },
        )
        self.assertFalse(carrier["pending_jump"]["unknown_time"])
        self.assertIsNotNone(carrier["pending_jump"]["departure_at"])


class TestRendering(unittest.TestCase):
    def _carrier(self):
        c = core.new_carrier(1, "V3G-N1H", "Spirula")
        c["location"] = {
            "system": "Paesui Xena",
            "system_address": 1,
            "body_id": 0,
            "source": "journal",
            "updated_at": _iso(NOW),
        }
        c["history"] = [
            {"from": "A", "to": "B", "at": _iso(NOW - timedelta(hours=2)), "source": "journal", "confirmed": True},
            {"from": "B", "to": "C", "at": _iso(NOW - timedelta(hours=1)), "source": "journal", "confirmed": True},
        ]
        return c

    def test_text(self):
        text = core.render_text(self._carrier(), NOW, {"time_mode": "utc"})
        self.assertIn("Флотоносец: Spirula / V3G-N1H", text)
        self.assertIn("Текущее местоположение: Paesui Xena", text)
        self.assertIn("Текущий статус: Отправление не ожидается", text)
        self.assertIn("Последние действия:", text)
        self.assertIn("Прыжок из B в C", text)
        self.assertLessEqual(len(text), 2000)

    def test_embed(self):
        embed = core.render_embed(self._carrier(), NOW, {"time_mode": "utc"})
        self.assertEqual(embed["author"]["name"], "Флотоносец V3G-N1H")
        self.assertEqual(embed["title"], "Spirula")
        self.assertEqual(embed["color"], core.COLOR_IDLE)
        self.assertEqual(len(embed["fields"]), 3)
        self.assertIn("B", embed["fields"][2]["value"])

    def test_payload_hash_stable(self):
        c = self._carrier()
        payload = core.build_payload(c, NOW, {"style": "text"})
        self.assertEqual(core.payload_hash(payload), core.payload_hash(payload))
        c["name"] = "Other"
        self.assertNotEqual(core.payload_hash(payload), core.payload_hash(core.build_payload(c, NOW, {"style": "text"})))

    def test_embed_markdown_escaped(self):
        c = self._carrier()
        c["location"]["system"] = "Sys*tem_"
        embed = core.render_embed(c, NOW)
        self.assertIn("Sys\\*tem\\_", embed["fields"][0]["value"])

    def test_hash_stable_after_repeat_events(self):
        state = core.new_state()
        stats = {
            "event": "CarrierStats",
            "CarrierID": 1,
            "Callsign": "ABC-123",
            "Name": "N",
            "CarrierType": "FleetCarrier",
        }
        core.apply_event(state, dict(stats, timestamp=_iso(NOW)))
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW + timedelta(seconds=1)),
                "event": "CarrierLocation",
                "CarrierID": 1,
                "StarSystem": "Sol",
                "SystemAddress": 1,
                "BodyID": 0,
            },
        )
        carrier = core.get_carrier(state, 1)
        first = core.payload_hash(core.build_payload(carrier, NOW, {"style": "embed"}))
        core.apply_event(state, dict(stats, timestamp=_iso(NOW + timedelta(seconds=2))))
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW + timedelta(seconds=3)),
                "event": "CarrierLocation",
                "CarrierID": 1,
                "StarSystem": "Sol",
                "SystemAddress": 1,
                "BodyID": 0,
            },
        )
        second = core.payload_hash(core.build_payload(carrier, NOW, {"style": "embed"}))
        self.assertEqual(first, second)

    def test_stale_location_event_does_not_regress(self):
        state = core.new_state()
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 1,
                "Callsign": "ABC-123",
                "Name": "N",
            },
        )
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierLocation",
                "CarrierID": 1,
                "StarSystem": "A",
                "SystemAddress": 1,
                "BodyID": 0,
            },
        )
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW + timedelta(minutes=10)),
                "event": "CarrierLocation",
                "CarrierID": 1,
                "StarSystem": "B",
                "SystemAddress": 2,
                "BodyID": 0,
            },
        )
        core.apply_event(
            state,
            {
                "timestamp": _iso(NOW),
                "event": "CarrierLocation",
                "CarrierID": 1,
                "StarSystem": "A",
                "SystemAddress": 1,
                "BodyID": 0,
            },
        )
        carrier = core.get_carrier(state, 1)
        self.assertEqual(carrier["location"]["system"], "B")
        self.assertEqual([h["to"] for h in carrier["history"]], ["B"])


class TestDiscordClient(unittest.TestCase):
    class Response:
        def __init__(self, status, body=None):
            self.status_code = status
            self._body = body or {}
            self.text = json.dumps(self._body)

        def json(self):
            return self._body

    class Session:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = []

        def request(self, method, url, json=None, params=None, timeout=None):
            self.calls.append((method, url, json, params))
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def close(self):
            pass

    def test_create_and_edit(self):
        session = self.Session(
            [
                self.Response(200, {"id": "42"}),
                self.Response(200, {"id": "42"}),
            ]
        )
        client = core.DiscordClient("https://discord.com/api/webhooks/1/t", session=session, min_interval=0)
        message = client.create({"content": "x"})
        self.assertEqual(message["id"], "42")
        self.assertEqual(session.calls[0][0], "POST")
        self.assertEqual(session.calls[0][3], {"wait": "true"})
        client.edit("42", {"content": "y"})
        self.assertEqual(session.calls[1][0], "PATCH")
        self.assertIn("/messages/42", session.calls[1][1])

    def test_not_found(self):
        session = self.Session([self.Response(404)])
        client = core.DiscordClient("https://discord.com/api/webhooks/1/t", session=session, min_interval=0)
        with self.assertRaises(core.NotFound):
            client.edit("42", {"content": "y"})

    def test_auth_error(self):
        session = self.Session([self.Response(401)])
        client = core.DiscordClient("https://discord.com/api/webhooks/1/t", session=session, min_interval=0)
        with self.assertRaises(core.AuthError):
            client.create({"content": "x"})

    def test_rate_limit_retry(self):
        session = self.Session(
            [self.Response(429, {"retry_after": 0.1}), self.Response(200, {"id": "7"})]
        )
        client = core.DiscordClient("https://discord.com/api/webhooks/1/t", session=session, min_interval=0)
        with mock.patch("fcw_core.time.sleep"):
            message = client.create({"content": "x"})
        self.assertEqual(message["id"], "7")
        self.assertEqual(len(session.calls), 2)

    def test_validate(self):
        session = self.Session([self.Response(200, {"id": "1", "channel_id": "2", "guild_id": "3"})])
        client = core.DiscordClient("https://discord.com/api/webhooks/1/t", session=session, min_interval=0)
        data = client.validate()
        self.assertEqual(data["channel_id"], "2")


class TestJournalScan(unittest.TestCase):
    def test_scan(self):
        events = [
            {
                "timestamp": _iso(NOW),
                "event": "CarrierStats",
                "CarrierID": 3700000000,
                "Callsign": "V3G-N1H",
                "Name": "Spirula",
            },
            {
                "timestamp": _iso(NOW + timedelta(seconds=10)),
                "event": "CarrierLocation",
                "CarrierID": 3700000000,
                "StarSystem": "Sol",
                "SystemAddress": 1,
                "BodyID": 0,
            },
            {
                "timestamp": _iso(NOW + timedelta(seconds=20)),
                "event": "CarrierJumpRequest",
                "CarrierID": 3700000000,
                "SystemName": "Next",
                "SystemAddress": 2,
                "DepartureTime": _iso(NOW + timedelta(minutes=15)),
            },
        ]
        tmp = os.path.join(_HERE, "fixtures")
        os.makedirs(tmp, exist_ok=True)
        name = "Journal.2026-12-12T184000.01.log"
        path = os.path.join(tmp, name)
        try:
            with open(path, "w", encoding="utf-8") as handle:
                for event in events:
                    handle.write(json.dumps(event) + "\n")
            state = core.new_state()
            processed = core.scan_journals(state, tmp, days=1)
            self.assertEqual(processed, 3)
            c = core.get_carrier(state, 3700000000)
            self.assertEqual(c["location"]["system"], "Sol")
            self.assertEqual(c["pending_jump"]["system"], "Next")
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
