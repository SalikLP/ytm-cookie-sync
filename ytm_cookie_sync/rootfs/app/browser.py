"""Isolated Chromium controller (Xvfb/noVNC login and SQLite cookie export).

No Chrome DevTools Protocol / remote debugging is ever enabled. Chromium runs as the
non-root user 'chrome' with DBSC explicitly disabled and is always stopped via SIGINT
so in-memory cookies are flushed cleanly to SQLite.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
import platform
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import cookiedb

try:
    _TZ = ZoneInfo(os.environ.get("TZ") or "UTC")
except ZoneInfoNotFoundError:
    _TZ = timezone.utc

log = logging.getLogger("ytm_sync")

LOGIN_DISPLAY = ":99"
VNC_PORT = 5900
YTM_URL = "https://music.youtube.com/"
YT_HOSTS = (".youtube.com", "music.youtube.com", ".music.youtube.com")

# Single global lock guarding the shared :99 Xvfb display.
_DISPLAY_LOCK = threading.Lock()


class BrowserError(Exception):
    """Raised when Chromium or its cookie database cannot be accessed."""


@dataclass
class CookieExport:
    """Result of reading (and optionally HTTP-verifying) a profile's YouTube cookies."""

    logged_in: bool
    check_failed: bool
    consent: bool
    cookie: str
    names: list[str]
    complete: bool
    fingerprint: str = "-"


def profile_dir_for(profiles_root: str, instance_id: str) -> str:
    """Return an isolated profile directory path for a given MA instance_id."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (instance_id or "").strip()).strip("._")
    if not safe:
        raise BrowserError("Empty or invalid instance_id for profile directory")
    return os.path.join(profiles_root, safe)


def chromium_bin() -> str:
    """Locate the Chromium executable on PATH."""
    for name in ("chromium-browser", "chromium"):
        if path := shutil.which(name):
            return path
    raise BrowserError("Chromium not found")


def user_agent() -> str:
    """Build a Linux X11 Chromium User-Agent matching the installed binary."""
    try:
        out = subprocess.run([chromium_bin(), "--version"], capture_output=True, text=True, timeout=20).stdout
        match = re.search(r"(\d+)\.", out)
        major = match.group(1) if match else "156"
    except (BrowserError, OSError, subprocess.SubprocessError):
        major = "156"
    machine = platform.machine()
    arch = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
    return (
        f"Mozilla/5.0 (X11; Linux {arch}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


def _as_chrome_user(cmd: list[str]) -> list[str]:
    if hasattr(os, "geteuid") and os.geteuid() == 0 and shutil.which("su-exec"):
        return ["su-exec", "chrome"] + cmd
    return cmd


def _ensure_profile_dir(profile_dir: str) -> None:
    os.makedirs(profile_dir, mode=0o700, exist_ok=True)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            shutil.chown(profile_dir, user="chrome", group="chrome")
            os.chmod(profile_dir, 0o700)
        except (LookupError, OSError) as err:
            log.debug("Could not chown profile dir %s: %s", profile_dir, err)


def _remove_stale_locks(profile_dir: str) -> None:
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            os.unlink(os.path.join(profile_dir, name))
        except FileNotFoundError:
            pass
        except OSError as err:
            log.debug("Cannot remove lock file %s: %s", name, err)


def _read_yt_cookies(profile_dir: str) -> list[dict]:
    try:
        return cookiedb.read_cookies(profile_dir, YT_HOSTS)
    except (cookiedb.CookieDBError, OSError, sqlite3.Error, UnicodeDecodeError) as err:
        raise BrowserError(f"Cookie database unreadable: {err}") from err


def deep_check(cookie: str, ua: str, lang: str = "en-US") -> bool | None:
    """Perform one plain HTTP fetch to check whether YouTube treats cookies as signed in."""
    if not cookie:
        return None
    req = urllib.request.Request(
        YTM_URL,
        headers={
            "Cookie": cookie,
            "User-Agent": ua,
            "Accept-Language": f"{lang},{lang[:2]};q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read(3_000_000).decode("utf-8", errors="replace")
            final_url = resp.geturl()
    except (urllib.error.URLError, OSError) as err:
        log.warning("YouTube sign-in check unreachable (%s)", err)
        return None
    if "consent.youtube.com" in final_url:
        log.warning("YouTube sign-in check redirected to consent page (SOCS missing)")
        return None
    if '"LOGGED_IN":true' in body:
        return True
    if '"LOGGED_IN":false' in body:
        return False
    return None


def _terminate_procs(procs: list[subprocess.Popen], chrome_proc: subprocess.Popen | None) -> None:
    for proc in procs:
        if proc.poll() is None:
            sig = signal.SIGINT if proc is chrome_proc else signal.SIGTERM
            proc.send_signal(sig)
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                log.warning("Process %s did not terminate – killing it", proc.pid)
                proc.kill()


class Browser:
    """Manages isolated per-account Chromium profiles, VNC sign-in, and cookie export."""

    def __init__(self, language: str) -> None:
        self.lock = _DISPLAY_LOCK
        self._login_owns_lock = False
        self.login_procs: list[subprocess.Popen] = []
        self.login_profile_dir: str | None = None
        self.login_started = 0.0
        self.ua = user_agent()
        self.lang = {"da": "da-DK", "de": "de-DE", "en": "en-US"}.get(language, "da-DK")

    def _base_flags(self, profile_dir: str) -> list[str]:
        return [
            f"--user-data-dir={profile_dir}",
            "--password-store=basic",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
            "--no-sandbox",  # container lacks user namespaces; Chromium runs as dedicated 'chrome' user
            "--disable-features=Translate,MediaRouter,EnableBoundSessionCredentials,DeviceBoundSessions",
            f"--lang={self.lang}",
            f"--user-agent={self.ua}",
        ]

    def login_active(self) -> bool:
        return bool(self.login_procs) and self.login_procs[-1].poll() is None

    @staticmethod
    def _x11_env() -> dict[str, str]:
        return dict(os.environ, DISPLAY=LOGIN_DISPLAY, LANG="C.UTF-8", LC_ALL="C.UTF-8")

    def type_text(self, text: str, enter: bool = False) -> None:
        """Paste UTF-8 text atomically into the active X11 VNC browser via clipboard + Ctrl+V."""
        if not self.login_active():
            raise BrowserError("Sign-in mode is not active")
        if not isinstance(text, str) or not text:
            raise BrowserError("Text must be a non-empty string")
        env = self._x11_env()
        try:
            res = subprocess.run(
                ["xclip", "-display", LOGIN_DISPLAY, "-selection", "clipboard", "-in"],
                input=text.encode("utf-8"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            if res.returncode != 0:
                raise BrowserError(f"xclip clipboard load failed (exit {res.returncode})")
            try:
                subprocess.run(
                    ["xdotool", "search", "--onlyvisible", "--name", ".", "windowfocus"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
                pres = subprocess.run(
                    ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
                    env=env,
                    capture_output=True,
                    timeout=15,
                )
                if pres.returncode != 0:
                    raise BrowserError(f"xdotool paste failed (exit {pres.returncode})")
                time.sleep(0.2)
                if enter:
                    kres = subprocess.run(
                        ["xdotool", "key", "--clearmodifiers", "Return"],
                        env=env,
                        capture_output=True,
                        timeout=15,
                    )
                    if kres.returncode != 0:
                        raise BrowserError(f"xdotool key failed (exit {kres.returncode})")
            finally:
                try:
                    subprocess.run(
                        ["xclip", "-display", LOGIN_DISPLAY, "-selection", "clipboard", "-in"],
                        input=b"",
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
        except OSError as err:
            raise BrowserError(f"clipboard paste failed: {err.__class__.__name__}") from err
        except subprocess.TimeoutExpired as err:
            raise BrowserError("clipboard paste timed out") from err

    def _acquire_display_lock(self) -> None:
        if not self.lock.acquire(timeout=120):
            raise BrowserError("Browser busy")

    def _start_display_session(
        self,
        profile_dir: str,
        url: str,
        *,
        with_vnc: bool = False,
        extra_chrome_flags: tuple[str, ...] = (),
    ) -> tuple[list[subprocess.Popen], subprocess.Popen]:
        """Prepare profile_dir and spawn Xvfb (+ optional x11vnc) + non-CDP Chromium on :99."""
        started: list[subprocess.Popen] = []
        chrome: subprocess.Popen | None = None
        try:
            _ensure_profile_dir(profile_dir)
            _remove_stale_locks(profile_dir)
            env = self._x11_env()
            xvfb = subprocess.Popen(
                ["Xvfb", LOGIN_DISPLAY, "-screen", "0", "1280x900x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            started.append(xvfb)
            time.sleep(1.5)
            if with_vnc:
                vnc = subprocess.Popen(
                    [
                        "x11vnc",
                        "-display",
                        LOGIN_DISPLAY,
                        "-xkb",
                        "-localhost",
                        "-rfbport",
                        str(VNC_PORT),
                        "-forever",
                        "-shared",
                        "-nopw",
                        "-quiet",
                        "-noxdamage",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                started.append(vnc)
            chrome = subprocess.Popen(
                _as_chrome_user([chromium_bin(), *self._base_flags(profile_dir), *extra_chrome_flags, url]),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            started.append(chrome)
            return started, chrome
        except Exception:
            self._stop_display_session(started, chrome)
            raise

    @staticmethod
    def _stop_display_session(procs: list[subprocess.Popen], chrome_proc: subprocess.Popen | None) -> None:
        """Stop Chromium with SIGINT and helper display processes with SIGTERM."""
        if procs:
            _terminate_procs(list(reversed(procs)), chrome_proc)

    def _cleanup_dead_login(self) -> str | None:
        """Reap orphaned Xvfb/x11vnc processes and release lock if Chrome exited directly."""
        if self.login_active():
            return None
        if not self.login_procs and not self._login_owns_lock:
            return None
        prof = self.login_profile_dir
        if self.login_procs:
            self._stop_display_session(self.login_procs, None)
            self.login_procs = []
        self.login_profile_dir = None
        if self._login_owns_lock:
            self._login_owns_lock = False
            self.lock.release()
        log.info("Cleaned up closed sign-in browser session")
        return prof

    def start_login(self, profile_dir: str, url: str = YTM_URL) -> None:
        """Start Xvfb + x11vnc + non-CDP Chromium for interactive VNC sign-in."""
        self._cleanup_dead_login()
        if self.login_active():
            self.stop_login(verify_http=False)
        self._acquire_display_lock()
        self._login_owns_lock = True
        try:
            procs, _ = self._start_display_session(
                profile_dir,
                url,
                with_vnc=True,
                extra_chrome_flags=("--window-position=0,0", "--window-size=1280,900", "--start-maximized"),
            )
            self.login_procs = procs
            self.login_profile_dir = profile_dir
            self.login_started = time.time()
            log.info("Sign-in mode started for profile %s", os.path.basename(profile_dir))
        except Exception:
            self.login_procs = []
            self.login_profile_dir = None
            if self._login_owns_lock:
                self._login_owns_lock = False
                self.lock.release()
            raise

    def stop_login(self, verify_http: bool = True) -> CookieExport:
        """Stop VNC Chromium via SIGINT, release :99 lock, and export cookies."""
        prof = self.login_profile_dir
        if self.login_procs:
            chrome = self.login_procs[-1]
            self._stop_display_session(self.login_procs, chrome)
            self.login_procs = []
            time.sleep(2)
        self.login_profile_dir = None
        if self._login_owns_lock:
            self._login_owns_lock = False
            self.lock.release()
        if prof:
            self.log_profile(prof, "after sign-in mode")
        log.info("Sign-in mode ended")
        if not prof:
            return CookieExport(
                logged_in=False,
                check_failed=False,
                consent=False,
                cookie="",
                names=[],
                complete=False,
                fingerprint="-",
            )
        try:
            return self.export_static(prof, verify_http=verify_http)
        except BrowserError as err:
            log.warning("Post-login cookie read failed: %s", err)
            return CookieExport(
                logged_in=False,
                check_failed=False,
                consent=False,
                cookie="",
                names=[],
                complete=False,
                fingerprint="-",
            )

    def _build_cookie_export(self, profile_dir: str, cookies: list[dict], verify_http: bool) -> CookieExport:
        header = cookiedb.cookie_header(cookies)
        fp = cookiedb.fingerprint(header)
        names = sorted({c["name"] for c in cookies if not c["partitioned"]})
        complete = cookiedb.has_signin_cookies(cookies)
        consent = "SOCS" not in names
        if verify_http and complete:
            logged = deep_check(header, self.ua, self.lang)
            logged_in = logged is True
            check_failed = logged is None
        else:
            logged_in = complete
            check_failed = False
        log.info(
            "Cookie database (%s): %d YouTube cookies (%s), complete=%s, signed_in=%s, fingerprint=%s",
            os.path.basename(profile_dir),
            len(names),
            ",".join(names),
            complete,
            logged_in,
            fp,
        )
        return CookieExport(
            logged_in=logged_in,
            check_failed=check_failed,
            consent=consent,
            cookie=header,
            names=names,
            complete=complete,
            fingerprint=fp,
        )

    def refresh_headless(self, profile_dir: str, settle_seconds: int = 20) -> CookieExport:
        """Launch non-CDP Chromium silently on Xvfb :99, flush via SIGINT, and verify cookies."""
        self._cleanup_dead_login()
        if self.login_active():
            raise BrowserError("Sign-in mode active – cannot run headless refresh")
        self._acquire_display_lock()
        procs: list[subprocess.Popen] = []
        chrome: subprocess.Popen | None = None
        try:
            procs, chrome = self._start_display_session(
                profile_dir,
                YTM_URL,
                extra_chrome_flags=("--window-position=0,0", "--window-size=1280,900"),
            )
            log.info(
                "Headless refresh started for profile %s (%ds)",
                os.path.basename(profile_dir),
                settle_seconds,
            )
            if settle_seconds > 0:
                time.sleep(settle_seconds)
            self._stop_display_session(procs, chrome)
            procs.clear()
            time.sleep(1)
            self.log_profile(profile_dir, "after headless refresh")
            cookies = _read_yt_cookies(profile_dir)
        finally:
            if procs:
                self._stop_display_session(procs, chrome)
            self.lock.release()
        return self._build_cookie_export(profile_dir, cookies, verify_http=True)

    def export_static(self, profile_dir: str, verify_http: bool = False) -> CookieExport:
        """Read YouTube cookies from profile_dir SQLite without launching Chromium."""
        self._cleanup_dead_login()
        if self.login_active():
            raise BrowserError("Sign-in mode active – export only after sign-in finishes")
        self._acquire_display_lock()
        try:
            cookies = _read_yt_cookies(profile_dir)
        finally:
            self.lock.release()
        return self._build_cookie_export(profile_dir, cookies, verify_http=verify_http)

    @staticmethod
    def peek_signin(profile_dir: str) -> tuple[bool, str]:
        """Return (has_required_signin_cookies, fingerprint) for a profile directory."""
        try:
            cookies = _read_yt_cookies(profile_dir)
        except BrowserError:
            return False, "-"
        return cookiedb.has_signin_cookies(cookies), cookiedb.fingerprint(cookiedb.cookie_header(cookies))

    @staticmethod
    def log_profile(profile_dir: str, when: str) -> None:
        """Log non-secret cookie database diagnostics (byte size and mtime)."""
        try:
            st = os.stat(cookiedb.find_db(profile_dir))
            log.info(
                "Profile %s (%s): cookie DB %d bytes, modified %s",
                os.path.basename(profile_dir),
                when,
                st.st_size,
                datetime.fromtimestamp(st.st_mtime, _TZ).strftime("%Y-%m-%d %H:%M:%S"),
            )
        except (cookiedb.CookieDBError, OSError) as err:
            log.info("Profile %s (%s): no cookie DB (%s)", os.path.basename(profile_dir), when, err)
