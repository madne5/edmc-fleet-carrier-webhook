# -*- coding: utf-8 -*-
"""Fleet Carrier Webhook — EDMarketConnector plugin.

Reads fleet carrier events from Elite Dangerous journals (and the CAPI data
EDMC already fetches), renders one Discord message per carrier and keeps that
message edited in place.

Install: put this folder into
``%LOCALAPPDATA%\\EDMarketConnector\\plugins`` and configure the webhook in
EDMC -> Settings -> Fleet Carrier Webhook.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import tkinter as tk
from datetime import datetime, timedelta
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional, Set

try:
    import requests  # noqa: F401  (EDMC bundles requests; imported by the core client)
except Exception:  # pragma: no cover - only relevant outside EDMC
    requests = None  # type: ignore

try:
    from config import appname, config
except Exception:  # pragma: no cover - allows importing this file for tests
    appname = "EDMarketConnector"
    config = None  # type: ignore

try:
    import myNotebook as nb
except Exception:  # pragma: no cover
    nb = None  # type: ignore

try:
    import plug
except Exception:  # pragma: no cover
    plug = None  # type: ignore

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import fcw_core as core  # noqa: E402

PLUGIN_NAME = "Fleet Carrier Webhook"
PLUGIN_DIR_NAME = os.path.basename(_HERE)
VERSION = core.VERSION

logger = logging.getLogger(f"{appname}.{PLUGIN_DIR_NAME}")
if not logger.hasHandlers():
    logger.setLevel(logging.INFO)
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    logger.addHandler(_handler)

DEFAULTS: Dict[str, Any] = {
    "fcw_webhook_url": "",
    "fcw_enabled": True,
    "fcw_publish_squadron": True,
    "fcw_history_len": 3,
    "fcw_time_mode": "utc",
    "fcw_style": "embed",
    "fcw_lang": "ru",
    "fcw_predict": True,
    "fcw_arrival_delay": 120,
    "fcw_stale_hours": 48,
    "fcw_min_interval": "2.0",
    "fcw_debounce": "3.0",
    "fcw_scan_days": 30,
    "fcw_ignore_beta": True,
    "fcw_delete_on_remove": True,
    "fcw_journal_dir": "",
    "fcw_state_path": "",
}

EDIT_DEBOUNCE_DEFAULT = 3.0
EDIT_MIN_INTERVAL_DEFAULT = 2.0
PER_CARD_INTERVAL = 10.0


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _cfg_get_str(key: str, default: str = "") -> str:
    if config is None:
        return str(DEFAULTS.get(key, default))
    try:
        value = config.get_str(key, default)
    except TypeError:
        try:
            value = config.get_str(key)
        except Exception:
            return default
    except Exception:
        return default
    return value if isinstance(value, str) and value else default


def _cfg_get_int(key: str, default: int = 0) -> int:
    if config is None:
        return default
    try:
        value = config.get_int(key, default)
    except TypeError:
        try:
            value = config.get_int(key)
        except Exception:
            return default
    except Exception:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _cfg_get_bool(key: str, default: bool = False) -> bool:
    if config is None:
        return default
    try:
        value = config.get_bool(key, default)
    except TypeError:
        try:
            value = config.get_bool(key)
        except Exception:
            return default
    except Exception:
        return default
    return bool(value)


def _cfg_set(key: str, value: Any) -> None:
    if config is None:
        return
    try:
        config.set(key, value)
    except Exception:
        logger.exception("Failed to save config key %s", key)


def _cfg_save() -> None:
    if config is None:
        return
    save = getattr(config, "save", None)
    if callable(save):
        try:
            save()
        except Exception:
            logger.exception("Failed to save EDMC config")


def _safe_url(url: str) -> str:
    if not url:
        return ""
    webhook = core.normalize_webhook_url(url) or ""
    if not webhook:
        return url[:24] + "…"
    return f".../webhooks/{core.webhook_id(webhook)}/***"


def _plural_carriers(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "носитель"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "носителя"
    return "носителей"


# ---------------------------------------------------------------------------
# State store
# ---------------------------------------------------------------------------

def default_state_dir() -> str:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return os.path.join(base, "EDMarketConnector", "fleet_carrier_webhook")
    return os.path.join(
        os.path.expanduser("~"), ".local", "share", "EDMarketConnector", "fleet_carrier_webhook"
    )


class StateStore:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self._write_lock = threading.Lock()
        self.state: Dict[str, Any] = core.new_state()
        self.dirty = False

    def load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            self.state = core.new_state()
            return
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError("state root is not an object")
            self.state = core.ensure_state(data)
        except Exception:
            logger.exception("Failed to read state file %s; starting fresh", self.path)
            try:
                os.replace(self.path, f"{self.path}.bad")
            except OSError:
                pass
            self.state = core.new_state()

    def save(self) -> None:
        with self.lock:
            payload = json.dumps(self.state, ensure_ascii=False, indent=1)
        path = self.path
        if not path:
            return
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with self._write_lock:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp, path)
            self.dirty = False
        except Exception:
            logger.exception("Failed to write state file %s", path)


# ---------------------------------------------------------------------------
# Publisher worker
# ---------------------------------------------------------------------------

class PublisherWorker:
    def __init__(self, plugin: "FleetCarrierPlugin"):
        self.plugin = plugin
        self.store = plugin.store
        self.cond = threading.Condition()
        self.stop_flag = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self._pending: Dict[str, float] = {}
        self._retry: Dict[str, float] = {}
        self._retry_attempts: Dict[str, int] = {}
        self._save_needed = False
        self._client: Optional[core.DiscordClient] = None
        self._client_url = ""
        self.auth_failed = False
        self._recreate_requested = False

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="FCW publisher", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_flag.set()
        with self.cond:
            self.cond.notify_all()
        thread = self.thread
        if thread and thread.is_alive():
            thread.join(timeout=5.0)
        self.thread = None
        self._close_client()
        self.store.save()

    # -- scheduling --------------------------------------------------------
    def mark_dirty(self, carrier_id: Any, delay: Optional[float] = None) -> None:
        key = str(carrier_id)
        if delay is None:
            delay = self.plugin.debounce_seconds()
        due = time.time() + max(0.0, float(delay))
        with self.cond:
            current = self._pending.get(key)
            if current is None or due < current:
                self._pending[key] = due
            self.cond.notify_all()

    def mark_many(self, carrier_ids: Set[str]) -> None:
        for carrier_id in carrier_ids:
            self.mark_dirty(carrier_id)

    def mark_all(self, force: bool = False) -> None:
        with self.store.lock:
            keys = [k for k, c in self.store.state.get("carriers", {}).items() if core.is_publishable(c)]
            if force:
                for key in keys:
                    self.store.state["carriers"][key]["discord"]["content_hash"] = None
        for key in keys:
            self.mark_dirty(key, delay=0.0)

    def recreate_all(self) -> None:
        self._recreate_requested = True
        with self.cond:
            self.cond.notify_all()

    def notify(self) -> None:
        with self.cond:
            self.cond.notify_all()

    # -- webhook -----------------------------------------------------------
    def apply_webhook_url(self, new_url: Optional[str]) -> None:
        normalized = core.normalize_webhook_url(new_url) if new_url else None
        if new_url and not normalized:
            self.plugin.set_error("Некорректный URL вебхука")
            return
        normalized = normalized or ""
        with self.store.lock:
            state = self.store.state
            old = state["webhook"].get("url") or ""
            if normalized == old:
                return
            state["webhook"]["migrate_from"] = old
            state["webhook"]["url"] = normalized
            state["webhook"]["webhook_id"] = core.webhook_id(normalized)
            self.store.dirty = True
        self.auth_failed = False
        self.plugin.clear_error()
        logger.info("Webhook changed: %s -> %s", _safe_url(old), _safe_url(normalized))
        self.mark_all()

    # -- main loop ---------------------------------------------------------
    def _loop(self) -> None:
        try:
            self._initial()
        except Exception:
            logger.exception("Initial scan failed")
        while not self.stop_flag.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("Worker tick failed")
            due = self._take_due()
            if due:
                for carrier_id in due:
                    try:
                        self._publish(carrier_id)
                    except Exception:
                        logger.exception("Publish failed for %s", carrier_id)
                continue
            if self._save_needed or self.store.dirty:
                self.store.save()
                self._save_needed = False
                self.plugin.refresh_ui()
            timeout = self._next_timeout()
            with self.cond:
                if not self.stop_flag.is_set():
                    self.cond.wait(timeout)

    def _initial(self) -> None:
        logger.info("Starting fleet carrier publisher (state: %s)", self.store.path)
        self.plugin.set_status("FCW: запуск…")
        with self.store.lock:
            state = self.store.state
            current = self.plugin.webhook_url()
            stored = state["webhook"].get("url") or ""
            if current and current != stored:
                state["webhook"]["migrate_from"] = stored
                state["webhook"]["url"] = current
                state["webhook"]["webhook_id"] = core.webhook_id(current)
                self.store.dirty = True
        self._run_migration()

        # Catch up on journals written while EDMC was not running.
        try:
            processed = core.scan_journals(
                self.store.state,
                self.plugin.journal_dir(),
                days=self.plugin.scan_days(),
                publish_squadron=self.plugin.publish_squadron(),
                cmdr=self.store.state.get("publisher") or "",
                stop=self.stop_flag.is_set,
                lock=self.store.lock,
            )
            logger.info("Journal catch-up: %s carrier events", processed)
        except Exception:
            logger.exception("Journal catch-up failed")
        self.store.dirty = True

        self._apply_overdue_predictions()
        self.mark_all()
        self.store.save()
        self.plugin.refresh_ui()

    def _tick(self) -> None:
        with self.store.lock:
            migration = bool(self.store.state.get("webhook", {}).get("migrate_from"))
        if migration:
            self._run_migration()

        now = time.time()
        changed = False
        predict = self.plugin.predict()
        with self.store.lock:
            state = self.store.state
            for key, carrier in list(state.get("carriers", {}).items()):
                pending = carrier.get("pending_jump")
                if not pending or pending.get("unknown_time"):
                    continue
                departure = core.parse_iso(pending.get("departure_at"))
                if departure is None:
                    continue
                delay = self.plugin.arrival_delay()
                if not pending.get("in_transit_notified") and now >= departure.timestamp():
                    pending["in_transit_notified"] = True
                    self.mark_dirty(key, delay=0.0)
                    changed = True
                if predict and now >= (departure + timedelta(seconds=delay)).timestamp():
                    if core.apply_prediction(state, key, delay):
                        self.mark_dirty(key, delay=0.0)
                        changed = True
        if changed:
            self.store.dirty = True

        if self._recreate_requested:
            self._recreate_requested = False
            self._do_recreate_all()

    def _apply_overdue_predictions(self) -> None:
        if not self.plugin.predict():
            return
        with self.store.lock:
            state = self.store.state
            for key in list(state.get("carriers", {})):
                if core.apply_prediction(state, key, self.plugin.arrival_delay()):
                    self.mark_dirty(key, delay=0.0)
                    self.store.dirty = True

    def _take_due(self) -> List[str]:
        now = time.time()
        due: List[str] = []
        with self.cond:
            for key in list(self._pending.keys()):
                if self._pending[key] > now:
                    continue
                retry_at = self._retry.get(key)
                if retry_at and retry_at > now:
                    continue
                due.append(key)
                self._pending.pop(key, None)
                self._retry.pop(key, None)
        return due

    def _next_timeout(self) -> float:
        now = time.time()
        values: List[float] = [5.0]
        with self.cond:
            values.extend(self._pending.values())
            values.extend(self._retry.values())
        with self.store.lock:
            for carrier in self.store.state.get("carriers", {}).values():
                if not self.plugin.predict():
                    continue
                deadline = core.pending_deadline(carrier)
                if deadline is not None:
                    values.append(deadline.timestamp())
                    values.append(deadline.timestamp() + self.plugin.arrival_delay())
        future = [value - now for value in values if value > now]
        if not future:
            return 1.0
        return max(0.25, min(5.0, min(future)))

    # -- migration / deletion ---------------------------------------------
    def _run_migration(self) -> None:
        with self.store.lock:
            from_url = self.store.state["webhook"].pop("migrate_from", "") or ""
            to_url = self.store.state["webhook"].get("url") or ""
        if not from_url or from_url == to_url:
            return
        logger.info("Deleting old cards via %s", _safe_url(from_url))
        client = core.DiscordClient(from_url, min_interval=self.plugin.min_interval_seconds())
        failed = False
        with self.store.lock:
            keys = list(self.store.state.get("carriers", {}))
        for key in keys:
            with self.store.lock:
                carrier = self.store.state["carriers"].get(key) or {}
                message_id = (carrier.get("discord") or {}).get("message_id")
            if not message_id:
                continue
            try:
                client.delete(message_id)
            except core.NotFound:
                pass
            except core.AuthError:
                logger.warning("Old webhook rejected deletion; leaving old messages in place")
                failed = True
                break
            except core.DiscordError as exc:
                logger.warning("Could not delete old card %s: %s", message_id, exc)
                continue
            with self.store.lock:
                carrier = self.store.state["carriers"].get(key)
                if carrier:
                    carrier["discord"]["message_id"] = None
                    carrier["discord"]["content_hash"] = None
                    carrier["discord"]["webhook_id"] = None
        client.close()
        if failed:
            self.plugin.set_error("Старые карточки не удалены — удалите вручную")
        self.store.dirty = True
        self.store.save()

    def _do_recreate_all(self) -> None:
        url = self.plugin.webhook_url()
        if not url:
            return
        client = core.DiscordClient(url, min_interval=self.plugin.min_interval_seconds())
        with self.store.lock:
            keys = list(self.store.state.get("carriers", {}))
        for key in keys:
            with self.store.lock:
                carrier = self.store.state["carriers"].get(key) or {}
                message_id = (carrier.get("discord") or {}).get("message_id")
            if message_id:
                try:
                    client.delete(message_id)
                except core.NotFound:
                    pass
                except core.DiscordError as exc:
                    logger.warning("Could not delete card %s: %s", message_id, exc)
            with self.store.lock:
                carrier = self.store.state["carriers"].get(key)
                if carrier:
                    carrier["discord"]["message_id"] = None
                    carrier["discord"]["content_hash"] = None
        self.store.dirty = True
        self.store.save()
        self.mark_all()

    def delete_carrier(self, key: str) -> None:
        url = self.plugin.webhook_url()
        with self.store.lock:
            carrier = self.store.state["carriers"].pop(key, None)
            self.store.dirty = True
        if carrier and url and self.plugin.delete_on_remove():
            message_id = (carrier.get("discord") or {}).get("message_id")
            if message_id:
                try:
                    client = core.DiscordClient(url, min_interval=self.plugin.min_interval_seconds())
                    try:
                        client.delete(message_id)
                    finally:
                        client.close()
                except core.NotFound:
                    pass
                except core.DiscordError as exc:
                    logger.warning("Could not delete card %s: %s", message_id, exc)
        self.store.save()
        self.plugin.refresh_ui()

    # -- publishing --------------------------------------------------------
    def _make_client(self, url: str) -> core.DiscordClient:
        if self._client is None or self._client_url != url:
            self._close_client()
            self._client = core.DiscordClient(url, min_interval=self.plugin.min_interval_seconds())
            self._client_url = url
        return self._client

    def _close_client(self) -> None:
        if self._client is not None:
            self._client.close()
        self._client = None
        self._client_url = ""

    def _publish(self, key: str) -> None:
        plugin = self.plugin
        if not plugin.enabled() or self.auth_failed:
            return
        url = plugin.webhook_url()
        if not url:
            return

        now_iso = core.now_iso()
        with self.store.lock:
            state = self.store.state
            carrier = state.get("carriers", {}).get(key)
            if not carrier or not core.is_publishable(carrier):
                return
            payload = core.build_payload(carrier, opts=plugin.render_opts())
            if not payload:
                return
            digest = core.payload_hash(payload)
            discord = carrier["discord"]
            message_id = discord.get("message_id")
            if message_id and discord.get("webhook_id") != core.webhook_id(url):
                message_id = None
                discord["message_id"] = None
                discord["content_hash"] = None
            if message_id and digest == discord.get("content_hash"):
                return
            if message_id:
                last_edit = core.parse_iso(discord.get("last_edit_at"))
                if last_edit and (datetime.now(tz=last_edit.tzinfo) - last_edit).total_seconds() < PER_CARD_INTERVAL:
                    with self.cond:
                        self._pending[key] = time.time() + PER_CARD_INTERVAL
                        self.cond.notify_all()
                    return

        client = self._make_client(url)
        new_message_id = message_id
        try:
            if message_id:
                try:
                    client.edit(message_id, payload)
                except core.NotFound:
                    message = client.create(payload)
                    new_message_id = str(message.get("id") or "")
            else:
                message = client.create(payload)
                new_message_id = str(message.get("id") or "")
        except core.AuthError:
            self.auth_failed = True
            with self.store.lock:
                self.store.state["last_error"] = "auth"
                self.store.dirty = True
            plugin.set_error("Вебхук отклонён Discord (401/403)")
            logger.error("Discord rejected the webhook")
            return
        except core.RateLimited as exc:
            self._schedule_retry(key, exc.retry_after)
            return
        except core.DiscordError as exc:
            logger.warning("Discord error for %s: %s", key, exc)
            self._schedule_retry(key, 15)
            return
        except Exception as exc:
            logger.exception("Unexpected publish error for %s", key)
            self._schedule_retry(key, 30)
            return

        if not new_message_id:
            self._schedule_retry(key, 30)
            return

        with self.store.lock:
            carrier = self.store.state["carriers"].get(key)
            if carrier is None:
                return
            discord = carrier["discord"]
            if not discord.get("created_at"):
                discord["created_at"] = now_iso
            discord["message_id"] = new_message_id
            discord["webhook_id"] = core.webhook_id(url)
            discord["content_hash"] = digest
            discord["last_edit_at"] = now_iso
            carrier["meta"]["last_published_at"] = now_iso
            self.store.state["last_error"] = None
            self.store.dirty = True
        self.store.save()
        self._retry_attempts.pop(key, None)
        self._retry.pop(key, None)
        plugin.clear_error()
        plugin.refresh_ui()

    def _schedule_retry(self, key: str, base_delay: float) -> None:
        attempt = self._retry_attempts.get(key, 0) + 1
        self._retry_attempts[key] = attempt
        delay = min(300.0, max(5.0, float(base_delay)) * (2 ** min(attempt - 1, 4)))
        with self.cond:
            self._retry[key] = time.time() + delay
            self.cond.notify_all()
        logger.info("Retry for %s in %.0fs", key, delay)

    # -- helpers for the prefs UI -----------------------------------------
    def validate_webhook(self, url: str) -> str:
        normalized = core.normalize_webhook_url(url)
        if not normalized:
            return "Некорректный URL вебхука"
        client = core.DiscordClient(normalized, min_interval=self.plugin.min_interval_seconds())
        try:
            data = client.validate()
        except core.AuthError:
            return "Discord отклонил вебхук (401/403)"
        except core.NotFound:
            return "Вебхук не найден (404)"
        except core.DiscordError as exc:
            return f"Ошибка: {exc}"
        finally:
            client.close()
        channel = data.get("channel_id") or "?"
        guild = data.get("guild_id") or "?"
        return f"OK · guild {guild} · channel {channel}"


# ---------------------------------------------------------------------------
# Plugin
# ---------------------------------------------------------------------------

class FleetCarrierPlugin:
    def __init__(self, plugin_dir: str):
        self.plugin_dir = plugin_dir
        self.store: StateStore
        self.worker: PublisherWorker
        self._status_label: Optional[tk.Label] = None
        self._status_text = "FCW: инициализация…"
        self._error_text = ""
        self._prefs_frame: Optional[tk.Frame] = None
        self._prefs_vars: Optional[Dict[str, Any]] = None
        self._tree: Optional[ttk.Treeview] = None
        self._validate_label: Optional[ttk.Label] = None
        self._validate_message = ""

        path = _cfg_get_str("fcw_state_path", "") or os.path.join(
            default_state_dir(), "state.json"
        )
        self.store = StateStore(path)
        self.store.load()
        self.worker = PublisherWorker(self)

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> str:
        logger.info("Loaded %s v%s (state: %s)", PLUGIN_NAME, VERSION, self.store.path)
        self.worker.start()
        self.refresh_ui()
        return PLUGIN_NAME

    def stop(self) -> None:
        try:
            self.worker.stop()
        finally:
            self.store.save()

    # -- config ------------------------------------------------------------
    def enabled(self) -> bool:
        return _cfg_get_bool("fcw_enabled", bool(DEFAULTS["fcw_enabled"]))

    def webhook_url(self) -> str:
        value = _cfg_get_str("fcw_webhook_url", "")
        return core.normalize_webhook_url(value) or ""

    def publish_squadron(self) -> bool:
        return _cfg_get_bool("fcw_publish_squadron", bool(DEFAULTS["fcw_publish_squadron"]))

    def scan_days(self) -> int:
        return max(1, _cfg_get_int("fcw_scan_days", int(DEFAULTS["fcw_scan_days"])))

    def arrival_delay(self) -> int:
        return max(0, _cfg_get_int("fcw_arrival_delay", int(DEFAULTS["fcw_arrival_delay"])))

    def stale_hours(self) -> int:
        return max(0, _cfg_get_int("fcw_stale_hours", int(DEFAULTS["fcw_stale_hours"])))

    def history_len(self) -> int:
        return min(10, max(1, _cfg_get_int("fcw_history_len", int(DEFAULTS["fcw_history_len"]))))

    def ignore_beta(self) -> bool:
        return _cfg_get_bool("fcw_ignore_beta", bool(DEFAULTS["fcw_ignore_beta"]))

    def delete_on_remove(self) -> bool:
        return _cfg_get_bool("fcw_delete_on_remove", bool(DEFAULTS["fcw_delete_on_remove"]))

    def predict(self) -> bool:
        return _cfg_get_bool("fcw_predict", bool(DEFAULTS["fcw_predict"]))

    def journal_dir(self) -> str:
        configured = _cfg_get_str("fcw_journal_dir", "")
        if configured and os.path.isdir(configured):
            return configured
        # EDMC stores its journal directory in the core config.
        for key in ("journaldir", "JournalDir", "journal_dir"):
            value = _cfg_get_str(key, "")
            if value and os.path.isdir(value):
                return value
        default = getattr(config, "default_journal_dir", "") if config is not None else ""
        if default and os.path.isdir(default):
            return default
        return core.journal_dir_default()

    def debounce_seconds(self) -> float:
        try:
            return max(0.0, float(_cfg_get_str("fcw_debounce", "3.0")))
        except ValueError:
            return EDIT_DEBOUNCE_DEFAULT

    def min_interval_seconds(self) -> float:
        try:
            return max(0.0, float(_cfg_get_str("fcw_min_interval", "2.0")))
        except ValueError:
            return EDIT_MIN_INTERVAL_DEFAULT

    def render_opts(self) -> Dict[str, Any]:
        return {
            "time_mode": _cfg_get_str("fcw_time_mode", "utc") or "utc",
            "style": _cfg_get_str("fcw_style", "embed") or "embed",
            "history_len": self.history_len(),
            "publisher": self.store.state.get("publisher") or "",
            "arrival_delay": self.arrival_delay(),
            "stale_hours": self.stale_hours(),
            "show_type": True,
            "lang": _cfg_get_str("fcw_lang", "ru") or "ru",
        }

    # -- EDMC event hooks -------------------------------------------------
    def journal_entry(
        self,
        cmdr: str,
        is_beta: bool,
        system: str,
        station: str,
        entry: Dict[str, Any],
        edmc_state: Dict[str, Any],
    ) -> None:
        try:
            if not isinstance(entry, dict):
                return
            if is_beta and self.ignore_beta():
                return
            ts = entry.get("timestamp")
            with self.store.lock:
                state = self.store.state
                if cmdr and state.get("publisher") != cmdr:
                    state["publisher"] = cmdr
                    self.store.dirty = True
                if ts and state.get("last_event_ts") and ts < state["last_event_ts"]:
                    return
                changed = core.apply_event(
                    state, entry, cmdr=cmdr, publish_squadron=self.publish_squadron()
                )
                if changed:
                    self.store.dirty = True
            if changed:
                self.worker.mark_many(changed)
        except Exception:
            logger.exception("journal_entry failed")

    def capi_fleetcarrier(self, data: Any) -> None:
        try:
            host = getattr(data, "source_host", None) or data.get("source_host")
            if host and host != "live":
                return
            with self.store.lock:
                key = core.merge_capi(
                    self.store.state, dict(data), publish_squadron=self.publish_squadron()
                )
                if key:
                    self.store.dirty = True
            if key:
                self.worker.mark_dirty(key, delay=0.0)
        except Exception:
            logger.exception("capi_fleetcarrier failed")

    def cmdr_data(self, data: Any, is_beta: bool) -> None:
        try:
            commander = (data or {}).get("commander") or {}
            name = commander.get("name")
            if name and name != self.store.state.get("publisher"):
                with self.store.lock:
                    self.store.state["publisher"] = name
                    self.store.dirty = True
        except Exception:
            logger.exception("cmdr_data failed")

    # -- UI ---------------------------------------------------------------
    def app(self, parent: tk.Frame) -> tk.Frame:
        frame = tk.Frame(parent)
        frame.columnconfigure(1, weight=1)
        label = tk.Label(frame, text="FCW:")
        label.grid(row=0, column=0, sticky="w")
        status = tk.Label(frame, text=self._status_text, anchor="w")
        status.grid(row=0, column=1, sticky="w")
        status.bind("<<FCWStatus>>", lambda _event: status.configure(text=self._status_text))
        self._status_label = status
        return frame

    def refresh_ui(self) -> None:
        try:
            with self.store.lock:
                carriers = list(self.store.state.get("carriers", {}).values())
            count = sum(1 for c in carriers if core.is_publishable(c))
            if not self.webhook_url():
                text = "FCW: укажите вебхук в настройках"
            elif self._error_text:
                text = f"FCW: {self._error_text}"
            else:
                text = f"FCW: {count} {_plural_carriers(count)}"
            self.set_status(text)
        except Exception:
            logger.exception("refresh_ui failed")

    def set_status(self, text: str) -> None:
        self._status_text = text
        label = self._status_label
        if label is None:
            return
        if config is not None and getattr(config, "shutting_down", False):
            return
        if threading.current_thread() is threading.main_thread():
            try:
                label.configure(text=text)
            except tk.TclError:
                pass
        else:
            try:
                label.event_generate("<<FCWStatus>>", when="tail")
            except tk.TclError:
                pass

    def set_error(self, text: str) -> None:
        self._error_text = text
        self.refresh_ui()
        if plug is not None:
            try:
                plug.show_error(f"FCW: {text}")
            except Exception:
                pass

    def clear_error(self) -> None:
        if self._error_text:
            self._error_text = ""
            self.refresh_ui()

    # -- preferences ------------------------------------------------------
    def prefs(self, parent: Any, cmdr: str, is_beta: bool) -> Optional[tk.Frame]:
        try:
            frame = nb.Frame(parent) if nb is not None else tk.Frame(parent)
        except Exception:
            frame = tk.Frame(parent)
        frame.columnconfigure(1, weight=1)
        self._prefs_frame = frame
        variables: Dict[str, Any] = {}
        self._prefs_vars = variables

        row = 0
        ttk.Label(frame, text="Discord webhook URL:").grid(row=row, column=0, sticky="w", padx=(0, 6), pady=2)
        variables["webhook"] = tk.StringVar(value=_cfg_get_str("fcw_webhook_url", ""))
        ttk.Entry(frame, textvariable=variables["webhook"], width=54).grid(
            row=row, column=1, sticky="ew", pady=2
        )
        row += 1
        validate_button = ttk.Button(frame, text="Проверить", command=self._validate_async)
        validate_button.grid(row=row, column=1, sticky="w", pady=(0, 4))
        self._validate_label = ttk.Label(frame, text="", foreground="#888")
        self._validate_label.grid(row=row, column=2, sticky="w", padx=(6, 0))
        frame.bind("<<FCWValidate>>", lambda _event: self._apply_validate_result())
        row += 1

        variables["enabled"] = tk.BooleanVar(value=self.enabled())
        ttk.Checkbutton(frame, text="Включить публикацию", variable=variables["enabled"]).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=2
        )
        row += 1
        variables["publish_squadron"] = tk.BooleanVar(value=self.publish_squadron())
        ttk.Checkbutton(
            frame,
            text="Публиковать эскадренный носитель (включайте только у одного офицера)",
            variable=variables["publish_squadron"],
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=2)
        row += 1

        ttk.Separator(frame, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="ew", pady=6
        )
        row += 1
        ttk.Label(frame, text="Носители:").grid(row=row, column=0, sticky="w", pady=(0, 2))
        row += 1
        columns = ("callsign", "name", "type", "status", "publish")
        tree = ttk.Treeview(frame, columns=columns, show="headings", height=6, selectmode="browse")
        headings = {
            "callsign": "Позывной",
            "name": "Имя",
            "type": "Тип",
            "status": "Состояние",
            "publish": "Публик.",
        }
        widths = {"callsign": 80, "name": 160, "type": 80, "status": 150, "publish": 60}
        for column in columns:
            tree.heading(column, text=headings[column])
            tree.column(column, width=widths[column], anchor="w", stretch=(column == "name"))
        tree.grid(row=row, column=0, columnspan=3, sticky="ew", pady=2)
        self._tree = tree
        row += 1

        buttons = tk.Frame(frame)
        buttons.grid(row=row, column=0, columnspan=3, sticky="w", pady=2)
        ttk.Button(buttons, text="Публиковать / скрыть", command=self._toggle_selected).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(buttons, text="Обновить сейчас", command=self._refresh_selected).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(buttons, text="Пересоздать сообщения", command=self._recreate_messages).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(buttons, text="Забыть носитель", command=self._forget_selected).pack(side="left")
        row += 1

        ttk.Separator(frame, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="ew", pady=6
        )
        row += 1

        variables["history_len"] = tk.IntVar(value=self.history_len())
        ttk.Label(frame, text="Прыжков в истории:").grid(row=row, column=0, sticky="w", pady=2)
        ttk.Spinbox(frame, from_=1, to=10, width=5, textvariable=variables["history_len"]).grid(
            row=row, column=1, sticky="w", pady=2
        )
        row += 1

        variables["style"] = tk.StringVar(value=_cfg_get_str("fcw_style", "embed") or "embed")
        ttk.Label(frame, text="Стиль сообщения:").grid(row=row, column=0, sticky="w", pady=2)
        ttk.Combobox(
            frame, textvariable=variables["style"], values=("embed", "text"), state="readonly", width=10
        ).grid(row=row, column=1, sticky="w", pady=2)
        row += 1

        variables["time_mode"] = tk.StringVar(value=_cfg_get_str("fcw_time_mode", "utc") or "utc")
        ttk.Label(frame, text="Время:").grid(row=row, column=0, sticky="w", pady=2)
        ttk.Combobox(
            frame,
            textvariable=variables["time_mode"],
            values=("utc", "discord", "local"),
            state="readonly",
            width=10,
        ).grid(row=row, column=1, sticky="w", pady=2)
        row += 1

        variables["stale_hours"] = tk.IntVar(value=self.stale_hours())
        ttk.Label(frame, text="Помечать устаревшим через (ч):").grid(row=row, column=0, sticky="w", pady=2)
        ttk.Spinbox(frame, from_=0, to=720, width=5, textvariable=variables["stale_hours"]).grid(
            row=row, column=1, sticky="w", pady=2
        )
        row += 1

        variables["scan_days"] = tk.IntVar(value=self.scan_days())
        ttk.Label(frame, text="Сканировать журналы (дней):").grid(row=row, column=0, sticky="w", pady=2)
        ttk.Spinbox(frame, from_=1, to=365, width=5, textvariable=variables["scan_days"]).grid(
            row=row, column=1, sticky="w", pady=2
        )
        row += 1

        variables["predict"] = tk.BooleanVar(value=self.predict())
        ttk.Checkbutton(
            frame, text="Прогнозировать прибытие после отправления", variable=variables["predict"]
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=2)
        row += 1

        variables["delete_on_remove"] = tk.BooleanVar(value=self.delete_on_remove())
        ttk.Checkbutton(
            frame, text="Удалять сообщение при удалении носителя", variable=variables["delete_on_remove"]
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=2)
        row += 1

        variables["ignore_beta"] = tk.BooleanVar(value=self.ignore_beta())
        ttk.Checkbutton(
            frame, text="Игнорировать бета-галактику", variable=variables["ignore_beta"]
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=2)
        row += 1

        variables["journal_dir"] = tk.StringVar(value=_cfg_get_str("fcw_journal_dir", ""))
        ttk.Label(frame, text="Папка журналов (пусто = авто):").grid(row=row, column=0, sticky="w", pady=2)
        entry = ttk.Entry(frame, textvariable=variables["journal_dir"])
        entry.grid(row=row, column=1, sticky="ew", pady=2)
        ttk.Button(frame, text="…", width=3, command=self._pick_journal_dir).grid(
            row=row, column=2, sticky="w", padx=(4, 0)
        )
        row += 1

        ttk.Button(frame, text="Применить", command=self._apply_prefs).grid(
            row=row, column=0, sticky="w", pady=(8, 0)
        )
        row += 1
        ttk.Label(
            frame,
            text="Сообщения обновляются на месте: одно сообщение на носитель. "
                 "Не запускайте два экземпляра плагина для одного и того же носителя.",
            foreground="#888",
            wraplength=480,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))

        self._refresh_tree()
        return frame

    def prefs_changed(self, cmdr: str, is_beta: bool) -> None:
        if self._prefs_vars is not None:
            self._apply_prefs()
        self._prefs_vars = None
        self._prefs_frame = None
        self._tree = None

    def _validate_async(self) -> None:
        variables = self._prefs_vars or {}
        url = ""
        try:
            url = variables["webhook"].get()
        except Exception:
            pass

        def run() -> None:
            self._validate_message = self.worker.validate_webhook(url)
            frame = self._prefs_frame
            if frame is not None and not (
                config is not None and getattr(config, "shutting_down", False)
            ):
                try:
                    frame.event_generate("<<FCWValidate>>", when="tail")
                except tk.TclError:
                    pass

        threading.Thread(target=run, daemon=True, name="FCW validate").start()

    def _apply_validate_result(self) -> None:
        if self._validate_label is not None:
            try:
                self._validate_label.configure(text=self._validate_message)
            except tk.TclError:
                pass

    def _pick_journal_dir(self) -> None:
        variables = self._prefs_vars or {}
        path = filedialog.askdirectory(title="Папка журналов Elite Dangerous")
        if path and "journal_dir" in variables:
            variables["journal_dir"].set(path)

    def _apply_prefs(self) -> None:
        variables = self._prefs_vars
        if not variables:
            return
        try:
            new_url = variables["webhook"].get().strip()
            if new_url and not core.normalize_webhook_url(new_url):
                self.set_error("Некорректный URL вебхука")
            _cfg_set("fcw_webhook_url", new_url)
            _cfg_set("fcw_enabled", bool(variables["enabled"].get()))
            _cfg_set("fcw_publish_squadron", bool(variables["publish_squadron"].get()))
            _cfg_set("fcw_history_len", max(1, min(10, int(variables["history_len"].get()))))
            _cfg_set("fcw_style", variables["style"].get())
            _cfg_set("fcw_time_mode", variables["time_mode"].get())
            _cfg_set("fcw_stale_hours", max(0, int(variables["stale_hours"].get())))
            _cfg_set("fcw_scan_days", max(1, min(365, int(variables["scan_days"].get()))))
            _cfg_set("fcw_predict", bool(variables["predict"].get()))
            _cfg_set("fcw_delete_on_remove", bool(variables["delete_on_remove"].get()))
            _cfg_set("fcw_ignore_beta", bool(variables["ignore_beta"].get()))
            _cfg_set("fcw_journal_dir", variables["journal_dir"].get().strip())
            _cfg_save()
        except Exception:
            logger.exception("Failed to apply preferences")
            return

        self.worker.apply_webhook_url(new_url)
        with self.store.lock:
            for carrier in self.store.state.get("carriers", {}).values():
                if not carrier.get("publish_user"):
                    carrier["publish"] = (
                        carrier.get("type") != "squadron"
                    ) or self.publish_squadron()
            self.store.dirty = True
        self.worker.mark_all()
        self.refresh_ui()
        self._refresh_tree()

    # -- prefs actions ----------------------------------------------------
    def _selected_key(self) -> Optional[str]:
        tree = self._tree
        if tree is None:
            return None
        selection = tree.selection()
        return selection[0] if selection else None

    def _refresh_tree(self) -> None:
        tree = self._tree
        if tree is None:
            return
        try:
            for item in tree.get_children():
                tree.delete(item)
            with self.store.lock:
                carriers = list(self.store.state.get("carriers", {}).items())
            for key, carrier in sorted(carriers, key=lambda item: str(item[1].get("callsign") or "")):
                publish = "✓" if carrier.get("publish") else "—"
                status = "—"
                if carrier.get("pending_jump"):
                    status = "ожидание"
                elif carrier.get("location"):
                    status = "ок"
                else:
                    status = "нет данных"
                type_label = {
                    "personal": "личный",
                    "squadron": "эскадренный",
                }.get(carrier.get("type") or "", "неизвестно")
                tree.insert(
                    "",
                    "end",
                    iid=key,
                    values=(
                        carrier.get("callsign") or "—",
                        carrier.get("name") or "—",
                        type_label,
                        status,
                        publish,
                    ),
                )
        except tk.TclError:
            pass

    def _toggle_selected(self) -> None:
        key = self._selected_key()
        if not key:
            return
        with self.store.lock:
            carrier = self.store.state.get("carriers", {}).get(key)
            if carrier is None:
                return
            carrier["publish"] = not carrier.get("publish", True)
            carrier["publish_user"] = True
            self.store.dirty = True
        self.worker.mark_dirty(key, delay=0.0)
        self._refresh_tree()

    def _refresh_selected(self) -> None:
        self.worker.mark_all(force=True)
        self._refresh_tree()

    def _recreate_messages(self) -> None:
        if not messagebox.askyesno(
            "Пересоздать сообщения",
            "Удалить текущие карточки и создать заново? Сообщения переместятся вниз канала.",
        ):
            return
        self.worker.recreate_all()

    def _forget_selected(self) -> None:
        key = self._selected_key()
        if not key:
            return
        with self.store.lock:
            carrier = self.store.state.get("carriers", {}).get(key) or {}
        callsign = carrier.get("callsign") or key
        if not messagebox.askyesno("Забыть носитель", f"Удалить {callsign} из плагина?"):
            return
        self.worker.delete_carrier(key)
        self._refresh_tree()


# ---------------------------------------------------------------------------
# EDMC module hooks
# ---------------------------------------------------------------------------

_plugin: Optional[FleetCarrierPlugin] = None


def plugin_start3(plugin_dir: str) -> str:
    global _plugin
    try:
        _plugin = FleetCarrierPlugin(plugin_dir)
        _plugin.start()
    except Exception:
        logger.exception("Failed to start %s", PLUGIN_NAME)
    return PLUGIN_NAME


def plugin_stop() -> None:
    global _plugin
    if _plugin is not None:
        try:
            _plugin.stop()
        except Exception:
            logger.exception("Failed to stop %s", PLUGIN_NAME)
        _plugin = None


def plugin_app(parent: tk.Frame) -> Optional[tk.Frame]:
    if _plugin is None:
        return None
    return _plugin.app(parent)


def plugin_prefs(parent: Any, cmdr: str, is_beta: bool) -> Optional[tk.Frame]:
    if _plugin is None:
        return None
    return _plugin.prefs(parent, cmdr, is_beta)


def prefs_changed(cmdr: str, is_beta: bool) -> None:
    if _plugin is not None:
        _plugin.prefs_changed(cmdr, is_beta)


def journal_entry(
    cmdr: str,
    is_beta: bool,
    system: str,
    station: str,
    entry: Dict[str, Any],
    state: Dict[str, Any],
) -> None:
    if _plugin is not None:
        _plugin.journal_entry(cmdr, is_beta, system, station, entry, state)


def capi_fleetcarrier(data: Any) -> None:
    if _plugin is not None:
        _plugin.capi_fleetcarrier(data)


def cmdr_data(data: Any, is_beta: bool) -> None:
    if _plugin is not None:
        _plugin.cmdr_data(data, is_beta)
