"""Multi-account sync state machine, state persistence, and Home Assistant client."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import queue
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import cookiedb
from browser import BrowserError, CookieExport, profile_dir_for
from ma_client import MAAccount, MAError
from texts import Translator

try:
    TZ = ZoneInfo(os.environ.get("TZ") or "UTC")
except ZoneInfoNotFoundError:
    TZ = timezone.utc

log = logging.getLogger("ytm_sync")

AUTO_FINISH_DELAY = 45
LOGIN_TIMEOUT = 30 * 60
YTM_URL = "https://music.youtube.com/"
BACKOFF = (5 * 60, 15 * 60, 45 * 60, 90 * 60)

_STATUS_PRIORITY = {
    "refreshing": 5,
    "login_required": 4,
    "error": 3,
    "dry_run": 2,
    "ok": 1,
    "unmanaged_ok": 1,
}


def iso_now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


class State:
    """Versioned multi-account state persisted at <data_dir>/state.json without raw cookies."""

    VERSION = 2

    def __init__(self, state_file: str = "/data/state.json") -> None:
        self.state_file = state_file
        self.data: dict[str, Any] = self._empty()
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict) and loaded.get("version") == self.VERSION and isinstance(
                    loaded.get("accounts"), dict
                ):
                    for key in ("status", "message", "last_check", "last_ok", "active_login_instance"):
                        if key in loaded:
                            self.data[key] = loaded[key]
                    for iid, entry in loaded["accounts"].items():
                        if isinstance(entry, dict):
                            clean = {k: v for k, v in entry.items() if k != "pushed_cookie"}
                            self.data["accounts"][iid] = clean
                else:
                    log.info("Ignoring legacy state format – initializing multi-account v2 state")
            except (OSError, ValueError) as err:
                log.warning("State file unreadable (%s) – starting with empty state", err)

    @classmethod
    def _empty(cls) -> dict[str, Any]:
        return {
            "version": cls.VERSION,
            "status": "start",
            "message": "",
            "last_check": None,
            "last_ok": None,
            "active_login_instance": None,
            "accounts": {},
        }

    def save(self) -> None:
        parent = os.path.dirname(self.state_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.state_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.state_file)

    def __getitem__(self, k: str) -> Any:
        return self.data.get(k)

    def __setitem__(self, k: str, v: Any) -> None:
        self.data[k] = v

    def public(self) -> dict[str, Any]:
        return {
            "version": self.data["version"],
            "status": self.data["status"],
            "message": self.data["message"],
            "last_check": self.data["last_check"],
            "last_ok": self.data["last_ok"],
            "active_login_instance": self.data["active_login_instance"],
            "accounts": {
                iid: {k: v for k, v in entry.items() if k != "pushed_cookie"}
                for iid, entry in self.data["accounts"].items()
            },
        }


class HomeAssistant:
    """Home Assistant Supervisor Core API client (sensor, events, optional notify)."""

    def __init__(self, notify_service: str, t: Translator) -> None:
        self.t = t
        self.token = os.environ.get("SUPERVISOR_TOKEN", "")
        if not self.token:
            try:
                with open("/run/s6/container_environment/SUPERVISOR_TOKEN", encoding="utf-8") as fh:
                    self.token = fh.read().strip()
            except OSError:
                pass
        if not self.token:
            log.warning("No SUPERVISOR_TOKEN – sensor and events in Home Assistant unavailable")
        self.notify_service = (notify_service or "").strip()

    def _call(self, method: str, path: str, body: dict | None = None) -> None:
        if not self.token:
            return
        req = urllib.request.Request(
            f"http://supervisor/core/api/{path}",
            data=json.dumps(body or {}).encode(),
            method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read()
        except (urllib.error.URLError, OSError) as err:
            log.warning("Home Assistant call %s failed: %s", path, err)

    def set_sensor(self, payload: dict[str, Any]) -> None:
        status = payload["status"]
        icon = {
            "ok": "mdi:check-circle",
            "login_required": "mdi:account-alert",
            "dry_run": "mdi:test-tube",
            "refreshing": "mdi:refresh",
            "login_mode": "mdi:monitor-account",
        }.get(status, "mdi:alert-circle")
        attrs = {
            "friendly_name": "YTM Cookie Sync",
            "icon": icon,
            "message": payload.get("message", ""),
            "last_check": payload.get("last_check"),
            "last_ok": payload.get("last_ok"),
            "active_login_instance": payload.get("active_login_instance"),
            "accounts": payload.get("accounts", []),
        }
        self._call("POST", "states/sensor.ytm_cookie_sync", {"state": status, "attributes": attrs})

    def sensor_missing(self) -> bool:
        """Return True if Home Assistant returns 404 for sensor.ytm_cookie_sync."""
        if not self.token:
            return False
        req = urllib.request.Request(
            "http://supervisor/core/api/states/sensor.ytm_cookie_sync",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
            return False
        except urllib.error.HTTPError as err:
            return err.code == 404
        except (urllib.error.URLError, OSError):
            return False

    def fire_status_refresh(self, payload: dict | None = None) -> None:
        """Fire ytmusic_status_refresh so HA updates broken-account sensors immediately."""
        self._call("POST", "events/ytmusic_status_refresh", payload or {})

    def notify(self, title: str, message: str) -> None:
        """Send HA notification only when notify_service is explicitly configured."""
        if not self.notify_service:
            return
        stamp = datetime.now(TZ).strftime(self.t("stamp"))
        self._call(
            "POST",
            "services/persistent_notification/create",
            {"notification_id": "ytm_cookie_sync", "title": title, "message": f"**{stamp}**\n\n{message}"},
        )
        svc = self.notify_service.replace("notify.", "", 1)
        self._call(
            "POST",
            f"services/notify/{svc}",
            {
                "title": title,
                "message": f"{stamp}: {message}{self.t('notify_suffix')}",
                "data": {"tag": "ytm_cookie_sync"},
            },
        )

    def dismiss(self) -> None:
        if not self.notify_service:
            return
        self._call("POST", "services/persistent_notification/dismiss", {"notification_id": "ytm_cookie_sync"})


class Coordinator:
    """Coordinates multi-account MA discovery, isolated profiles, VNC sign-in, and HA sync."""

    def __init__(
        self,
        opt: dict[str, Any],
        ma: Any,
        browser: Any,
        ha: Any,
        t: Translator,
        data_dir: str = "/data",
        profiles_dir: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.opt = opt
        self.ma = ma
        self.browser = browser
        self.ha = ha
        self.t = t
        self.data_dir = data_dir
        self.profiles_dir = profiles_dir or os.path.join(data_dir, "profiles")
        self.clock = clock
        self.state = State(os.path.join(data_dir, "state.json"))
        self.commands: queue.Queue = queue.Queue()

        self.language = opt.get("language", "da")
        self.dry_run = bool(opt.get("dry_run", False))
        self.max_retries = int(opt.get("max_retries", 3))
        self.deep_check_hours = max(0, int(opt.get("deep_check_hours", 0)))
        self.auto_finish_delay = AUTO_FINISH_DELAY
        self.login_timeout = LOGIN_TIMEOUT

        self.login_instance_id: str | None = None
        self.login_baseline = "-"
        self.login_ok_since = 0.0
        self.auto_finish = False
        self._ma_error: str | None = None
        self._just_refreshed = False

    def _account_summaries(self, include_panel_fields: bool = False) -> list[dict[str, Any]]:
        out = []
        for entry in self.state["accounts"].values():
            item: dict[str, Any] = {
                "instance_id": entry["instance_id"],
                "name": entry["name"],
                "provider_state": entry.get("provider_state"),
                "profile_state": entry.get("profile_state"),
                "last_refresh": entry.get("last_refresh"),
                "last_refresh_result": entry.get("last_refresh_result"),
                "pushed_fingerprint": entry.get("pushed_fingerprint", "-"),
            }
            if include_panel_fields:
                item["username"] = entry.get("username", "")
                item["enabled"] = entry.get("enabled", True)
                try:
                    prof_dir = profile_dir_for(self.profiles_dir, entry["instance_id"])
                    item["has_profile"] = cookiedb.profile_exists(prof_dir)
                except BrowserError:
                    item["has_profile"] = False
            out.append(item)
        return out

    def sensor_payload(self) -> dict[str, Any]:
        return {
            "status": self.state["status"],
            "message": self.state["message"],
            "last_check": self.state["last_check"],
            "last_ok": self.state["last_ok"],
            "active_login_instance": self.state["active_login_instance"],
            "accounts": self._account_summaries(include_panel_fields=False),
        }

    def status_payload(self) -> dict[str, Any]:
        return {
            "version": self.state["version"],
            "status": self.state["status"],
            "message": self.state["message"],
            "last_check": self.state["last_check"],
            "last_ok": self.state["last_ok"],
            "active_login_instance": self.state["active_login_instance"],
            "login_active": self.browser.login_active(),
            "dry_run": self.dry_run,
            "language": self.language,
            "now": datetime.now(TZ).strftime(self.t("stamp")),
            "accounts": self._account_summaries(include_panel_fields=True),
        }

    def _ensure_account_entry(self, account: MAAccount) -> dict[str, Any]:
        existing = self.state["accounts"].get(account.instance_id) or {}
        entry = {
            "instance_id": account.instance_id,
            "name": account.name,
            "username": account.username or existing.get("username", ""),
            "enabled": account.enabled,
            "provider_state": existing.get("provider_state", "unknown"),
            "profile_state": existing.get("profile_state", "unknown"),
            "last_refresh": existing.get("last_refresh"),
            "last_refresh_result": existing.get("last_refresh_result"),
            "last_ok": existing.get("last_ok"),
            "pushed_fingerprint": existing.get("pushed_fingerprint", "-"),
            "profile_db_mtime": existing.get("profile_db_mtime"),
            "retries": existing.get("retries", 0),
            "next_attempt_ts": existing.get("next_attempt_ts", 0),
            "last_browser_ts": existing.get("last_browser_ts", 0),
            "last_deep_check": existing.get("last_deep_check"),
            "browser_checked": existing.get("browser_checked"),
        }
        self.state["accounts"][account.instance_id] = entry
        return entry

    def _recompute_aggregate(self) -> None:
        if self.browser.login_active() and self.login_instance_id:
            entry = self.state["accounts"].get(self.login_instance_id, {})
            name = entry.get("name") or self.login_instance_id
            status, message = "login_mode", self.t("login_mode", name=name)
        elif self._ma_error:
            status, message = "ma_error", self._ma_error
        else:
            enabled = [entry for entry in self.state["accounts"].values() if entry.get("enabled", True)]
            if not enabled:
                status, message = "no_provider", self.t("no_provider")
            else:
                best_state = "ok"
                best_prio = 0
                for entry in enabled:
                    ps = entry.get("profile_state") or "ok"
                    prio = _STATUS_PRIORITY.get(ps, 1)
                    if prio > best_prio:
                        best_prio = prio
                        best_state = "ok" if ps == "unmanaged_ok" else ps
                status = best_state
                if status == "login_required":
                    names = ", ".join(entry["name"] for entry in enabled if entry.get("profile_state") == "login_required")
                    message = self.t("login_required", accounts=names, hint="")
                elif status == "refreshing":
                    first = next((entry for entry in enabled if entry.get("profile_state") == "refreshing"), enabled[0])
                    message = self.t("refreshing", reason=first.get("name", ""))
                elif status == "error":
                    first = next((entry for entry in enabled if entry.get("profile_state") == "error"), enabled[0])
                    message = first.get("last_refresh_result") or self.t("internal_error", err="error")
                elif status == "dry_run":
                    first = next((entry for entry in enabled if entry.get("profile_state") == "dry_run"), enabled[0])
                    message = self.t("dry_run", name=first["name"], fp=first.get("pushed_fingerprint", "-"))
                else:
                    message = self.t("ok_refreshed") if self._just_refreshed else self.t("ok")
                    self.state["last_ok"] = iso_now()

        prev_status = self.state["status"]
        prev_msg = self.state["message"]
        self.state["status"] = status
        self.state["message"] = message
        if status != prev_status or message != prev_msg:
            level = logging.INFO if status in ("ok", "dry_run", "login_mode", "refreshing") else logging.WARNING
            log.log(level, "Status %s: %s", status, message)

    def _publish(self, notify_title: str | None = None) -> None:
        self._recompute_aggregate()
        self.state.save()
        self.ha.set_sensor(self.sensor_payload())
        if notify_title:
            self.ha.notify(notify_title, self.state["message"])
        elif self.state["status"] == "ok":
            self.ha.dismiss()

    def _fail_account(self, entry: dict[str, Any], msg: str) -> None:
        entry["retries"] = int(entry.get("retries") or 0) + 1
        n = entry["retries"]
        entry["profile_state"] = "error"
        entry["last_refresh_result"] = msg
        now = self.clock()
        if n > self.max_retries:
            entry["next_attempt_ts"] = now + 6 * 3600
            entry["retries"] = 0
            log.warning("Account %s failed %d times: %s (pausing 6 h)", entry["name"], n, msg)
        else:
            wait = BACKOFF[min(n - 1, len(BACKOFF) - 1)]
            entry["next_attempt_ts"] = now + wait
            entry["last_browser_ts"] = 0
            log.warning(
                "Account %s failed (%d/%d): %s (retry in %d min)",
                entry["name"],
                n,
                self.max_retries,
                msg,
                wait // 60,
            )

    def _apply_cookie_export(
        self,
        instance_id: str,
        username: str,
        entry: dict[str, Any],
        prof_dir: str,
        exp: CookieExport | None,
        *,
        verify_ma: bool = False,
        from_login: bool = False,
    ) -> bool:
        now = self.clock()
        timestamp = iso_now()
        entry["browser_checked"] = timestamp
        entry["last_browser_ts"] = now
        entry["last_refresh"] = timestamp
        if exp and exp.complete and not exp.check_failed:
            entry["last_deep_check"] = now
        if not from_login and exp and exp.complete and exp.check_failed:
            self._fail_account(entry, self.t("check_unclear"))
            return False
        if not exp or not exp.complete or not exp.logged_in:
            entry["profile_state"] = "login_required"
            entry["profile_db_mtime"] = cookiedb.db_mtime(prof_dir)
            entry["last_refresh_result"] = "sign-in not detected" if from_login else "browser session signed out"
            return False
        if self.dry_run:
            entry["profile_state"] = "dry_run"
            entry["last_refresh_result"] = "dry run – not sent"
            entry["pushed_fingerprint"] = exp.fingerprint
            return True
        try:
            ok, msg = self.ma.push_cookie(instance_id, exp.cookie, username=username)
        except MAError as err:
            ok, msg = False, str(err)
        if not ok:
            self._fail_account(entry, msg)
            return False
        if verify_ma:
            try:
                verified = next(
                    (account for account in self.ma.list_ytmusic_accounts() if account.instance_id == instance_id),
                    None,
                )
            except MAError as err:
                self._fail_account(entry, str(err))
                return False
            if not verified or not verified.healthy:
                self._fail_account(entry, self.t("push_verify_failed"))
                return False
        log.info("Pushed cookies for %s (%s): %s", entry["name"], instance_id, msg)
        entry["pushed_fingerprint"] = exp.fingerprint
        entry["profile_db_mtime"] = cookiedb.db_mtime(prof_dir)
        entry["profile_state"] = "ok"
        entry["provider_state"] = "ok"
        entry["last_refresh_result"] = "success"
        entry["last_ok"] = iso_now()
        entry["retries"] = 0
        entry["next_attempt_ts"] = 0
        self._just_refreshed = True
        return True

    def _deep_check_due(self, entry: dict[str, Any]) -> bool:
        if self.deep_check_hours <= 0:
            return False
        last_dc = entry.get("last_deep_check")
        if not last_dc:
            return True
        return (self.clock() - float(last_dc)) >= self.deep_check_hours * 3600

    def check(
        self,
        force_refresh: bool = False,
        target_instance_id: str | None = None,
        trigger_event: bool = False,
    ) -> None:
        """Discover all ytmusic accounts from MA and reconcile per-account state."""
        self.state["last_check"] = iso_now()
        self._just_refreshed = False
        try:
            accounts = self.ma.list_ytmusic_accounts()
        except MAError as err:
            self._ma_error = str(err)
            self._publish()
            if trigger_event:
                self.ha.fire_status_refresh({"status": self.state["status"]})
            return

        self._ma_error = None
        prev_states = {iid: entry.get("profile_state") for iid, entry in self.state["accounts"].items()}
        prev_agg = self.state["status"]

        discovered_ids = {account.instance_id for account in accounts}
        for stale_id in list(self.state["accounts"]):
            if stale_id not in discovered_ids:
                del self.state["accounts"][stale_id]

        self_heal_ran = False
        for account in accounts:
            entry = self._ensure_account_entry(account)
            if not account.enabled:
                entry["provider_state"] = "disabled"
                entry["profile_state"] = "disabled"
                continue

            prof_dir = profile_dir_for(self.profiles_dir, account.instance_id)
            has_prof = cookiedb.profile_exists(prof_dir)
            targeted = target_instance_id is None or target_instance_id == account.instance_id

            if account.healthy and not (force_refresh and targeted and has_prof):
                entry["provider_state"] = "ok"
                if has_prof and self._deep_check_due(entry) and not self.browser.login_active():
                    try:
                        exp = self.browser.export_static(prof_dir, verify_http=True)
                    except (BrowserError, OSError) as err:
                        log.warning("Deep check failed for %s: %s", account.name, err)
                    else:
                        if not exp.check_failed:
                            entry["last_deep_check"] = self.clock()
                            if not exp.logged_in:
                                if self._self_heal_account(account, entry, prof_dir, manual=False):
                                    self_heal_ran = True
                                continue
                entry["profile_state"] = "ok" if has_prof else "unmanaged_ok"
                entry["retries"] = 0
                entry["next_attempt_ts"] = 0
                entry["last_ok"] = iso_now()
                continue

            entry["provider_state"] = "ok" if account.healthy else (account.last_error or account.status or "not loaded")
            if not has_prof:
                if not account.healthy:
                    entry["profile_state"] = "login_required"
                    entry["last_refresh_result"] = entry.get("last_refresh_result") or "no browser profile"
                else:
                    entry["profile_state"] = "unmanaged_ok"
                continue

            if self._self_heal_account(account, entry, prof_dir, manual=(force_refresh and targeted)):
                self_heal_ran = True

        new_login_req = any(
            entry.get("profile_state") == "login_required" and prev_states.get(iid) != "login_required"
            for iid, entry in self.state["accounts"].items()
        )
        new_ok = any(
            entry.get("profile_state") in ("ok", "unmanaged_ok")
            and prev_states.get(iid) not in ("ok", "unmanaged_ok", None)
            for iid, entry in self.state["accounts"].items()
        )
        self._publish(notify_title=self.t("login_required_title") if new_login_req else None)

        agg_changed_to_notify = self.state["status"] in ("login_required", "ok") and self.state["status"] != prev_agg
        if trigger_event or self_heal_ran or new_login_req or new_ok or agg_changed_to_notify:
            self.ha.fire_status_refresh({"status": self.state["status"]})

    def _self_heal_account(
        self, account: MAAccount, entry: dict[str, Any], prof_dir: str, manual: bool = False
    ) -> bool:
        """Attempt silent Xvfb refresh for a broken (or forced) account with a saved profile."""
        if self.browser.login_active():
            return False
        cur_mtime = cookiedb.db_mtime(prof_dir)
        if not manual and entry.get("profile_state") == "login_required" and entry.get("profile_db_mtime") == cur_mtime:
            return False
        if not manual and self.clock() < float(entry.get("next_attempt_ts") or 0):
            return False
        entry["profile_state"] = "refreshing"
        self._publish()
        settle = int(self.opt.get("headless_settle_seconds", 20))
        try:
            exp = self.browser.refresh_headless(prof_dir, settle_seconds=settle)
        except (BrowserError, OSError) as err:
            self._fail_account(entry, f"headless refresh failed: {err}")
            return True
        self._apply_cookie_export(
            account.instance_id,
            account.username,
            entry,
            prof_dir,
            exp,
            verify_ma=True,
            from_login=False,
        )
        return True

    def _pick_login_target(self, instance_id: str | None) -> str | None:
        if not self.state["accounts"]:
            self.check()
        accounts = self.state["accounts"]
        if instance_id:
            return instance_id if instance_id in accounts else None
        for iid, entry in accounts.items():
            if entry.get("enabled", True) and entry.get("profile_state") == "login_required":
                return iid
        for iid, entry in accounts.items():
            if entry.get("enabled", True):
                return iid
        return None

    def login(self, instance_id: str | None = None) -> None:
        """Start interactive VNC Chromium sign-in for the selected (or first broken) account."""
        target_id = self._pick_login_target(instance_id)
        if not target_id:
            log.warning("Cannot start sign-in: target account not found (%s)", instance_id)
            return
        if self.browser.login_active():
            self.browser.stop_login(verify_http=False)
        entry = self.state["accounts"][target_id]
        prof_dir = profile_dir_for(self.profiles_dir, target_id)
        peek_ok, baseline_fp = self.browser.peek_signin(prof_dir)
        relogin = entry.get("profile_state") == "login_required" or not peek_ok
        url = YTM_URL
        username = (entry.get("username") or "").strip()
        if relogin and "@" in username:
            url = (
                f"https://accounts.google.com/ServiceLogin?service=youtube&hl={self.language}&passive=true"
                f"&continue={urllib.parse.quote(YTM_URL, safe='')}&Email={urllib.parse.quote(username, safe='')}"
            )
        self.login_instance_id = target_id
        self.login_baseline = baseline_fp
        self.login_ok_since = 0.0
        self.auto_finish = True
        self.state["active_login_instance"] = target_id
        try:
            self.browser.start_login(prof_dir, url)
        except BrowserError as err:
            self.login_instance_id = None
            self.auto_finish = False
            self.state["active_login_instance"] = None
            entry["profile_state"] = "error"
            entry["last_refresh_result"] = self.t("login_failed_start", err=err)
            self._publish()
            return
        self._publish()

    def login_cancel(self) -> None:
        """Close VNC browser without altering account state or pushing cookies."""
        self.auto_finish = False
        self.login_instance_id = None
        self.login_ok_since = 0.0
        self.state["active_login_instance"] = None
        self.browser.stop_login(verify_http=False)
        self.check(force_refresh=False, trigger_event=False)

    def login_done(self) -> None:
        """Stop VNC Chromium, export new cookies, push to MA, and notify HA immediately."""
        self.auto_finish = False
        inst_id = self.login_instance_id
        self.login_instance_id = None
        self.login_ok_since = 0.0
        self.state["active_login_instance"] = None
        exp = self.browser.stop_login(verify_http=False)

        if not inst_id or inst_id not in self.state["accounts"]:
            self._publish()
            return

        entry = self.state["accounts"][inst_id]
        if (not exp or not exp.complete) and entry.get("provider_state") == "ok":
            self.check(force_refresh=False, trigger_event=True)
            return
        prof_dir = profile_dir_for(self.profiles_dir, inst_id)
        entry["next_attempt_ts"] = 0
        ok = self._apply_cookie_export(
            inst_id,
            entry.get("username", ""),
            entry,
            prof_dir,
            exp,
            verify_ma=False,
            from_login=True,
        )
        self._publish()
        if not ok and entry.get("profile_state") == "login_required":
            hint = self.t("consent_hint") if (exp and exp.consent) else ""
            self.ha.notify(self.t("login_not_detected_title"), self.t("login_not_detected", hint=hint))
        self.ha.fire_status_refresh({"status": self.state["status"], "instance_id": inst_id})

    def tick_login(self) -> bool:
        """Check active VNC login for 45s cookie stabilization, window close, or 30m timeout."""
        if not self.browser.login_active():
            if self.login_instance_id:
                prof_dir = profile_dir_for(self.profiles_dir, self.login_instance_id)
                complete, fp = self.browser.peek_signin(prof_dir)
                if complete and fp != self.login_baseline:
                    log.info("Browser window closed with new sign-in for %s – finishing", self.login_instance_id)
                    self.login_done()
                else:
                    log.info("Browser window closed without new sign-in – cancelling sign-in mode")
                    self.login_cancel()
                return True
            return False
        now = self.clock()
        if self.auto_finish and self.login_instance_id:
            prof_dir = profile_dir_for(self.profiles_dir, self.login_instance_id)
            complete, fp = self.browser.peek_signin(prof_dir)
            if complete and fp != self.login_baseline:
                if not self.login_ok_since:
                    self.login_ok_since = now
                    log.info(
                        "New sign-in cookies detected for %s – auto-finishing in %d s",
                        self.login_instance_id,
                        self.auto_finish_delay,
                    )
                elif now - self.login_ok_since >= self.auto_finish_delay:
                    log.info("Sign-in finished automatically for %s", self.login_instance_id)
                    self.login_done()
                    return True
            else:
                self.login_ok_since = 0.0

        if now - self.browser.login_started > self.login_timeout:
            log.info("Sign-in mode ended automatically after %d min", self.login_timeout // 60)
            self.login_done()
            return True
        return False

    def handle(self, cmd: str | tuple[str, str | None]) -> None:
        """Handle a parsed command from stdin or the ingress panel."""
        if isinstance(cmd, tuple):
            action, instance_id = cmd
        else:
            parts = cmd.strip().split(None, 1)
            action = parts[0].lower() if parts else ""
            instance_id = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None

        log.info("Command: %s%s", action, f" ({instance_id})" if instance_id else "")
        if action == "login":
            self.login(instance_id)
        elif action == "login_done":
            self.login_done()
        elif action == "login_cancel":
            self.login_cancel()
        elif action == "refresh":
            if instance_id and instance_id in self.state["accounts"]:
                self.state["accounts"][instance_id]["next_attempt_ts"] = 0
            self.check(force_refresh=True, target_instance_id=instance_id, trigger_event=True)
        elif action == "check":
            self.check(force_refresh=False, trigger_event=True)
        else:
            log.warning("Unknown command: %s (allowed: login, login_done, login_cancel, refresh, check)", action)
