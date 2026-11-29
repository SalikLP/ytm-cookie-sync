import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

APP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "ytm_cookie_sync", "rootfs", "app")
)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import browser as browser_mod  # noqa: E402
from browser import Browser, BrowserError, CookieExport, profile_dir_for  # noqa: E402
from coordinator import Coordinator  # noqa: E402
from ma_client import MAAccount, MAError  # noqa: E402
from texts import Translator  # noqa: E402
from ytm_sync import Service  # noqa: E402


def _make_profile_db(profiles_dir: str, instance_id: str, mtime: float | None = None) -> str:
    prof_dir = profile_dir_for(profiles_dir, instance_id)
    db_path = os.path.join(prof_dir, "Default", "Network", "Cookies")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    with open(db_path, "wb") as fh:
        fh.write(b"sqlite-dummy")
    if mtime is not None:
        os.utime(db_path, (mtime, mtime))
    return prof_dir


class FakeMA:
    def __init__(self, accounts: list[MAAccount]) -> None:
        self.accounts = {a.instance_id: a for a in accounts}
        self.pushed: list[tuple[str, str, str]] = []
        self.push_results: dict[str, tuple[bool, str]] = {}
        self.push_error: Exception | None = None
        self.verify_healthy_override: dict[str, bool] = {}
        self.reachable_flag = True

    def reachable(self) -> bool:
        return self.reachable_flag

    def list_ytmusic_accounts(self) -> list[MAAccount]:
        return list(self.accounts.values())

    def push_cookie(self, instance_id: str, cookie: str, username: str = "") -> tuple[bool, str]:
        self.pushed.append((instance_id, cookie, username))
        if self.push_error is not None:
            raise self.push_error
        ok, msg = self.push_results.get(instance_id, (True, "Music Assistant accepted the cookies"))
        if ok and instance_id in self.accounts:
            healthy = self.verify_healthy_override.get(instance_id, True)
            acc = self.accounts[instance_id]
            self.accounts[instance_id] = MAAccount(
                instance_id=acc.instance_id,
                name=acc.name,
                enabled=acc.enabled,
                loaded=healthy,
                available=healthy,
                status="loaded" if healthy else "auth_required",
                last_error=None if healthy else "Still broken",
                username=acc.username,
            )
        return ok, msg


class FakeBrowser:
    def __init__(self, profiles_dir: str | None = None) -> None:
        self.profiles_dir = profiles_dir
        self._login_active = False
        self.login_started = 0.0
        self.headless_calls: list[tuple[str, int]] = []
        self.headless_exports: dict[str, CookieExport] = {}
        self.headless_errors: dict[str, Exception] = {}
        self.on_headless_bump_mtime: float | None = None
        self.stop_export = CookieExport(
            logged_in=True,
            check_failed=False,
            consent=False,
            cookie="__Secure-3PAPISID=new; SAPISID=new; LOGIN_INFO=new",
            names=["LOGIN_INFO", "SAPISID", "__Secure-3PAPISID", "SOCS"],
            complete=True,
            fingerprint="fresh99999",
        )
        self.default_export = CookieExport(
            logged_in=True,
            check_failed=False,
            consent=False,
            cookie="__Secure-3PAPISID=x; SAPISID=y; LOGIN_INFO=z",
            names=["LOGIN_INFO", "SAPISID", "__Secure-3PAPISID", "SOCS"],
            complete=True,
            fingerprint="healed1234",
        )
        self.peek_result = (False, "-")

    def login_active(self) -> bool:
        return self._login_active

    def start_login(self, profile_dir: str, url: str) -> None:
        self._login_active = True
        self.login_started = 1000.0

    def stop_login(self, verify_http: bool = True) -> CookieExport:
        self._login_active = False
        return self.stop_export

    def peek_signin(self, profile_dir: str) -> tuple[bool, str]:
        return self.peek_result

    def refresh_headless(self, profile_dir: str, settle_seconds: int = 20) -> CookieExport:
        self.headless_calls.append((profile_dir, settle_seconds))
        inst_id = os.path.basename(profile_dir)
        if self.on_headless_bump_mtime is not None:
            db_path = os.path.join(profile_dir, "Default", "Network", "Cookies")
            if os.path.exists(db_path):
                os.utime(db_path, (self.on_headless_bump_mtime, self.on_headless_bump_mtime))
        if inst_id in self.headless_errors:
            raise self.headless_errors[inst_id]
        return self.headless_exports.get(inst_id, self.default_export)


class FakeHA:
    def __init__(self) -> None:
        self.sensors: list[dict] = []
        self.events: list[dict] = []
        self.notifications: list[tuple[str, str]] = []
        self.dismiss_calls = 0

    def set_sensor(self, payload: dict) -> None:
        self.sensors.append(payload)

    def sensor_missing(self) -> bool:
        return False

    def fire_status_refresh(self, payload: dict | None = None) -> None:
        self.events.append(payload or {})

    def notify(self, title: str, message: str) -> None:
        self.notifications.append((title, message))

    def dismiss(self) -> None:
        self.dismiss_calls += 1


class _FakeProc:
    def __init__(self, cmd: list[str], pid: int, timeout_on_wait: bool = False) -> None:
        self.cmd = cmd
        self.pid = pid
        self.timeout_on_wait = timeout_on_wait
        self.signals: list[int] = []
        self.killed = False
        self._exited = False

    def poll(self):
        return 0 if self._exited else None

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        if not self.timeout_on_wait:
            self._exited = True

    def wait(self, timeout: float | None = None) -> int:
        if self.timeout_on_wait and not self.killed:
            raise subprocess.TimeoutExpired(self.cmd, timeout or 0)
        self._exited = True
        return 0

    def kill(self) -> None:
        self.killed = True
        self._exited = True


class SelfHealTests(unittest.TestCase):
    def test_a_silent_self_heal_transitions_refreshing_to_ok_without_login_required(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            profiles_dir = os.path.join(tmp, "profiles")
            _make_profile_db(profiles_dir, "ytmusic--pipaluk", mtime=500.0)
            accounts = [
                MAAccount("ytmusic--salik", "Salik YT Music", True, True, True, "loaded", None, "salik@example.com"),
                MAAccount(
                    "ytmusic--pipaluk",
                    "Pipaluk YT Music",
                    True,
                    False,
                    False,
                    "auth_required",
                    "Cookies expired",
                    "pipaluk@example.com",
                ),
            ]
            ma = FakeMA(accounts)
            browser = FakeBrowser(profiles_dir)
            ha = FakeHA()
            coord = Coordinator(
                opt={"language": "en", "dry_run": False, "max_retries": 3, "headless_settle_seconds": 22},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
                clock=lambda: now[0],
            )

            coord.check()

            self.assertEqual(len(browser.headless_calls), 1)
            self.assertEqual(browser.headless_calls[0][1], 22)
            self.assertEqual(len(ma.pushed), 1)
            self.assertEqual(ma.pushed[0][0], "ytmusic--pipaluk")

            # Sensor saw 'refreshing' before headless ran, then 'ok', never 'login_required'
            sensor_states = [s["status"] for s in ha.sensors]
            self.assertEqual(sensor_states, ["refreshing", "ok"])
            self.assertNotIn("login_required", sensor_states)
            self.assertEqual(ha.notifications, [])
            self.assertEqual(coord.state["accounts"]["ytmusic--salik"]["profile_state"], "unmanaged_ok")
            self.assertEqual(coord.state["accounts"]["ytmusic--pipaluk"]["profile_state"], "ok")
            self.assertGreaterEqual(len(ha.events), 1)

    def test_a2_push_verify_unhealthy_falls_into_error_backoff(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            profiles_dir = os.path.join(tmp, "profiles")
            _make_profile_db(profiles_dir, "ytmusic--pipaluk", mtime=500.0)
            accounts = [
                MAAccount(
                    "ytmusic--pipaluk",
                    "Pipaluk YT Music",
                    True,
                    False,
                    False,
                    "auth_required",
                    "Expired",
                    "pipaluk@example.com",
                )
            ]
            ma = FakeMA(accounts)
            ma.verify_healthy_override["ytmusic--pipaluk"] = False
            browser = FakeBrowser(profiles_dir)
            ha = FakeHA()
            coord = Coordinator(
                opt={"language": "en", "dry_run": False, "max_retries": 3},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
                clock=lambda: now[0],
            )

            coord.check()

            acct = coord.state["accounts"]["ytmusic--pipaluk"]
            self.assertEqual(acct["profile_state"], "error")
            self.assertEqual(acct["retries"], 1)
            self.assertEqual(acct["next_attempt_ts"], 1000.0 + 5 * 60)
            self.assertEqual(len(ha.events), 1)

    def test_b_signed_out_profile_enters_login_required_once_until_vnc_login(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            profiles_dir = os.path.join(tmp, "profiles")
            _make_profile_db(profiles_dir, "ytmusic--pipaluk", mtime=500.0)
            accounts = [
                MAAccount(
                    "ytmusic--pipaluk",
                    "Pipaluk YT Music",
                    True,
                    False,
                    False,
                    "auth_required",
                    "Expired",
                    "pipaluk@example.com",
                )
            ]
            ma = FakeMA(accounts)
            browser = FakeBrowser(profiles_dir)
            browser.on_headless_bump_mtime = 600.0
            browser.headless_exports["ytmusic--pipaluk"] = CookieExport(
                logged_in=False,
                check_failed=False,
                consent=False,
                cookie="PREF=1",
                names=["PREF"],
                complete=False,
                fingerprint="-",
            )
            ha = FakeHA()
            coord = Coordinator(
                opt={"language": "en", "dry_run": False, "max_retries": 3},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
                clock=lambda: now[0],
            )

            # First periodic check launches headless once and transitions to login_required
            coord.check()
            self.assertEqual(len(browser.headless_calls), 1)
            self.assertEqual(coord.state["accounts"]["ytmusic--pipaluk"]["profile_state"], "login_required")
            self.assertEqual(len(ha.events), 1)
            self.assertEqual(len(ha.notifications), 1)

            # Subsequent 20-minute ticks do NOT re-launch headless Chromium
            now[0] += 20 * 60
            coord.check()
            now[0] += 20 * 60
            coord.check()
            self.assertEqual(len(browser.headless_calls), 1)
            self.assertEqual(len(ha.events), 1)

            # VNC sign-in clears login_required and updates DB mtime
            coord.handle(("login", "ytmusic--pipaluk"))
            _make_profile_db(profiles_dir, "ytmusic--pipaluk", mtime=900.0)
            coord.handle(("login_done", None))
            self.assertEqual(coord.state["accounts"]["ytmusic--pipaluk"]["profile_state"], "ok")
            self.assertEqual(coord.state["status"], "ok")

    def test_c_per_account_transient_backoff_does_not_block_other_accounts(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            profiles_dir = os.path.join(tmp, "profiles")
            _make_profile_db(profiles_dir, "ytmusic--acct1", mtime=500.0)
            _make_profile_db(profiles_dir, "ytmusic--acct2", mtime=500.0)
            accounts = [
                MAAccount("ytmusic--acct1", "Account 1", True, False, False, "auth_required", "Expired", "a1@example.com"),
                MAAccount("ytmusic--acct2", "Account 2", True, False, False, "auth_required", "Expired", "a2@example.com"),
            ]
            ma = FakeMA(accounts)
            browser = FakeBrowser(profiles_dir)
            # acct1 fails with check_failed (consent/network), acct2 succeeds
            browser.headless_exports["ytmusic--acct1"] = CookieExport(
                logged_in=False,
                check_failed=True,
                consent=True,
                cookie="__Secure-3PAPISID=x; SAPISID=y; LOGIN_INFO=z",
                names=["LOGIN_INFO", "SAPISID", "__Secure-3PAPISID"],
                complete=True,
                fingerprint="abc123",
            )
            ha = FakeHA()
            coord = Coordinator(
                opt={"language": "en", "dry_run": False, "max_retries": 3},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
                clock=lambda: now[0],
            )

            # Tick 1: acct1 fails (5m backoff), acct2 heals immediately
            coord.check()
            a1 = coord.state["accounts"]["ytmusic--acct1"]
            a2 = coord.state["accounts"]["ytmusic--acct2"]
            self.assertEqual(a1["profile_state"], "error")
            self.assertEqual(a1["retries"], 1)
            self.assertEqual(a1["next_attempt_ts"], 1000.0 + 5 * 60)
            self.assertEqual(a2["profile_state"], "ok")
            self.assertEqual(len(ha.events), 1)

            # Tick 2 at +3m: acct1 still in backoff (no headless call)
            now[0] += 3 * 60
            coord.check()
            self.assertEqual(len([c for c in browser.headless_calls if c[0].endswith("acct1")]), 1)

            # Tick 3 at +5m (fail #2 -> 15m backoff)
            now[0] += 2 * 60
            browser.headless_errors["ytmusic--acct1"] = BrowserError("Xvfb hiccup")
            coord.check()
            a1 = coord.state["accounts"]["ytmusic--acct1"]
            self.assertEqual(a1["retries"], 2)
            self.assertEqual(a1["next_attempt_ts"], now[0] + 15 * 60)

            # Tick 4 at +15m (fail #3 == max_retries -> 45m backoff)
            now[0] += 15 * 60
            del browser.headless_errors["ytmusic--acct1"]
            ma.push_error = MAError("transient ws drop")
            coord.check()
            a1 = coord.state["accounts"]["ytmusic--acct1"]
            self.assertEqual(a1["retries"], 3)
            self.assertEqual(a1["next_attempt_ts"], now[0] + 45 * 60)

            # Tick 5 at +45m (fail #4 > max_retries -> 6h pause)
            now[0] += 45 * 60
            coord.check()
            a1 = coord.state["accounts"]["ytmusic--acct1"]
            self.assertEqual(a1["retries"], 0)
            self.assertEqual(a1["next_attempt_ts"], now[0] + 6 * 3600)

            # Even while acct1 is paused 6h, manual refresh on acct1 bypasses backoff
            ma.push_error = None
            browser.headless_exports["ytmusic--acct1"] = browser.default_export
            coord.handle(("refresh", "ytmusic--acct1"))
            a1 = coord.state["accounts"]["ytmusic--acct1"]
            self.assertEqual(a1["profile_state"], "ok")
            self.assertEqual(coord.state["status"], "ok")

    def test_d_and_e_service_polling_vnc_skip_and_ma_restart_recovery(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            opts_path = os.path.join(tmp, "options.json")
            with open(opts_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "ma_url": "http://127.0.0.1:8095",
                        "ma_token": "Bearer secret",
                        "language": "en",
                        "check_interval_minutes": 20,
                        "dry_run": False,
                    },
                    fh,
                )
            with patch("ytm_sync.HomeAssistant", return_value=FakeHA()):
                svc = Service(options_file=opts_path, data_dir=tmp, clock=lambda: now[0])

            fake_ma = FakeMA(
                [MAAccount("ytmusic--salik", "Salik", True, True, True, "loaded", None, "s@example.com")]
            )
            fake_browser = FakeBrowser()
            svc.ma = fake_ma
            svc.browser = fake_browser
            svc.coordinator.ma = fake_ma
            svc.coordinator.browser = fake_browser

            check_calls = []
            orig_check = svc.coordinator.check

            def tracked_check(*args, **kwargs):
                check_calls.append((now[0], kwargs))
                return orig_check(*args, **kwargs)

            svc.coordinator.check = tracked_check  # type: ignore[method-assign]

            # Initial MA reachable=True does not schedule 60s restart check
            next_check = now[0] + 500
            next_check = svc.step(None, next_check)
            self.assertEqual(next_check, 1500.0)
            self.assertEqual(check_calls, [])

            # MA goes down then recovers -> schedules check ~60s later
            now[0] += 15
            fake_ma.reachable_flag = False
            next_check = svc.step(None, next_check)
            self.assertEqual(svc.ma_reachable, False)

            now[0] += 15
            fake_ma.reachable_flag = True
            next_check = svc.step(None, next_check)
            self.assertEqual(svc.ma_reachable, True)
            self.assertEqual(next_check, now[0] + 60)

            # Before 60s elapses, no check yet
            now[0] += 59
            next_check = svc.step(None, next_check)
            self.assertEqual(check_calls, [])

            # If VNC login is active when timer arrives, background check is skipped
            now[0] += 1
            fake_browser._login_active = True
            next_check = svc.step(None, next_check)
            self.assertEqual(check_calls, [])

            # Once VNC ends, pending background check executes and schedules next check in 20m
            fake_browser._login_active = False
            next_check = svc.step(None, next_check)
            self.assertEqual(len(check_calls), 1)
            self.assertEqual(next_check, now[0] + 20 * 60)

            # Immediate "check" command via stdin/API runs right away with trigger_event=True
            now[0] += 10
            next_check = svc.step(("check", None), next_check)
            self.assertEqual(len(check_calls), 2)
            self.assertTrue(check_calls[1][1].get("trigger_event"))

    def test_browser_refresh_headless_process_lifecycle_and_lock_serialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof_dir = _make_profile_db(tmp, "ytmusic--pipaluk", mtime=500.0)
            for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                with open(os.path.join(prof_dir, lock_name), "w", encoding="utf-8") as fh:
                    fh.write("stale")

            spawned: list[_FakeProc] = []

            def fake_popen(cmd, **kwargs):
                proc = _FakeProc(cmd, pid=100 + len(spawned), timeout_on_wait=(len(spawned) == 1))
                spawned.append(proc)
                return proc

            b = Browser("en")
            fake_cookies = [
                {"host": ".youtube.com", "name": "__Secure-3PAPISID", "value": "a", "path": "/", "partitioned": False},
                {"host": ".youtube.com", "name": "SAPISID", "value": "b", "path": "/", "partitioned": False},
                {"host": ".youtube.com", "name": "LOGIN_INFO", "value": "c", "path": "/", "partitioned": False},
                {"host": ".youtube.com", "name": "SOCS", "value": "d", "path": "/", "partitioned": False},
            ]

            with (
                patch.object(browser_mod, "chromium_bin", return_value="/usr/bin/chromium"),
                patch.object(browser_mod.subprocess, "Popen", side_effect=fake_popen),
                patch.object(browser_mod.time, "sleep"),
                patch.object(browser_mod.cookiedb, "read_cookies", return_value=fake_cookies),
                patch.object(browser_mod, "deep_check", return_value=True),
            ):
                exp = b.refresh_headless(prof_dir, settle_seconds=20)

            self.assertTrue(exp.complete)
            self.assertTrue(exp.logged_in)
            self.assertFalse(exp.check_failed)
            # Only Xvfb and Chromium started (no x11vnc)
            self.assertEqual(len(spawned), 2)
            self.assertEqual(spawned[0].cmd[0], "Xvfb")
            self.assertEqual(spawned[1].cmd[0], "/usr/bin/chromium")
            self.assertIn("https://music.youtube.com/", spawned[1].cmd)
            self.assertFalse(any("remote-debugging" in arg for arg in spawned[1].cmd))
            # Chromium received SIGINT and fell back to kill() when wait(30) timed out
            self.assertEqual(spawned[1].signals, [signal.SIGINT])
            self.assertTrue(spawned[1].killed)
            self.assertEqual(spawned[0].signals, [signal.SIGTERM])
            # Stale locks removed
            for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                self.assertFalse(os.path.exists(os.path.join(prof_dir, lock_name)))
            self.assertFalse(b.lock.locked())

            # Test :99 lock serialization: start_login waits while refresh_headless holds lock
            events: list[str] = []
            holding = threading.Event()
            release_allowed = threading.Event()

            def slow_sleep(secs):
                if secs == 20:
                    holding.set()
                    release_allowed.wait(timeout=2)

            with (
                patch.object(browser_mod, "chromium_bin", return_value="/usr/bin/chromium"),
                patch.object(browser_mod.subprocess, "Popen", side_effect=fake_popen),
                patch.object(browser_mod.time, "sleep", side_effect=slow_sleep),
                patch.object(browser_mod.cookiedb, "read_cookies", return_value=fake_cookies),
                patch.object(browser_mod, "deep_check", return_value=False),
            ):
                t1 = threading.Thread(
                    target=lambda: (
                        events.append("refresh_start"),
                        events.append(f"refresh_logged_in={b.refresh_headless(prof_dir, settle_seconds=20).logged_in}"),
                    )
                )
                t1.start()
                self.assertTrue(holding.wait(timeout=2))

                t2 = threading.Thread(
                    target=lambda: (
                        events.append("login_wait"),
                        b.start_login(prof_dir),
                        events.append("login_acquired"),
                    )
                )
                t2.start()
                time.sleep(0.05)
                # login_acquired must NOT happen while refresh_headless holds :99 lock
                self.assertNotIn("login_acquired", events)
                release_allowed.set()
                t1.join(timeout=2)
                t2.join(timeout=2)
                self.assertIn("login_acquired", events)
                self.assertLess(events.index("refresh_logged_in=False"), events.index("login_acquired"))
                # While login_active() is True, refresh_headless is rejected
                with self.assertRaises(BrowserError):
                    b.refresh_headless(prof_dir, settle_seconds=1)
                b.stop_login(verify_http=False)
                self.assertFalse(b.lock.locked())

    def test_browser_refresh_headless_deep_check_variants(self):
        class _FakeResp:
            def __init__(self, url: str, body: bytes) -> None:
                self._url = url
                self._body = body

            def geturl(self) -> str:
                return self._url

            def read(self, n: int = -1) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            prof_dir = _make_profile_db(tmp, "ytmusic--pipaluk", mtime=500.0)
            b = Browser("en")
            fake_cookies = [
                {"host": ".youtube.com", "name": "__Secure-3PAPISID", "value": "a", "path": "/", "partitioned": False},
                {"host": ".youtube.com", "name": "SAPISID", "value": "b", "path": "/", "partitioned": False},
                {"host": ".youtube.com", "name": "LOGIN_INFO", "value": "c", "path": "/", "partitioned": False},
            ]
            spawned = []

            def fake_popen(cmd, **kwargs):
                proc = _FakeProc(cmd, pid=200 + len(spawned))
                spawned.append(proc)
                return proc

            for url, body, exp_logged_in, exp_check_failed in (
                ("https://music.youtube.com/", b'{"LOGGED_IN":true}', True, False),
                ("https://music.youtube.com/", b'{"LOGGED_IN":false}', False, False),
                ("https://consent.youtube.com/m?continue=...", b"consent", False, True),
            ):
                with (
                    patch.object(browser_mod, "chromium_bin", return_value="/usr/bin/chromium"),
                    patch.object(browser_mod.subprocess, "Popen", side_effect=fake_popen),
                    patch.object(browser_mod.time, "sleep"),
                    patch.object(browser_mod.cookiedb, "read_cookies", return_value=fake_cookies),
                    patch.object(browser_mod.urllib.request, "urlopen", return_value=_FakeResp(url, body)),
                ):
                    res = b.refresh_headless(prof_dir, settle_seconds=5)
                self.assertEqual(res.logged_in, exp_logged_in)
                self.assertEqual(res.check_failed, exp_check_failed)


if __name__ == "__main__":
    unittest.main()
