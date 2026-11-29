import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

APP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "ytm_cookie_sync", "rootfs", "app")
)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import browser as browser_mod  # noqa: E402
from browser import Browser, CookieExport, profile_dir_for  # noqa: E402
from coordinator import Coordinator, State  # noqa: E402
from ma_client import MAAccount  # noqa: E402
from texts import Translator  # noqa: E402


class FakeMA:
    def __init__(self, accounts: list[MAAccount]):
        self.accounts = accounts
        self.pushed: list[tuple[str, str, str]] = []
        self.push_result = (True, "Music Assistant accepted the cookies")

    def list_ytmusic_accounts(self) -> list[MAAccount]:
        return list(self.accounts)

    def push_cookie(self, instance_id: str, cookie: str, username: str = "") -> tuple[bool, str]:
        self.pushed.append((instance_id, cookie, username))
        return self.push_result


class FakeBrowser:
    def __init__(self):
        self.started_logins: list[tuple[str, str]] = []
        self.stopped_count = 0
        self.exported_profiles: list[tuple[str, bool]] = []
        self.headless_calls: list[tuple[str, int]] = []
        self._login_active = False
        self.login_started = 0.0
        self.peek_result = (False, "-")
        self.stop_export = CookieExport(
            logged_in=True,
            check_failed=False,
            consent=False,
            cookie="__Secure-3PAPISID=x; SAPISID=y; LOGIN_INFO=z",
            names=["LOGIN_INFO", "SAPISID", "__Secure-3PAPISID", "SOCS"],
            complete=True,
            fingerprint="a1b2c3d4e5",
        )
        self.headless_export = CookieExport(
            logged_in=False,
            check_failed=False,
            consent=False,
            cookie="",
            names=[],
            complete=False,
            fingerprint="-",
        )
        self.static_export = self.stop_export

    def login_active(self) -> bool:
        return self._login_active

    def start_login(self, profile_dir: str, url: str) -> None:
        self._login_active = True
        self.login_started = 1000.0
        self.started_logins.append((profile_dir, url))

    def stop_login(self, verify_http: bool = True) -> CookieExport:
        self._login_active = False
        self.stopped_count += 1
        return self.stop_export

    def refresh_headless(self, profile_dir: str, settle_seconds: int = 20) -> CookieExport:
        self.headless_calls.append((profile_dir, settle_seconds))
        return self.headless_export

    def export_static(self, profile_dir: str, verify_http: bool = False) -> CookieExport:
        self.exported_profiles.append((profile_dir, verify_http))
        return self.static_export

    def peek_signin(self, profile_dir: str) -> tuple[bool, str]:
        return self.peek_result


class _FakeProc:
    def __init__(self, cmd: list[str]) -> None:
        self.cmd = cmd
        self.pid = 4242
        self._exited = False

    def poll(self):
        return 0 if self._exited else None

    def send_signal(self, sig: int) -> None:
        self._exited = True

    def wait(self, timeout: float | None = None) -> int:
        self._exited = True
        return 0

    def kill(self) -> None:
        self._exited = True


class FakeHA:
    def __init__(self):
        self.sensors: list[dict] = []
        self.events: list[dict] = []
        self.notifications: list[tuple[str, str]] = []
        self.dismiss_calls = 0

    def set_sensor(self, payload: dict) -> None:
        self.sensors.append(payload)

    def fire_status_refresh(self, payload: dict | None = None) -> None:
        self.events.append(payload or {})

    def notify(self, title: str, message: str) -> None:
        self.notifications.append((title, message))

    def dismiss(self) -> None:
        self.dismiss_calls += 1


class CoordinatorAndBrowserTests(unittest.TestCase):
    def _accounts(self) -> list[MAAccount]:
        return [
            MAAccount("ytmusic--KHyR24ng", "Salik YT Music", True, True, True, "loaded", None, "salik@example.com"),
            MAAccount("ytmusic--iiwuaW3H", "Minik YT Music", True, True, True, "loaded", None, "minik@example.com"),
            MAAccount(
                "ytmusic--nqh6Evkn",
                "Pipaluk YT Music",
                True,
                False,
                False,
                "auth_required",
                "Expired",
                "pipaluk@example.com",
            ),
        ]

    def test_legacy_v1_state_ignored_and_no_raw_cookies_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "state.json")
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump({"status": "ok", "pushed_cookie": "SAPISID=TOP_SECRET"}, fh)

            st = State(state_path)
            self.assertEqual(st["version"], 2)
            self.assertEqual(st["accounts"], {})
            st.save()
            with open(state_path, encoding="utf-8") as fh:
                raw = fh.read()
            self.assertNotIn("TOP_SECRET", raw)

    def test_unmanaged_ok_preserved_and_login_autofinish_flow(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            ma = FakeMA(self._accounts())
            browser = FakeBrowser()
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

            # 1. Check: Salik & Minik -> unmanaged_ok; Pipaluk -> login_required; no browser launch
            coord.check()
            self.assertEqual(browser.started_logins, [])
            self.assertEqual(browser.exported_profiles, [])
            self.assertEqual(coord.state["status"], "login_required")
            accts = coord.state["accounts"]
            self.assertEqual(accts["ytmusic--KHyR24ng"]["profile_state"], "unmanaged_ok")
            self.assertEqual(accts["ytmusic--iiwuaW3H"]["profile_state"], "unmanaged_ok")
            self.assertEqual(accts["ytmusic--nqh6Evkn"]["profile_state"], "login_required")
            self.assertEqual(len(ha.events), 1)
            sensor_json = json.dumps(ha.sensors[-1])
            self.assertNotIn("SAPISID=", sensor_json)

            # 2. Start VNC login for Pipaluk (auto-picks broken account when instance_id=None)
            coord.handle(("login", None))
            self.assertEqual(len(browser.started_logins), 1)
            prof_dir, url = browser.started_logins[0]
            self.assertTrue(prof_dir.endswith("ytmusic--nqh6Evkn"))
            self.assertIn("Email=pipaluk%40example.com", url)
            self.assertEqual(coord.state["status"], "login_mode")

            # 3. Simulate new sign-in cookies landing and stabilizing for 45 seconds
            browser.peek_result = (True, "newfp12345")
            self.assertFalse(coord.tick_login())
            now[0] += 44.0
            self.assertFalse(coord.tick_login())
            now[0] += 1.0
            self.assertTrue(coord.tick_login())

            # Verify stop_login -> push_cookie -> ok -> ytmusic_status_refresh fired
            self.assertEqual(browser.stopped_count, 1)
            self.assertEqual(len(ma.pushed), 1)
            self.assertEqual(ma.pushed[0][0], "ytmusic--nqh6Evkn")
            self.assertEqual(ma.pushed[0][2], "pipaluk@example.com")
            self.assertEqual(coord.state["accounts"]["ytmusic--nqh6Evkn"]["profile_state"], "ok")
            self.assertEqual(coord.state["accounts"]["ytmusic--nqh6Evkn"]["pushed_fingerprint"], "a1b2c3d4e5")
            self.assertEqual(coord.state["status"], "ok")
            self.assertGreaterEqual(len(ha.events), 2)

            # Ensure state.json never stores raw cookies
            with open(os.path.join(tmp, "state.json"), encoding="utf-8") as fh:
                saved_raw = fh.read()
            self.assertNotIn("SAPISID=", saved_raw)
            self.assertNotIn("LOGIN_INFO=", saved_raw)

    def test_browser_flags_and_profile_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = profile_dir_for(tmp, "ytmusic--KHyR24ng")
            p2 = profile_dir_for(tmp, "../evil/path")
            self.assertNotEqual(p1, p2)
            self.assertTrue(os.path.dirname(p2) == tmp)

            spawned: list[_FakeProc] = []

            def fake_popen(cmd, **kwargs):
                proc = _FakeProc(cmd)
                spawned.append(proc)
                return proc

            b = Browser("en")
            with (
                patch.object(browser_mod, "chromium_bin", return_value="/usr/bin/chromium"),
                patch.object(browser_mod.subprocess, "Popen", side_effect=fake_popen),
                patch.object(browser_mod.time, "sleep"),
            ):
                b.start_login(p1)
                self.assertTrue(b.login_active())
                b.stop_login(verify_http=False)

            chrome_cmd = next(p.cmd for p in spawned if "/usr/bin/chromium" in p.cmd)
            vnc_cmd = next(p.cmd for p in spawned if p.cmd[0] == "x11vnc")
            self.assertIn("-xkb", vnc_cmd)
            self.assertIn(f"--user-data-dir={p1}", chrome_cmd)
            self.assertIn("--password-store=basic", chrome_cmd)
            disabled = next(f for f in chrome_cmd if f.startswith("--disable-features="))
            self.assertIn("EnableBoundSessionCredentials", disabled)
            self.assertIn("DeviceBoundSessions", disabled)
            self.assertFalse(any("remote-debugging" in f for f in chrome_cmd))

    def test_all_providers_disabled_reports_no_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            disabled_only = [
                MAAccount("ytmusic--1", "YT 1", False, False, False, "disabled", None, "a@example.com"),
                MAAccount("ytmusic--2", "YT 2", False, False, False, "disabled", None, "b@example.com"),
            ]
            ha = FakeHA()
            coord = Coordinator(
                opt={"language": "en", "dry_run": False},
                ma=FakeMA(disabled_only),
                browser=FakeBrowser(),
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
            )
            coord.check()
            self.assertEqual(coord.state["status"], "no_provider")
            self.assertEqual(ha.sensors[-1]["status"], "no_provider")
            self.assertEqual(coord.status_payload()["status"], "no_provider")

    def test_deep_check_disabled_by_default_and_heals_when_enabled(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            prof_dir = profile_dir_for(os.path.join(tmp, "profiles"), "ytmusic--salik")
            db_path = os.path.join(prof_dir, "Default", "Network", "Cookies")
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            with open(db_path, "wb") as fh:
                fh.write(b"dummy")

            healthy = [
                MAAccount("ytmusic--salik", "Salik YT Music", True, True, True, "loaded", None, "salik@example.com"),
            ]
            ma = FakeMA(healthy)
            browser = FakeBrowser()
            ha = FakeHA()

            # deep_check_hours=0 keeps HTTP static verification disabled
            coord_off = Coordinator(
                opt={"language": "en", "deep_check_hours": 0},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
                clock=lambda: now[0],
            )
            coord_off.check()
            now[0] += 48 * 3600
            coord_off.check()
            self.assertEqual(browser.exported_profiles, [])
            self.assertEqual(browser.headless_calls, [])

            # deep_check_hours=1 verifies static cookies once per hour and heals if logged_in=False
            coord_on = Coordinator(
                opt={"language": "en", "deep_check_hours": 1, "headless_settle_seconds": 15},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
                clock=lambda: now[0],
            )
            coord_on.check()
            self.assertEqual(browser.exported_profiles, [(prof_dir, True)])
            self.assertEqual(browser.headless_calls, [])

            # Within 1 hour, deep check does not run again
            now[0] += 30 * 60
            coord_on.check()
            self.assertEqual(len(browser.exported_profiles), 1)

            # After 1 hour, static check reports signed out -> triggers silent self-heal
            now[0] += 31 * 60
            browser.static_export = CookieExport(False, False, False, "PREF=1", ["PREF"], False, "-")
            browser.headless_export = CookieExport(
                logged_in=True,
                check_failed=False,
                consent=False,
                cookie="__Secure-3PAPISID=new; SAPISID=new; LOGIN_INFO=new",
                names=["LOGIN_INFO", "SAPISID", "__Secure-3PAPISID"],
                complete=True,
                fingerprint="healedfp01",
            )
            coord_on.check()
            self.assertEqual(len(browser.exported_profiles), 2)
            self.assertEqual(browser.headless_calls, [(prof_dir, 15)])
            self.assertEqual(len(ma.pushed), 1)
            self.assertEqual(coord_on.state["accounts"]["ytmusic--salik"]["profile_state"], "ok")
            self.assertEqual(coord_on.state["status"], "ok")

    def test_dry_run_and_broken_existing_profile_stays_login_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Create a dummy cookie DB file for Pipaluk so profile_exists() is True
            prof_dir = profile_dir_for(os.path.join(tmp, "profiles"), "ytmusic--nqh6Evkn")
            db_path = os.path.join(prof_dir, "Default", "Network", "Cookies")
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            with open(db_path, "wb") as fh:
                fh.write(b"dummy")

            accts = [
                MAAccount("ytmusic--KHyR24ng", "Salik YT Music", False, False, False, "disabled", None, ""),
                MAAccount("ytmusic--nqh6Evkn", "Pipaluk YT Music", True, False, False, "auth_required", "Expired", "pipaluk@example.com"),
            ]
            ma = FakeMA(accts)
            browser = FakeBrowser()
            ha = FakeHA()
            coord = Coordinator(
                opt={"language": "en", "dry_run": True, "max_retries": 3},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
            )
            coord.check()
            self.assertEqual(coord.state["accounts"]["ytmusic--KHyR24ng"]["profile_state"], "disabled")
            self.assertEqual(coord.state["accounts"]["ytmusic--nqh6Evkn"]["profile_state"], "login_required")
            events_after_first = len(ha.events)

            # Second check with unchanged DB mtime does not re-notify or re-fire event
            coord.check()
            self.assertEqual(coord.state["accounts"]["ytmusic--nqh6Evkn"]["profile_state"], "login_required")
            self.assertEqual(len(ha.events), events_after_first)

            # Dry-run login_done does not push to MA
            coord.handle(("login", "ytmusic--nqh6Evkn"))
            coord.handle(("login_done", None))
            self.assertEqual(ma.pushed, [])
            self.assertEqual(coord.state["accounts"]["ytmusic--nqh6Evkn"]["profile_state"], "dry_run")
            self.assertEqual(coord.state["status"], "dry_run")

    def test_login_done_without_signin_stays_login_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            ma = FakeMA(self._accounts())
            browser = FakeBrowser()
            browser.stop_export = CookieExport(False, False, False, "", [], False, "-")
            ha = FakeHA()
            coord = Coordinator(
                opt={"language": "en", "dry_run": False, "max_retries": 3},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("en"),
                data_dir=tmp,
            )
            coord.handle(("login", "ytmusic--nqh6Evkn"))
            coord.handle(("login_done", None))
            self.assertEqual(ma.pushed, [])
            self.assertEqual(coord.state["accounts"]["ytmusic--nqh6Evkn"]["profile_state"], "login_required")
            self.assertEqual(coord.state["status"], "login_required")
            self.assertGreaterEqual(len(ha.events), 1)

    def test_closed_chrome_in_vnc_reopens_without_lock_deadlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = profile_dir_for(tmp, "ytmusic--KHyR24ng")
            spawned: list[_FakeProc] = []

            def fake_popen(cmd, **kwargs):
                proc = _FakeProc(cmd)
                spawned.append(proc)
                return proc

            b = Browser("da")
            with (
                patch.object(browser_mod, "chromium_bin", return_value="/usr/bin/chromium"),
                patch.object(browser_mod.subprocess, "Popen", side_effect=fake_popen),
                patch.object(browser_mod.time, "sleep"),
            ):
                b.start_login(p1)
                self.assertTrue(b.login_active())
                # Simulate user closing Chromium inside VNC while Xvfb & x11vnc remain alive
                first_chrome = spawned[-1]
                first_chrome._exited = True
                self.assertFalse(b.login_active())

                # Re-opening sign-in must clean up Xvfb/x11vnc, release the display lock, and start a fresh browser
                b.start_login(p1)
                self.assertTrue(b.login_active())
                self.assertTrue(spawned[0]._exited)  # first Xvfb stopped
                self.assertTrue(spawned[1]._exited)  # first x11vnc stopped
                b.stop_login(verify_http=False)

    def test_login_cancel_and_window_close_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            healthy_only = [
                MAAccount("ytmusic--KHyR24ng", "Salik YT Music", True, True, True, "loaded", None, "salik@example.com"),
                MAAccount("ytmusic--iiwuaW3H", "Minik YT Music", True, True, True, "loaded", None, "minik@example.com"),
            ]
            ma = FakeMA(healthy_only)
            browser = FakeBrowser()
            ha = FakeHA()
            coord = Coordinator(
                opt={"language": "da", "dry_run": False},
                ma=ma,
                browser=browser,
                ha=ha,
                t=Translator("da"),
                data_dir=tmp,
            )
            coord.check()
            self.assertEqual(coord.state["accounts"]["ytmusic--KHyR24ng"]["profile_state"], "unmanaged_ok")
            payload = coord.status_payload()
            self.assertEqual(payload["accounts"][0]["has_profile"], False)

            # 1. Start sign-in, then explicit login_cancel keeps unmanaged_ok
            coord.handle(("login", "ytmusic--KHyR24ng"))
            self.assertEqual(coord.state["status"], "login_mode")
            coord.handle(("login_cancel", None))
            self.assertEqual(coord.state["status"], "ok")
            self.assertEqual(coord.state["accounts"]["ytmusic--KHyR24ng"]["profile_state"], "unmanaged_ok")
            self.assertIsNone(coord.state["active_login_instance"])

            # 2. Premature login_done without cookies on healthy MA account does NOT mark login_required
            browser.stop_export = CookieExport(False, False, False, "", [], False, "-")
            coord.handle(("login", "ytmusic--KHyR24ng"))
            coord.handle(("login_done", None))
            self.assertEqual(coord.state["status"], "ok")
            self.assertEqual(coord.state["accounts"]["ytmusic--KHyR24ng"]["profile_state"], "unmanaged_ok")

            # 3. Direct browser close without new cookies cancels cleanly via tick_login
            coord.handle(("login", "ytmusic--KHyR24ng"))
            browser._login_active = False
            browser.peek_result = (False, "-")
            self.assertTrue(coord.tick_login())
            self.assertEqual(coord.state["status"], "ok")
            self.assertEqual(coord.state["accounts"]["ytmusic--KHyR24ng"]["profile_state"], "unmanaged_ok")

            # 4. Direct browser close AFTER valid sign-in pushes cookies to MA -> ok
            browser.stop_export = CookieExport(
                True,
                False,
                False,
                "__Secure-3PAPISID=x; SAPISID=y; LOGIN_INFO=z",
                ["LOGIN_INFO", "SAPISID", "__Secure-3PAPISID"],
                True,
                "newfp999",
            )
            coord.handle(("login", "ytmusic--KHyR24ng"))
            browser._login_active = False
            browser.peek_result = (True, "newfp999")
            self.assertTrue(coord.tick_login())
            self.assertEqual(len(ma.pushed), 1)
            self.assertEqual(coord.state["accounts"]["ytmusic--KHyR24ng"]["profile_state"], "ok")
            self.assertEqual(coord.state["status"], "ok")


if __name__ == "__main__":
    unittest.main()
