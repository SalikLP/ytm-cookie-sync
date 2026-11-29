"""YTM Cookie Sync – multi-account YouTube Music cookie synchronization service.

Principles:
- No passwords, no automated Google sign-in, no CAPTCHA/2FA circumvention. The user
  signs in interactively (noVNC via Home Assistant ingress).
- Cookies, tokens, authorization headers, and typed payloads are never logged.
- Cookies are read directly from isolated Chromium SQLite profiles without CDP.
- Cookies are pushed to Music Assistant through its official provider reconfigure flow.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from browser import Browser  # noqa: E402
from coordinator import Coordinator, HomeAssistant  # noqa: E402
from ma_client import MusicAssistantClient  # noqa: E402
from panel import HTTP_PORT, ThreadingServer, make_handler, parse_stdin_command  # noqa: E402
from texts import Translator  # noqa: E402

try:
    TZ = ZoneInfo(os.environ.get("TZ") or "UTC")
except ZoneInfoNotFoundError:
    TZ = timezone.utc

OPTIONS_FILE = "/data/options.json"
MA_POLL = 15


class RedactFilter(logging.Filter):
    """Last line of defence: strip cookie pairs, Bearer tokens, JWTs, and secret key-values."""

    PATTERNS = [
        (
            re.compile(
                r"((?:__Secure-[\w-]+|__Host-[\w-]+|SAPISID|APISID|HSID|SSID|SID|LOGIN_INFO|SIDCC|PREF|SOCS|VISITOR_[\w]+)=)[^;\s\"']+"
            ),
            r"\1***",
        ),
        (re.compile(r"(?i)(bearer\s+)[\w\-.~+/=]+"), r"\1***"),
        (re.compile(r'(?i)("?(?:token|cookie|authorization|text|password)"?\s*[:=]\s*")((?:\\.|[^"\\])*)(")'), r"\1***\3"),
        (re.compile(r"(?i)('?(?:token|cookie|authorization|text|password)'?\s*[:=]\s*')((?:\\.|[^'\\])*)(')"), r"\1***\3"),
        (re.compile(r"(?i)((?:token|cookie|authorization|text|password)\s*[:=]\s*)[^\s\"',}]+"), r"\1***"),
        (re.compile(r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]+"), "***JWT***"),
    ]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for pat, rep in self.PATTERNS:
            msg = pat.sub(rep, msg)
        record.msg, record.args = msg, ()
        return True


log = logging.getLogger("ytm_sync")


def setup_logging(level: str) -> None:
    """Configure stdout logging with RedactFilter enabled."""
    handler = logging.StreamHandler(sys.stdout)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, TZ).timetuple()
    handler.setFormatter(fmt)
    handler.addFilter(RedactFilter())
    log.handlers[:] = [handler]
    log.setLevel(getattr(logging, level.upper(), logging.INFO))


class Service:
    """Service runner wiring config, HTTP/VNC panel, stdin commands, and Coordinator."""

    def __init__(
        self,
        options_file: str = OPTIONS_FILE,
        data_dir: str = "/data",
        clock: Callable[[], float] = time.time,
    ) -> None:
        with open(options_file, encoding="utf-8") as fh:
            self.opt = json.load(fh)
        setup_logging(self.opt.get("log_level", "info"))
        self.clock = clock
        self.language = self.opt.get("language", "da")
        self.t = Translator(self.language)
        self.ha = HomeAssistant(self.opt.get("notify_service", ""), self.t)
        self.ma = MusicAssistantClient(self.opt.get("ma_url", ""), self.opt.get("ma_token", ""))
        self.browser = Browser(self.language)
        self.coordinator = Coordinator(
            opt=self.opt,
            ma=self.ma,
            browser=self.browser,
            ha=self.ha,
            t=self.t,
            data_dir=data_dir,
            clock=self.clock,
        )
        self.interval = int(self.opt.get("check_interval_minutes", 20)) * 60
        self.ma_reachable: bool | None = None
        self.next_ma_poll = 0.0
        self.next_sensor_check = self.clock() + 60

    def stdin_reader(self) -> None:
        for line in sys.stdin:
            parsed = parse_stdin_command(line)
            if parsed:
                self.coordinator.commands.put(parsed)

    def _background_tick(self, next_check: float) -> float:
        now = self.clock()
        if now >= self.next_ma_poll:
            self.next_ma_poll = now + MA_POLL
            up = self.ma.reachable()
            if up and self.ma_reachable is False:
                log.info("Music Assistant reachable again (restart detected) – checking in 60 s")
                next_check = now + 60
            elif not up and self.ma_reachable:
                log.info("Music Assistant unreachable (restarting?)")
            self.ma_reachable = up
        if now >= self.next_sensor_check:
            self.next_sensor_check = now + 60
            if self.ha.sensor_missing():
                log.info("Sensor missing in Home Assistant (restart?) – publishing it again")
                self.ha.set_sensor(self.coordinator.sensor_payload())
        self.coordinator.tick_login()
        return next_check

    def step(self, cmd: Any, next_check: float) -> float:
        """Process one service tick: MA/HA polls, queued command, or periodic check."""
        next_check = self._background_tick(next_check)
        if cmd:
            self.coordinator.handle(cmd)
        elif self.clock() >= next_check and not self.browser.login_active():
            self.coordinator.check()
            next_check = self.clock() + self.interval
        return next_check

    def run(self) -> None:
        log.info(
            "YTM Cookie Sync starting – check interval %d min, deep check %s h, dry_run=%s, language=%s",
            self.interval // 60,
            self.opt.get("deep_check_hours", 0) or "off",
            self.coordinator.dry_run,
            self.language,
        )
        server = ThreadingServer(("0.0.0.0", HTTP_PORT), make_handler(self.coordinator))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        threading.Thread(target=self.stdin_reader, daemon=True).start()
        signal.signal(signal.SIGTERM, lambda *_: self.coordinator.commands.put(("__stop__", None)))
        next_check = self.clock() + 20
        while True:
            try:
                cmd = self.coordinator.commands.get(timeout=min(max(1, next_check - self.clock()), MA_POLL))
            except queue.Empty:
                cmd = None
            if isinstance(cmd, tuple) and cmd[0] == "__stop__":
                break
            try:
                next_check = self.step(cmd, next_check)
            except Exception as err:  # the service must never die from a single error
                log.exception("Unexpected error: %s", err)
                self.coordinator.state["status"] = "error"
                self.coordinator.state["message"] = self.t("internal_error", err=err.__class__.__name__)
                self.coordinator.state.save()
                self.ha.set_sensor(self.coordinator.sensor_payload())
                next_check = time.time() + self.interval
        log.info("Service stopping")
        self.browser.stop_login(verify_http=False)
        server.shutdown()


if __name__ == "__main__":
    Service().run()
