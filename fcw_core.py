# -*- coding: utf-8 -*-
"""Fleet Carrier Webhook — core logic.

This module is intentionally free of any EDMarketConnector imports so that it
can be unit-tested outside the application.  EDMC integration lives in
``load.py``.

The state is a plain ``dict`` (JSON-serialisable).  All public functions mutate
it in place and return the set of changed carrier ids.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

VERSION = "1.0.0"
SCHEMA = 1
MAX_HISTORY = 10

CARRIER_STATION_TYPES = ("FleetCarrier", "SquadronCarrier")

# Journal events that we care about.
HANDLED_EVENTS = {
    "CarrierBuy",
    "CarrierStats",
    "CarrierNameChanged",
    "CarrierJumpRequest",
    "CarrierJumpCancelled",
    "CarrierJump",
    "CarrierLocation",
    "CarrierDecommission",
    "CarrierCancelDecommission",
    "Docked",
    "Location",
}

# Discord embed colours.
COLOR_IDLE = 0x3498DB
COLOR_PENDING = 0xE67E22
COLOR_UNKNOWN = 0x95A5A6
COLOR_ERROR = 0xE74C3C

_JOURNAL_RE = re.compile(
    r"^Journal(Alpha|Beta)?\.[0-9]{2,4}(-)?[0-9]{2}(-)?[0-9]{2}(T)?[0-9]{2}[0-9]{2}[0-9]{2}\.[0-9]{2}\.log$"
)
_WEBHOOK_RE = re.compile(
    r"^https?://(?:ptb\.|canary\.)?(?:discord|discordapp)\.com/api/webhooks/"
    r"(?P<id>\d+)/(?P<token>[A-Za-z0-9._-]+)/?$",
    re.IGNORECASE,
)
_CALLSIGN_PERSONAL_RE = re.compile(r"^[A-Z0-9]{3}-[A-Z0-9]{3}$")
_CALLSIGN_SQUADRON_RE = re.compile(r"^[A-Z0-9]{4}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{2,}$")


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return to_iso(utcnow())


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _max_ts(a: Optional[str], b: Optional[str]) -> Optional[str]:
    if not a:
        return b
    if not b:
        return a
    return b if b > a else a


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def normalize_callsign(value: Any) -> str:
    """Normalise a carrier callsign: ``v3gn1h`` -> ``V3G-N1H``."""
    if not value:
        return ""
    text = str(value).strip().upper().replace(" ", "")
    if not text:
        return ""
    if "-" not in text and len(text) == 6 and text.isalnum():
        text = f"{text[:3]}-{text[3:]}"
    return text


def classify_callsign(callsign: str) -> str:
    """Return ``personal`` / ``squadron`` / ``unknown`` by callsign shape."""
    text = normalize_callsign(callsign)
    if _CALLSIGN_PERSONAL_RE.match(text):
        return "personal"
    if _CALLSIGN_SQUADRON_RE.match(text):
        return "squadron"
    return "unknown"


def type_from_event(entry: Dict[str, Any]) -> Optional[str]:
    """Extract personal/squadron from ``CarrierType`` or ``StationType``.

    ``StationType`` is only trusted for the explicit ``SquadronCarrier`` value:
    the game writes ``FleetCarrier`` for squadron carriers too, so it cannot be
    used to classify a carrier as personal.
    """
    value = entry.get("CarrierType")
    if isinstance(value, str) and value:
        low = value.lower()
        if "squadron" in low:
            return "squadron"
        if "fleetcarrier" in low or "fleet" in low:
            return "personal"
    station_type = entry.get("StationType")
    if station_type == "SquadronCarrier":
        return "squadron"
    return None


def is_carrier_station(entry: Dict[str, Any]) -> bool:
    station_type = entry.get("StationType")
    if station_type in CARRIER_STATION_TYPES:
        return True
    return False


def carrier_id_from_event(entry: Dict[str, Any]) -> Optional[int]:
    for key in ("CarrierID", "MarketID"):
        value = entry.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def decode_hex_name(value: Any) -> Optional[str]:
    """Decode a hex-encoded UTF-8 carrier name from CAPI."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text or not _HEX_RE.match(text) or len(text) % 2:
        return None
    try:
        decoded = bytes.fromhex(text).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if not decoded or any(ord(ch) < 32 for ch in decoded):
        return None
    return decoded


def escape_markdown(text: str) -> str:
    """Escape Discord markdown special characters (but keep <t:...> timestamps)."""
    if not text:
        return ""
    out = []
    for ch in text:
        if ch in "\\*_~`|":
            out.append("\\")
        out.append(ch)
    return "".join(out)


def truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def new_state() -> Dict[str, Any]:
    return {
        "schema": SCHEMA,
        "instance_id": os.urandom(8).hex(),
        "publisher": "",
        "webhook": {"url": "", "webhook_id": ""},
        "carriers": {},
        "orphan_locations": {},
        "orphan_pending": {},
        "last_event_ts": None,
        "last_scan_at": None,
        "last_error": None,
    }


def ensure_state(state: Dict[str, Any]) -> Dict[str, Any]:
    """Fill in missing keys of an older/partial state file."""
    base = new_state()
    for key, value in base.items():
        if key not in state:
            state[key] = value
    state["schema"] = SCHEMA
    for key in ("carriers", "orphan_locations", "orphan_pending"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    if not isinstance(state.get("webhook"), dict):
        state["webhook"] = {"url": "", "webhook_id": ""}
    for c in state["carriers"].values():
        _ensure_carrier_defaults(c)
    return state


def _ensure_carrier_defaults(c: Dict[str, Any]) -> None:
    c.setdefault("carrier_id", None)
    c.setdefault("callsign", "")
    c.setdefault("name", "")
    c.setdefault("type", "unknown")
    c.setdefault("type_confirmed", False)
    c.setdefault("enabled", True)
    c.setdefault("publish", True)
    c.setdefault("publish_user", False)
    c.setdefault("owner_cmdr", "")
    c.setdefault("location", None)
    c.setdefault("pending_jump", None)
    c.setdefault("decommissioned", False)
    c.setdefault("history", [])
    if not isinstance(c.get("history"), list):
        c["history"] = []
    c.setdefault(
        "discord",
        {
            "message_id": None,
            "webhook_id": None,
            "content_hash": None,
            "created_at": None,
            "last_edit_at": None,
        },
    )
    c.setdefault("meta", {})
    c["meta"].setdefault("last_event_at", None)
    c["meta"].setdefault("last_capi_at", None)


def new_carrier(
    carrier_id: Optional[int],
    callsign: str = "",
    name: str = "",
    ctype: Optional[str] = None,
    cmdr: str = "",
    publish_squadron: bool = True,
    type_confirmed: Optional[bool] = None,
) -> Dict[str, Any]:
    callsign = normalize_callsign(callsign)
    resolved_type = ctype or classify_callsign(callsign)
    if type_confirmed is None:
        type_confirmed = ctype is not None
    c = {
        "carrier_id": carrier_id,
        "callsign": callsign,
        "name": name or "",
        "type": resolved_type,
        "type_confirmed": bool(type_confirmed),
        "enabled": True,
        "publish": True if resolved_type != "squadron" else bool(publish_squadron),
        "publish_user": False,
        "owner_cmdr": cmdr or "",
        "location": None,
        "pending_jump": None,
        "decommissioned": False,
        "history": [],
        "discord": {
            "message_id": None,
            "webhook_id": None,
            "content_hash": None,
            "created_at": None,
            "last_edit_at": None,
        },
        "meta": {"last_event_at": None, "last_capi_at": None},
    }
    return c


def get_carrier(state: Dict[str, Any], carrier_id: Any) -> Optional[Dict[str, Any]]:
    try:
        key = str(int(carrier_id))
    except (TypeError, ValueError):
        return None
    return state.get("carriers", {}).get(key)


def upsert_carrier(
    state: Dict[str, Any],
    carrier_id: Optional[int],
    callsign: str = "",
    name: str = "",
    ctype: Optional[str] = None,
    cmdr: str = "",
    publish_squadron: bool = True,
    ctype_confirmed: bool = True,
) -> Dict[str, Any]:
    if carrier_id is None:
        raise ValueError("carrier_id is required")
    key = str(int(carrier_id))
    c = state["carriers"].get(key)
    if c is None:
        c = new_carrier(
            carrier_id, callsign, name, ctype, cmdr, publish_squadron,
            type_confirmed=(ctype_confirmed if ctype else None),
        )
        state["carriers"][key] = c
        return c

    _ensure_carrier_defaults(c)
    callsign = normalize_callsign(callsign)
    if callsign and callsign != c.get("callsign"):
        c["callsign"] = callsign
        if not c.get("type_confirmed") and not ctype:
            guess = classify_callsign(callsign)
            if guess != "unknown":
                c["type"] = guess
                if guess == "squadron" and not publish_squadron:
                    c["publish"] = False
    if name and name != c.get("name"):
        c["name"] = name
    if ctype:
        # Do not downgrade a confirmed type with an ambiguous StationType hint.
        downgrade = (
            c.get("type_confirmed")
            and not ctype_confirmed
            and ctype != c.get("type")
        )
        if not downgrade:
            if ctype != c.get("type"):
                c["type"] = ctype
                if ctype == "squadron" and not publish_squadron:
                    c["publish"] = False
            if ctype_confirmed:
                c["type_confirmed"] = True
    if cmdr and not c.get("owner_cmdr"):
        c["owner_cmdr"] = cmdr
    return c


def is_publishable(c: Dict[str, Any]) -> bool:
    return bool(c.get("enabled", True) and c.get("publish", True) and c.get("callsign"))


# ---------------------------------------------------------------------------
# Journal event ingestion
# ---------------------------------------------------------------------------

def _touch_meta(c: Dict[str, Any], ts: str) -> None:
    meta = c.setdefault("meta", {})
    previous = parse_iso(meta.get("last_event_at"))
    current = parse_iso(ts)
    if current is not None and (previous is None or current > previous):
        meta["last_event_at"] = ts


def _push_history(
    c: Dict[str, Any],
    frm: str,
    to: str,
    at: Optional[str],
    source: str,
    confirmed: bool,
) -> bool:
    if not frm or not to or frm == to:
        return False
    history: List[Dict[str, Any]] = c.setdefault("history", [])
    at = at or now_iso()
    if history:
        last = history[-1]
        last_at = parse_iso(last.get("at"))
        cur_at = parse_iso(at)
        if last_at and cur_at and cur_at < last_at:
            return False
        if last.get("to") == to:
            if last.get("source") == "predicted" and not last.get("confirmed"):
                last.update({"at": at, "source": source, "confirmed": confirmed})
                return True
            if last_at and cur_at and abs((cur_at - last_at).total_seconds()) < 3600:
                return False
        if last.get("source") == "predicted" and not last.get("confirmed"):
            history.pop()
    history.append(
        {
            "from": frm,
            "to": to,
            "at": at,
            "source": source,
            "confirmed": bool(confirmed),
        }
    )
    del history[:-MAX_HISTORY]
    return True


def _set_location(
    c: Dict[str, Any],
    system: Optional[str],
    system_address: Optional[int],
    body_id: Optional[int],
    at: Optional[str],
    source: str,
    confirmed: bool = True,
    push_history: bool = True,
) -> bool:
    if not system:
        return False
    at = at or now_iso()
    changed = False
    loc = c.get("location")
    prev = loc.get("system") if isinstance(loc, dict) else None

    # Never let a stale (e.g. journal catch-up) event overwrite newer state.
    if isinstance(loc, dict):
        existing_at = parse_iso(loc.get("updated_at"))
        incoming_at = parse_iso(at)
        if existing_at and incoming_at and incoming_at < existing_at:
            pending = c.get("pending_jump")
            if pending and pending.get("system") == system:
                c["pending_jump"] = None
                return True
            return False

    if prev != system:
        if prev and push_history:
            if _push_history(c, prev, system, at, source, confirmed):
                changed = True
        c["location"] = {
            "system": system,
            "system_address": system_address,
            "body_id": body_id,
            "source": source,
            "updated_at": at,
        }
        changed = True
    else:
        if not isinstance(loc, dict):
            loc = {}
            c["location"] = loc
        meaningful = False
        if system_address is not None and loc.get("system_address") != system_address:
            loc["system_address"] = system_address
            meaningful = True
        if body_id is not None and loc.get("body_id") != body_id:
            loc["body_id"] = body_id
            meaningful = True
        if loc.get("source") != source:
            loc["source"] = source
            meaningful = True
        if meaningful:
            if at and (not loc.get("updated_at") or at > loc.get("updated_at")):
                loc["updated_at"] = at
            changed = True
        # Confirm a previous prediction for this system.
        history = c.get("history") or []
        if history:
            last = history[-1]
            if (
                last.get("source") == "predicted"
                and not last.get("confirmed")
                and last.get("to") == system
            ):
                last.update({"at": at or last.get("at"), "source": source, "confirmed": True})
                changed = True

    # Arrival clears a pending jump to the same system.
    pending = c.get("pending_jump")
    if pending and pending.get("system") == system:
        c["pending_jump"] = None
        changed = True
    return changed


def _apply_orphans(state: Dict[str, Any], c: Dict[str, Any]) -> bool:
    key = str(c.get("carrier_id"))
    changed = False
    loc = state.get("orphan_locations", {}).pop(key, None)
    if loc:
        if _set_location(
            c,
            loc.get("system"),
            loc.get("system_address"),
            loc.get("body_id"),
            loc.get("at"),
            "carrierlocation",
        ):
            changed = True
    pending = state.get("orphan_pending", {}).pop(key, None)
    if pending and not c.get("pending_jump"):
        c["pending_jump"] = pending
        changed = True
    return changed


def _event_ts(entry: Dict[str, Any]) -> str:
    ts = entry.get("timestamp")
    return ts if isinstance(ts, str) and ts else now_iso()


def apply_event(
    state: Dict[str, Any],
    entry: Dict[str, Any],
    cmdr: str = "",
    publish_squadron: bool = True,
) -> Set[str]:
    """Apply one journal event to the state.  Returns changed carrier ids."""
    changed: Set[str] = set()
    if not isinstance(entry, dict):
        return changed
    ev = entry.get("event")
    if ev not in HANDLED_EVENTS:
        return changed
    ts = _event_ts(entry)
    state["last_event_ts"] = _max_ts(state.get("last_event_ts"), ts)

    if ev in ("Docked", "Location"):
        if not is_carrier_station(entry):
            return changed
        cid = carrier_id_from_event(entry)
        if cid is None:
            return changed
        c = get_carrier(state, cid)
        if c is None:
            # Docking at an arbitrary (possibly foreign) carrier must not add it
            # to the registry; only known/own carriers are tracked.
            return changed
        upsert_carrier(
            state, cid, callsign="", name="",
            ctype=type_from_event(entry),
            cmdr=cmdr, publish_squadron=publish_squadron,
            ctype_confirmed=bool(entry.get("CarrierType")),
        )
        _touch_meta(c, ts)
        if _set_location(
            c,
            entry.get("StarSystem"),
            entry.get("SystemAddress"),
            entry.get("BodyID"),
            ts,
            "journal",
        ):
            changed.add(str(cid))
        if _apply_orphans(state, c):
            changed.add(str(cid))
        changed.add(str(cid))
        return changed

    cid = carrier_id_from_event(entry)
    if cid is None:
        return changed

    if ev == "CarrierBuy":
        c = upsert_carrier(
            state, cid,
            callsign=entry.get("Callsign", ""),
            name=entry.get("Name", ""),
            ctype=type_from_event(entry),
            cmdr=cmdr,
            publish_squadron=publish_squadron,
            ctype_confirmed=bool(entry.get("CarrierType")),
        )
        _touch_meta(c, ts)
        if _set_location(
            c,
            entry.get("Location") or entry.get("StarSystem"),
            entry.get("SystemAddress"),
            None,
            ts,
            "journal",
        ):
            changed.add(str(cid))
        if _apply_orphans(state, c):
            changed.add(str(cid))
        changed.add(str(cid))
        return changed

    if ev == "CarrierStats":
        c = upsert_carrier(
            state, cid,
            callsign=entry.get("Callsign", ""),
            name=entry.get("Name", ""),
            ctype=type_from_event(entry),
            cmdr=cmdr,
            publish_squadron=publish_squadron,
            ctype_confirmed=bool(entry.get("CarrierType")),
        )
        _touch_meta(c, ts)
        if _apply_orphans(state, c):
            changed.add(str(cid))
        # CarrierStats itself does not carry a location; CAPI will follow.
        changed.add(str(cid))
        return changed

    if ev == "CarrierNameChanged":
        c = upsert_carrier(
            state, cid,
            callsign=entry.get("Callsign", ""),
            name=entry.get("Name", ""),
            ctype=type_from_event(entry),
            cmdr=cmdr,
            publish_squadron=publish_squadron,
            ctype_confirmed=bool(entry.get("CarrierType")),
        )
        _touch_meta(c, ts)
        changed.add(str(cid))
        return changed

    if ev == "CarrierJumpRequest":
        pending = {
            "system": entry.get("SystemName") or "",
            "system_address": entry.get("SystemAddress"),
            "body": entry.get("Body") or "",
            "body_id": entry.get("BodyID"),
            "departure_at": entry.get("DepartureTime"),
            "requested_at": ts,
            "unknown_time": not bool(entry.get("DepartureTime")),
            "in_transit_notified": False,
        }
        c = get_carrier(state, cid)
        if c is None:
            state.setdefault("orphan_pending", {})[str(cid)] = pending
            return changed
        previous = c.get("pending_jump")
        if previous and not previous.get("unknown_time"):
            previous_at = parse_iso(previous.get("requested_at"))
            current_at = parse_iso(ts)
            if previous_at and current_at and current_at < previous_at:
                return changed
        c["pending_jump"] = pending
        _touch_meta(c, ts)
        ctype = type_from_event(entry)
        if ctype and entry.get("CarrierType"):
            c["type"] = ctype
            c["type_confirmed"] = True
        changed.add(str(cid))
        return changed

    if ev == "CarrierJumpCancelled":
        c = get_carrier(state, cid)
        if c is not None:
            pending = c.get("pending_jump")
            if pending and not pending.get("unknown_time"):
                pending_at = parse_iso(pending.get("requested_at"))
                current_at = parse_iso(ts)
                if pending_at and current_at and current_at < pending_at:
                    return changed
            c["pending_jump"] = None
            _touch_meta(c, ts)
            changed.add(str(cid))
        state.get("orphan_pending", {}).pop(str(cid), None)
        return changed

    if ev == "CarrierJump":
        c = get_carrier(state, cid)
        if c is None:
            return changed
        upsert_carrier(
            state, cid, callsign="", name="",
            ctype=type_from_event(entry),
            cmdr=cmdr, publish_squadron=publish_squadron,
            ctype_confirmed=bool(entry.get("CarrierType")),
        )
        _touch_meta(c, ts)
        if _set_location(
            c,
            entry.get("StarSystem"),
            entry.get("SystemAddress"),
            entry.get("BodyID"),
            ts,
            "journal",
        ):
            changed.add(str(cid))
        if _apply_orphans(state, c):
            changed.add(str(cid))
        changed.add(str(cid))
        return changed

    if ev == "CarrierLocation":
        c = get_carrier(state, cid)
        if c is None:
            state.setdefault("orphan_locations", {})[str(cid)] = {
                "system": entry.get("StarSystem"),
                "system_address": entry.get("SystemAddress"),
                "body_id": entry.get("BodyID"),
                "at": ts,
            }
            return changed
        upsert_carrier(
            state, cid, callsign="", name="",
            ctype=type_from_event(entry),
            cmdr=cmdr, publish_squadron=publish_squadron,
            ctype_confirmed=bool(entry.get("CarrierType")),
        )
        _touch_meta(c, ts)
        if _set_location(
            c,
            entry.get("StarSystem"),
            entry.get("SystemAddress"),
            entry.get("BodyID"),
            ts,
            "carrierlocation",
        ):
            changed.add(str(cid))
        changed.add(str(cid))
        return changed

    if ev == "CarrierDecommission":
        c = get_carrier(state, cid)
        if c is not None:
            c["decommissioned"] = True
            _touch_meta(c, ts)
            changed.add(str(cid))
        return changed

    if ev == "CarrierCancelDecommission":
        c = get_carrier(state, cid)
        if c is not None:
            c["decommissioned"] = False
            _touch_meta(c, ts)
            changed.add(str(cid))
        return changed

    return changed


# ---------------------------------------------------------------------------
# CAPI
# ---------------------------------------------------------------------------

def merge_capi(
    state: Dict[str, Any],
    data: Dict[str, Any],
    publish_squadron: bool = True,
) -> Optional[str]:
    """Merge a CAPI ``/fleetcarrier`` response.  Returns carrier key or None."""
    if not isinstance(data, dict):
        return None
    name_info = data.get("name") or {}
    callsign = normalize_callsign(name_info.get("callsign") or "")
    if not callsign:
        return None
    name = decode_hex_name(name_info.get("filteredVanityName")) or decode_hex_name(
        name_info.get("vanityName")
    ) or ""

    cid: Optional[int] = None
    market = data.get("market") or {}
    if isinstance(market, dict) and market.get("id") is not None:
        try:
            cid = int(market["id"])
        except (TypeError, ValueError):
            cid = None
    if cid is None:
        for key, carrier in state.get("carriers", {}).items():
            if normalize_callsign(carrier.get("callsign")) == callsign:
                try:
                    cid = int(key)
                except ValueError:
                    cid = None
                break
    if cid is None:
        return None

    c = upsert_carrier(
        state, cid, callsign=callsign, name=name, ctype="personal",
        cmdr="", publish_squadron=publish_squadron,
    )
    c["meta"]["last_capi_at"] = now_iso()

    current = data.get("currentStarSystem")
    if isinstance(current, str) and current:
        _set_location(c, current, None, None, now_iso(), "capi", push_history=False)

    itinerary = data.get("itinerary") or {}
    completed = [x for x in (itinerary.get("completed") or []) if isinstance(x, dict)]
    capi_history: List[Dict[str, Any]] = []
    for prev, cur in zip(completed, completed[1:]):
        frm = prev.get("starsystem")
        to = cur.get("starsystem")
        at = cur.get("arrivalTime") or cur.get("departureTime") or now_iso()
        if frm and to and frm != to:
            capi_history.append(
                {"from": frm, "to": to, "at": at, "source": "capi", "confirmed": True}
            )
    if capi_history:
        capi_history = capi_history[-MAX_HISTORY:]
        last_at = parse_iso(capi_history[-1].get("at")) or utcnow()
        extra = []
        current = data.get("currentStarSystem")
        for h in c.get("history") or []:
            h_at = parse_iso(h.get("at"))
            if not h_at or h_at <= last_at:
                continue
            if h.get("source") == "predicted" and not h.get("confirmed"):
                # The prediction is only kept if CAPI confirms the destination;
                # a cancelled/wrong prediction is dropped.
                if not current or h.get("to") != current:
                    continue
            if h.get("to") == capi_history[-1].get("to"):
                continue
            extra.append(h)
        c["history"] = (capi_history + extra)[-MAX_HISTORY:]

    current_jump = itinerary.get("currentJump")
    if isinstance(current_jump, str) and current_jump:
        if not c.get("pending_jump"):
            c["pending_jump"] = {
                "system": current_jump,
                "system_address": None,
                "body": "",
                "body_id": None,
                "departure_at": None,
                "requested_at": now_iso(),
                "unknown_time": True,
                "in_transit_notified": False,
            }

    c["capi"] = {
        "fuel": data.get("fuel"),
        "state": data.get("state"),
        "docking_access": data.get("dockingAccess"),
        "balance": data.get("balance"),
        "total_distance_jumped_ly": itinerary.get("totalDistanceJumpedLY"),
    }
    return str(cid)


# ---------------------------------------------------------------------------
# Predictions
# ---------------------------------------------------------------------------

def pending_deadline(c: Dict[str, Any]) -> Optional[datetime]:
    pending = c.get("pending_jump")
    if not pending or pending.get("unknown_time") or not pending.get("departure_at"):
        return None
    return parse_iso(pending.get("departure_at"))


def apply_prediction(
    state: Dict[str, Any],
    carrier_id: Any,
    arrival_delay: int = 120,
    now: Optional[datetime] = None,
) -> bool:
    """Apply a scheduled jump once ``departure + delay`` has passed."""
    c = get_carrier(state, carrier_id)
    if c is None:
        return False
    pending = c.get("pending_jump")
    if not pending or pending.get("unknown_time"):
        return False
    departure = parse_iso(pending.get("departure_at"))
    if departure is None:
        return False
    now = now or utcnow()
    if now < departure + timedelta(seconds=max(0, int(arrival_delay))):
        return False
    if now - departure > timedelta(hours=24):
        c["pending_jump"] = None
        return True
    dest = pending.get("system")
    if not dest:
        c["pending_jump"] = None
        return True
    changed = _set_location(
        c,
        dest,
        pending.get("system_address"),
        pending.get("body_id"),
        to_iso(departure + timedelta(seconds=max(0, int(arrival_delay)))),
        "predicted",
        confirmed=False,
    )
    c["pending_jump"] = None
    return changed


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _fmt_dt(dt: datetime, mode: str) -> str:
    if mode == "discord":
        return f"<t:{int(dt.timestamp())}:f>"
    if mode == "local":
        return dt.astimezone().strftime("%d.%m.%Y %H:%M")
    return dt.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M") + " UTC"


def _fmt_time(dt: datetime, mode: str) -> str:
    if mode == "discord":
        return f"<t:{int(dt.timestamp())}:t>"
    if mode == "local":
        return dt.astimezone().strftime("%H:%M")
    return dt.astimezone(timezone.utc).strftime("%H:%M") + " (UTC)"


def _fmt_iso_dt(value: Any, mode: str) -> str:
    dt = parse_iso(value)
    return _fmt_dt(dt, mode) if dt else "—"


def status_text(
    c: Dict[str, Any],
    now: Optional[datetime] = None,
    mode: str = "utc",
    arrival_delay: int = 120,
    stale_hours: int = 48,
) -> str:
    now = now or utcnow()
    if c.get("decommissioned"):
        return "Носитель выводится из эксплуатации"

    pending = c.get("pending_jump")
    if pending:
        dest = pending.get("system") or "неизвестно"
        if pending.get("unknown_time"):
            return f"Запланирован прыжок в {dest} (время неизвестно)"
        departure = parse_iso(pending.get("departure_at"))
        if departure:
            arrival = departure + timedelta(seconds=max(0, int(arrival_delay)))
            if now < departure:
                return (
                    f"Ожидается отправление в систему {dest} "
                    f"в {_fmt_time(departure, mode)}"
                )
            return f"В пути в систему {dest}, прибытие ~{_fmt_time(arrival, mode)}"

    location = c.get("location")
    if not isinstance(location, dict) or not location.get("system"):
        return "Нет данных — откройте управление носителем в игре"

    text = "Отправление не ожидается"
    updated = parse_iso(location.get("updated_at"))
    last_seen = updated
    meta = c.get("meta") or {}
    for key in ("last_event_at", "last_capi_at"):
        meta_ts = parse_iso(meta.get(key))
        if meta_ts and (last_seen is None or meta_ts > last_seen):
            last_seen = meta_ts
    if last_seen and stale_hours > 0:
        if now - last_seen > timedelta(hours=stale_hours):
            text += f" · данные от {_fmt_dt(last_seen, mode)}"
    return text


def _carrier_title(c: Dict[str, Any], show_type: bool) -> Tuple[str, str]:
    callsign = c.get("callsign") or "—"
    name = c.get("name") or callsign
    if show_type and c.get("type") == "squadron":
        name = f"{name} · эскадренный"
    return name, callsign


def _carrier_line(c: Dict[str, Any], show_type: bool) -> str:
    name, callsign = _carrier_title(c, False)
    base = callsign if not c.get("name") or name == callsign else f"{name} / {callsign}"
    if show_type and c.get("type") == "squadron":
        base += " (эскадренный)"
    return base


def _history_lines(c: Dict[str, Any], mode: str, limit: int) -> List[str]:
    history = list(c.get("history") or [])[-max(1, int(limit)):]
    lines: List[str] = []
    for h in reversed(history):
        frm = h.get("from") or ""
        to = h.get("to") or "—"
        base = f"Прыжок из {frm} в {to}" if frm else f"Прыжок в {to}"
        at = h.get("at")
        if at:
            base += f" — {_fmt_iso_dt(at, mode)}"
        if h.get("source") == "predicted" and not h.get("confirmed"):
            base += " (прогноз)"
        lines.append("• " + base)
    return lines


def _opts(opts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    opts = opts or {}
    return {
        "mode": opts.get("time_mode", "utc"),
        "style": opts.get("style", "embed"),
        "history_len": int(opts.get("history_len", 3) or 3),
        "publisher": opts.get("publisher", "") or "",
        "arrival_delay": int(opts.get("arrival_delay", 120) or 0),
        "stale_hours": int(opts.get("stale_hours", 48) or 0),
        "show_type": bool(opts.get("show_type", True)),
        "lang": opts.get("lang", "ru"),
    }


def render_text(c: Dict[str, Any], now: Optional[datetime] = None, opts: Optional[Dict[str, Any]] = None) -> str:
    o = _opts(opts)
    now = now or utcnow()
    location = c.get("location") or {}
    system = location.get("system") or "нет данных"
    status = status_text(c, now, o["mode"], o["arrival_delay"], o["stale_hours"])
    lines = [
        f"Флотоносец: {escape_markdown(_carrier_line(c, o['show_type']))}",
        f"Текущее местоположение: {escape_markdown(system)}",
        f"Текущий статус: {escape_markdown(status)}",
        "",
        "Последние действия:",
    ]
    hist = _history_lines(c, o["mode"], o["history_len"])
    if hist:
        lines.extend(escape_markdown(line) for line in hist)
    else:
        lines.append("• —")
    return truncate("\n".join(lines), 2000)


def _latest_data_time(c: Dict[str, Any]) -> Optional[datetime]:
    """Timestamp of the last actual data change (used for stable rendering)."""
    location = c.get("location") or {}
    candidates = [parse_iso(location.get("updated_at"))]
    pending = c.get("pending_jump") or {}
    candidates.append(parse_iso(pending.get("requested_at")))
    values = [value for value in candidates if value is not None]
    if values:
        return max(values)
    meta = c.get("meta") or {}
    return parse_iso(meta.get("last_event_at"))


def render_embed(c: Dict[str, Any], now: Optional[datetime] = None, opts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    o = _opts(opts)
    now = now or utcnow()
    data_time = _latest_data_time(c) or now
    name, callsign = _carrier_title(c, False)
    location = c.get("location") or {}
    system = location.get("system") or "нет данных"
    status = status_text(c, now, o["mode"], o["arrival_delay"], o["stale_hours"])
    hist = _history_lines(c, o["mode"], o["history_len"])
    history_text = "\n".join(hist) if hist else "—"

    if c.get("decommissioned"):
        color = COLOR_ERROR
    elif c.get("pending_jump"):
        color = COLOR_PENDING
    elif not location:
        color = COLOR_UNKNOWN
    else:
        color = COLOR_IDLE

    footer_parts = [f"Обновлено {_fmt_dt(data_time, o['mode'])}"]
    if o["publisher"]:
        footer_parts.append(o["publisher"])
    footer_parts.append(f"FCW {VERSION}")

    return {
        "author": {"name": truncate(f"Флотоносец {callsign}", 256)},
        "title": truncate(name, 256),
        "color": color,
        "fields": [
            {
                "name": "📍 Текущее местоположение",
                "value": truncate(escape_markdown(system), 1024),
                "inline": False,
            },
            {
                "name": "🕒 Текущий статус",
                "value": truncate(escape_markdown(status), 1024),
                "inline": False,
            },
            {
                "name": "🧭 Последние действия",
                "value": truncate(escape_markdown(history_text), 1024),
                "inline": False,
            },
        ],
        "footer": {"text": truncate(" · ".join(footer_parts), 2048)},
        "timestamp": to_iso(data_time),
    }


def build_payload(
    c: Dict[str, Any],
    now: Optional[datetime] = None,
    opts: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not c.get("callsign"):
        return None
    o = _opts(opts)
    if o["style"] == "text":
        return {"content": render_text(c, now, o), "allowed_mentions": {"parse": []}}
    embed = render_embed(c, now, o)
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def payload_hash(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Webhook / Discord
# ---------------------------------------------------------------------------

def normalize_webhook_url(value: Any) -> Optional[str]:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if "?" in text:
        text = text.split("?", 1)[0]
    match = _WEBHOOK_RE.match(text)
    if not match:
        return None
    return f"https://discord.com/api/webhooks/{match.group('id')}/{match.group('token')}"


def webhook_id(url: str) -> str:
    match = _WEBHOOK_RE.match(url or "")
    return match.group("id") if match else ""


class DiscordError(Exception):
    def __init__(self, message: str, status: int = 0, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class AuthError(DiscordError):
    pass


class NotFound(DiscordError):
    pass


class RateLimited(DiscordError):
    def __init__(self, retry_after: float):
        super().__init__(f"rate limited ({retry_after:.1f}s)", 429, True)
        self.retry_after = retry_after


class DiscordClient:
    """Minimal Discord webhook client with rate-limit handling."""

    def __init__(self, url: str, session: Any = None, timeout: float = 10.0, min_interval: float = 2.0):
        self.url = normalize_webhook_url(url) or url
        if session is None:
            import requests  # imported lazily so tests can inject a fake session
            session = requests.Session()
        self.session = session
        self.timeout = timeout
        self.min_interval = max(0.0, float(min_interval))
        self._last_request = 0.0

    def _wait_rate_limit(self) -> None:
        if self.min_interval <= 0:
            return
        delta = self._last_request + self.min_interval - time.time()
        if delta > 0:
            time.sleep(delta)

    def _request(self, method: str, path: str = "", payload: Any = None, params: Any = None) -> Any:
        url = self.url.rstrip("/") + path
        attempts = 0
        while True:
            attempts += 1
            self._wait_rate_limit()
            try:
                response = self.session.request(
                    method, url, json=payload, params=params, timeout=self.timeout
                )
            except Exception as exc:  # requests.RequestException and friends
                raise DiscordError(str(exc), retryable=True) from exc
            self._last_request = time.time()

            status = int(getattr(response, "status_code", 0) or 0)
            if status == 429:
                retry_after = 1.0
                try:
                    body = response.json()
                    retry_after = float(body.get("retry_after", 1.0))
                except Exception:
                    pass
                if attempts <= 5:
                    time.sleep(max(1.0, retry_after))
                    continue
                raise RateLimited(retry_after)
            if status in (401, 403):
                raise AuthError(f"Discord auth error ({status})", status)
            if status == 404:
                raise NotFound("Discord message/webhook not found", status)
            if 500 <= status < 600:
                if attempts <= 3:
                    time.sleep(2 ** (attempts - 1))
                    continue
                raise DiscordError(f"Discord server error ({status})", status, True)
            if status >= 400:
                body = ""
                try:
                    body = response.text[:300]
                except Exception:
                    pass
                raise DiscordError(f"Discord error {status}: {body}", status)
            return response

    def create(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        response = self._request("POST", payload=payload, params={"wait": "true"})
        try:
            return response.json()
        except Exception as exc:
            raise DiscordError("Discord returned invalid JSON") from exc

    def edit(self, message_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        response = self._request("PATCH", f"/messages/{message_id}", payload=payload)
        try:
            return response.json()
        except Exception:
            return {}

    def delete(self, message_id: str) -> None:
        self._request("DELETE", f"/messages/{message_id}")

    def validate(self) -> Dict[str, Any]:
        response = self._request("GET")
        try:
            return response.json()
        except Exception:
            return {}

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Journal scanning
# ---------------------------------------------------------------------------

def journal_dir_default() -> str:
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, "Saved Games", "Frontier Developments", "Elite Dangerous"),
        os.path.join(home, ".local", "share", "Frontier Developments", "Elite Dangerous"),
    ]
    for path in candidates:
        if os.path.isdir(path):
            return path
    return candidates[0]


def list_journal_files(journal_dir: str, days: int = 30) -> List[str]:
    if not journal_dir or not os.path.isdir(journal_dir):
        return []
    cutoff = utcnow().timestamp() - max(1, int(days)) * 86400
    files = []
    try:
        names = os.listdir(journal_dir)
    except OSError:
        return []
    for name in names:
        if not _JOURNAL_RE.match(name):
            continue
        path = os.path.join(journal_dir, name)
        try:
            if os.path.getmtime(path) >= cutoff:
                files.append(path)
        except OSError:
            continue
    files.sort(key=lambda p: os.path.getmtime(p))
    return files


def scan_journals(
    state: Dict[str, Any],
    journal_dir: str,
    days: int = 30,
    publish_squadron: bool = True,
    cmdr: str = "",
    stop: Any = None,
    lock: Any = None,
) -> int:
    """Replay carrier events from recent journal files.  Returns event count."""
    processed = 0
    min_ts = state.get("last_event_ts")
    for path in list_journal_files(journal_dir, days):
        if stop is not None and stop():
            break
        try:
            handle = open(path, "r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                if stop is not None and stop():
                    break
                line = line.strip()
                if not line or '"event"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("event") not in HANDLED_EVENTS:
                    continue
                ts = entry.get("timestamp")
                if min_ts and isinstance(ts, str) and ts < min_ts:
                    continue
                if lock is not None:
                    with lock:
                        apply_event(state, entry, cmdr=cmdr, publish_squadron=publish_squadron)
                else:
                    apply_event(state, entry, cmdr=cmdr, publish_squadron=publish_squadron)
                processed += 1
    state["last_scan_at"] = now_iso()
    return processed
