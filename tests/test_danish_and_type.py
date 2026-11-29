import http.client
import io
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

APP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "ytm_cookie_sync", "rootfs", "app")
)
ADDON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ytm_cookie_sync"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import browser as browser_mod  # noqa: E402
from browser import Browser, BrowserError, CookieExport  # noqa: E402
from coordinator import Coordinator  # noqa: E402
from ma_client import MAAccount  # noqa: E402
from panel import ThreadingServer, make_handler  # noqa: E402
from texts import TEXTS, Translator  # noqa: E402
from ytm_sync import RedactFilter  # noqa: E402


class _FakeProc:
    def __init__(self, cmd: list[str]) -> None:
        self.cmd = cmd
        self.pid = 5150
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


class FakeMA:
    def __init__(self, accounts: list[MAAccount]):
        self.accounts = accounts

    def list_ytmusic_accounts(self) -> list[MAAccount]:
        return list(self.accounts)

    def push_cookie(self, instance_id: str, cookie: str, username: str = "") -> tuple[bool, str]:
        return True, "ok"


class FakeLoginBrowser:
    def __init__(self):
        self.started: list[tuple[str, str]] = []
        self._active = False
        self.typed: list[tuple[str, bool]] = []

    def login_active(self) -> bool:
        return self._active

    def start_login(self, profile_dir: str, url: str) -> None:
        self._active = True
        self.started.append((profile_dir, url))

    def stop_login(self, verify_http: bool = True) -> CookieExport:
        self._active = False
        return CookieExport(False, False, False, "", [], False, "-")

    def peek_signin(self, profile_dir: str) -> tuple[bool, str]:
        return False, "-"

    def type_text(self, text: str, enter: bool = False) -> None:
        if not self._active:
            raise BrowserError("Sign-in mode is not active")
        self.typed.append((text, enter))


class FakeHA:
    def set_sensor(self, payload: dict) -> None:
        pass

    def fire_status_refresh(self, payload: dict | None = None) -> None:
        pass

    def notify(self, title: str, message: str) -> None:
        pass

    def dismiss(self) -> None:
        pass


class FakeController:
    def __init__(self):
        self.commands: queue.Queue = queue.Queue()
        self.browser = FakeLoginBrowser()

    def status_payload(self) -> dict:
        return {
            "status": "login_required",
            "login_active": self.browser.login_active(),
            "language": "da",
            "accounts": [{"instance_id": "ytmusic--nqh6Evkn", "name": "Pipaluk YT Music"}],
        }


def _parse_yaml_keys(path: str) -> list[str]:
    keys = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("  ") and not line.startswith("    ") and line.strip().endswith(":"):
                keys.append(line.strip()[:-1])
    return keys


class DanishAndTypeTests(unittest.TestCase):
    def test_danish_defaults_and_en_de_switching(self):
        with open(os.path.join(ADDON_DIR, "config.yaml"), encoding="utf-8") as fh:
            cfg = fh.read()
        self.assertIn("language: da", cfg)
        self.assertIn("language: list(da|en|de)", cfg)

        en_keys = _parse_yaml_keys(os.path.join(ADDON_DIR, "translations", "en.yaml"))
        de_keys = _parse_yaml_keys(os.path.join(ADDON_DIR, "translations", "de.yaml"))
        da_path = os.path.join(ADDON_DIR, "translations", "da.yaml")
        self.assertTrue(os.path.exists(da_path))
        da_keys = _parse_yaml_keys(da_path)
        self.assertEqual(da_keys, en_keys)
        self.assertEqual(da_keys, de_keys)

        self.assertEqual(set(TEXTS["da"].keys()), set(TEXTS["en"].keys()))
        self.assertEqual(set(TEXTS["da"].keys()), set(TEXTS["de"].keys()))

        t_default = Translator()
        self.assertEqual(t_default.lang, "da")
        self.assertEqual(t_default("ok"), TEXTS["da"]["ok"])

        t_unknown = Translator("fr")
        self.assertEqual(t_unknown.lang, "da")
        self.assertEqual(t_unknown("ok"), TEXTS["da"]["ok"])

        self.assertEqual(Translator("en")("ok"), TEXTS["en"]["ok"])
        self.assertEqual(Translator("de")("ok"), TEXTS["de"]["ok"])

        self.assertEqual(Browser("da").lang, "da-DK")
        self.assertEqual(Browser("en").lang, "en-US")
        self.assertEqual(Browser("de").lang, "de-DE")

        with tempfile.TemporaryDirectory() as tmp:
            coord = Coordinator(
                opt={},
                ma=FakeMA([]),
                browser=FakeLoginBrowser(),
                ha=FakeHA(),
                t=Translator(),
                data_dir=tmp,
            )
            self.assertEqual(coord.language, "da")
            self.assertEqual(coord.status_payload()["language"], "da")

        with open(os.path.join(APP_DIR, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("da: {", html)
        self.assertIn("en: {", html)
        self.assertIn("de: {", html)
        self.assertIn("let L = I18N.da;", html)
        self.assertIn('type="password"', html)
        self.assertIn("profile_state === 'login_required'", html)

    def test_servicelogin_email_prefill(self):
        accounts = [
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
            MAAccount(
                "ytmusic--brand",
                "Brand YT Music",
                True,
                False,
                False,
                "auth_required",
                "Expired",
                "BrandChannel",
            ),
        ]
        for lang in ("da", "en", "de"):
            with tempfile.TemporaryDirectory() as tmp:
                browser = FakeLoginBrowser()
                coord = Coordinator(
                    opt={"language": lang},
                    ma=FakeMA(accounts),
                    browser=browser,
                    ha=FakeHA(),
                    t=Translator(lang),
                    data_dir=tmp,
                )
                coord.check()
                coord.login("ytmusic--nqh6Evkn")
                _, url = browser.started[-1]
                self.assertTrue(
                    url.startswith(f"https://accounts.google.com/ServiceLogin?service=youtube&hl={lang}&passive=true")
                )
                self.assertIn("continue=https%3A%2F%2Fmusic.youtube.com%2F", url)
                self.assertIn("Email=pipaluk%40example.com", url)

                coord.login("ytmusic--brand")
                _, brand_url = browser.started[-1]
                self.assertEqual(brand_url, "https://music.youtube.com/")

    def test_type_text_stdin_piping_no_argv_leak(self):
        b = Browser("da")
        with self.assertRaises(BrowserError):
            b.type_text("secret")

        runs: list[tuple[list[str], dict]] = []
        fail_paste = [False]

        def fake_run(cmd, **kwargs):
            runs.append((cmd, kwargs))
            rc = 1 if (fail_paste[0] and cmd == ["xdotool", "key", "--clearmodifiers", "ctrl+v"]) else 0
            return type("Completed", (), {"returncode": rc, "stdout": "", "stderr": ""})()

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(browser_mod, "chromium_bin", return_value="/usr/bin/chromium"),
                mock.patch.object(browser_mod.subprocess, "Popen", side_effect=lambda cmd, **kw: _FakeProc(cmd)),
                mock.patch.object(browser_mod.time, "sleep"),
                mock.patch.object(browser_mod.subprocess, "run", side_effect=fake_run),
            ):
                b.start_login(tmp)
                try:
                    secret = "p@ss word!\"'æøå"
                    b.type_text(secret, enter=True)
                    self.assertEqual(
                        [cmd for cmd, _ in runs],
                        [
                            ["xclip", "-display", ":99", "-selection", "clipboard", "-in"],
                            ["xdotool", "search", "--onlyvisible", "--name", ".", "windowfocus"],
                            ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
                            ["xdotool", "key", "--clearmodifiers", "Return"],
                            ["xclip", "-display", ":99", "-selection", "clipboard", "-in"],
                        ],
                    )
                    load_cmd, load_kw = runs[0]
                    self.assertFalse(any(secret in str(arg) for arg in load_cmd))
                    self.assertEqual(load_kw["input"], secret.encode("utf-8"))
                    self.assertEqual(load_kw["stdout"], subprocess.DEVNULL)
                    self.assertEqual(load_kw["stderr"], subprocess.DEVNULL)
                    self.assertEqual(load_kw["env"]["DISPLAY"], ":99")
                    self.assertEqual(load_kw["env"]["LANG"], "C.UTF-8")
                    self.assertEqual(runs[-1][1]["input"], b"")
                    self.assertEqual(runs[-1][1]["stdout"], subprocess.DEVNULL)

                    runs.clear()
                    b.type_text("no-enter", enter=False)
                    self.assertEqual(
                        [cmd for cmd, _ in runs],
                        [
                            ["xclip", "-display", ":99", "-selection", "clipboard", "-in"],
                            ["xdotool", "search", "--onlyvisible", "--name", ".", "windowfocus"],
                            ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
                            ["xclip", "-display", ":99", "-selection", "clipboard", "-in"],
                        ],
                    )
                    self.assertEqual(runs[0][1]["input"], b"no-enter")
                    self.assertEqual(runs[-1][1]["input"], b"")

                    # Even when xdotool paste fails, clipboard is wiped in finally
                    runs.clear()
                    fail_paste[0] = True
                    with self.assertRaises(BrowserError):
                        b.type_text("fail-still-wipes", enter=True)
                    self.assertEqual(runs[-1][0], ["xclip", "-display", ":99", "-selection", "clipboard", "-in"])
                    self.assertEqual(runs[-1][1]["input"], b"")

                    with self.assertRaises(BrowserError):
                        b.type_text("", enter=False)
                finally:
                    b.stop_login(verify_http=False)

    def test_index_html_send_text_error_handling(self):
        with open(os.path.join(APP_DIR, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("if (!resp.ok)", html)
        self.assertIn("typeErr:", html)

        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required to execute index.html sendText behavior test")
        match = re.search(r"<script>([\s\S]*?)</script>", html)
        self.assertIsNotNone(match)
        script_src = match.group(1)

        driver = r"""
const assert = require('assert');
const vm = require('vm');
const els = new Proxy({}, {
  get(target, prop) {
    if (!target[prop]) {
      target[prop] = {
        id: prop, value: '', type: prop === 't_in' ? 'password' : '',
        textContent: '', innerHTML: '', placeholder: '', style: {},
        addEventListener() {}, appendChild() {}, focus() {},
      };
    }
    return target[prop];
  }
});
let nextFetch;
const ctx = {
  document: {
    getElementById: (id) => els[id],
    createElement: () => ({ value: '', textContent: '', className: '', onclick: null }),
  },
  location: { pathname: '/' },
  setInterval: () => 1,
  setTimeout: () => 1,
  encodeURIComponent,
  fetch: (url) => {
    if (String(url).includes('api/status')) {
      return Promise.resolve({ ok: true, json: async () => ({ status: 'login_mode', login_active: true, message: '', accounts: [] }) });
    }
    return nextFetch();
  },
};
vm.createContext(ctx);
vm.runInContext(process.argv[1], ctx);

(async () => {
  const secret = 'MySecretPass!';
  // 1. Non-ok HTTP response preserves input and displays localized error without echoing secret
  els.t_in.value = secret;
  nextFetch = async () => ({ ok: false, status: 409 });
  await ctx.sendText(true);
  assert.strictEqual(els.t_in.value, secret);
  assert.ok(els.st.textContent.includes('Kunne ikke sende tekst'));
  assert.ok(els.st.textContent.includes('HTTP 409'));
  assert.ok(!els.st.textContent.includes(secret));

  // 2. Network error preserves input and shows localized error without echoing secret
  els.st.textContent = '';
  nextFetch = async () => { throw new Error('network down'); };
  await ctx.sendText(false);
  assert.strictEqual(els.t_in.value, secret);
  assert.strictEqual(els.st.textContent, 'Kunne ikke sende tekst');
  assert.ok(!els.st.textContent.includes(secret));

  // 3. HTTP 200 clears input
  nextFetch = async () => ({ ok: true, status: 200 });
  await ctx.sendText(true);
  assert.strictEqual(els.t_in.value, '');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        res = subprocess.run([node, "-e", driver, script_src], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)

    def test_api_type_403_409_400_200_and_no_log_leak(self):
        ctrl = FakeController()
        log_buf = io.StringIO()
        handler = logging.StreamHandler(log_buf)
        logger = logging.getLogger("ytm_sync")
        old_handlers = list(logger.handlers)
        logger.handlers[:] = [handler]

        with tempfile.TemporaryDirectory() as tmp:
            server = ThreadingServer(("127.0.0.1", 0), make_handler(ctrl, static_dir=tmp))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)

                # 403 outside ingress
                with mock.patch("panel.ALLOWED_CLIENT_IPS", ("172.30.32.2",)):
                    conn.request(
                        "POST",
                        "/api/type",
                        body=json.dumps({"text": "OutsideSecret", "enter": True}),
                        headers={"Content-Type": "application/json"},
                    )
                    r = conn.getresponse()
                    r.read()
                    self.assertEqual(r.status, 403)
                self.assertEqual(ctrl.browser.typed, [])

                # 409 when VNC sign-in is not active
                ctrl.browser._active = False
                conn.request(
                    "POST",
                    "/api/type",
                    body=json.dumps({"text": "InactiveSecret", "enter": False}),
                    headers={"Content-Type": "application/json"},
                )
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 409)
                self.assertEqual(ctrl.browser.typed, [])

                # 400 on invalid / empty text while active
                ctrl.browser._active = True
                for bad_body in (
                    json.dumps({"text": ""}),
                    json.dumps({}),
                    json.dumps({"text": 123}),
                    json.dumps({"text": "ok", "enter": "nope"}),
                    "{not-json",
                ):
                    conn.request(
                        "POST",
                        "/api/type",
                        body=bad_body,
                        headers={"Content-Type": "application/json"},
                    )
                    r = conn.getresponse()
                    r.read()
                    self.assertEqual(r.status, 400)
                self.assertEqual(ctrl.browser.typed, [])

                # 200 when active with valid payload
                conn.request(
                    "POST",
                    "/api/type",
                    body=json.dumps({"text": "SuperSecretPass!", "enter": True}),
                    headers={"Content-Type": "application/json"},
                )
                r = conn.getresponse()
                resp = json.loads(r.read())
                self.assertEqual(r.status, 200)
                self.assertEqual(resp, {"ok": True})
                self.assertEqual(ctrl.browser.typed, [("SuperSecretPass!", True)])
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                logger.handlers[:] = old_handlers

        logged = log_buf.getvalue()
        for secret in ("OutsideSecret", "InactiveSecret", "SuperSecretPass!"):
            self.assertNotIn(secret, logged)

    def test_log_redaction_for_text_payloads(self):
        f = RedactFilter()
        cases = [
            ('{"text": "pa\\"ss123", "enter": true}', ('pa\\"ss123', "ss123")),
            ("{'text': 'my secret pass', 'enter': False}", ("my secret pass",)),
            ("POST /api/type text=raw_secret_value enter=True", ("raw_secret_value",)),
        ]
        for msg, forbidden in cases:
            rec = logging.LogRecord("ytm_sync", logging.INFO, "", 0, msg, (), None)
            self.assertTrue(f.filter(rec))
            for secret in forbidden:
                self.assertNotIn(secret, rec.msg)


if __name__ == "__main__":
    unittest.main()
