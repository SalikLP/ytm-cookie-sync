import http.client
import json
import logging
import os
import queue
import sys
import tempfile
import threading
import unittest
from unittest import mock

APP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "ytm_cookie_sync", "rootfs", "app")
)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import coordinator as coordinator_mod  # noqa: E402
from coordinator import HomeAssistant  # noqa: E402
from panel import ThreadingServer, make_handler, parse_stdin_command  # noqa: E402
from texts import Translator  # noqa: E402
from ytm_sync import RedactFilter  # noqa: E402


class FakeController:
    def __init__(self):
        self.commands: queue.Queue = queue.Queue()
        self.browser = type("B", (), {"login_active": staticmethod(lambda: False)})()

    def status_payload(self):
        return {
            "status": "login_required",
            "message": "Sign-in required",
            "accounts": [{"instance_id": "ytmusic--nqh6Evkn", "name": "Pipaluk YT Music"}],
        }


class PanelAndRedactTests(unittest.TestCase):
    def test_redact_filter_strips_secrets_and_keeps_prose(self):
        f = RedactFilter()
        cases = [
            ("Cookie __Secure-3PAPISID=abc123; SAPISID=xyz987; LOGIN_INFO=lmn", ("abc123", "xyz987", "lmn")),
            ("Authorization: Bearer super_secret.token-123", ("super_secret.token-123",)),
            ("JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.sig123", ("eyJhbGciOiJIUzI1NiJ9", "sig123")),
            ('{"token": "my-ma-token", "text": "my pass with spaces", "cookie": "a=b"}', ("my-ma-token", "my pass with spaces")),
        ]
        for msg, forbidden in cases:
            rec = logging.LogRecord("ytm_sync", logging.INFO, "", 0, msg, (), None)
            self.assertTrue(f.filter(rec))
            for secret in forbidden:
                self.assertNotIn(secret, rec.msg)

        prose = "No Music Assistant token configured; check completed"
        rec = logging.LogRecord("ytm_sync", logging.INFO, "", 0, prose, (), None)
        f.filter(rec)
        self.assertEqual(rec.msg, prose)

    def test_parse_stdin_command_preserves_instance_id_case(self):
        self.assertEqual(parse_stdin_command("check"), ("check", None))
        self.assertEqual(parse_stdin_command('"login_done"'), ("login_done", None))
        self.assertEqual(parse_stdin_command("LOGIN ytmusic--nqh6Evkn"), ("login", "ytmusic--nqh6Evkn"))
        self.assertEqual(parse_stdin_command("refresh ytmusic--KHyR24ng"), ("refresh", "ytmusic--KHyR24ng"))
        self.assertEqual(parse_stdin_command('{"command": "login", "instance_id": "ytmusic--nqh6Evkn"}'), ("login", "ytmusic--nqh6Evkn"))
        self.assertIsNone(parse_stdin_command("   "))

    def test_panel_http_endpoints(self):
        ctrl = FakeController()
        with tempfile.TemporaryDirectory() as tmp:
            server = ThreadingServer(("127.0.0.1", 0), make_handler(ctrl, static_dir=tmp))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/status")
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                data = json.loads(r.read())
                self.assertEqual(data["status"], "login_required")

                conn.request("POST", "/api/login", body=json.dumps({"instance_id": "ytmusic--nqh6Evkn"}), headers={"Content-Type": "application/json"})
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                r.read()
                self.assertEqual(ctrl.commands.get(timeout=1), ("login", "ytmusic--nqh6Evkn"))

                conn.request("POST", "/api/refresh", body=json.dumps({"instance_id": "ytmusic--KHyR24ng"}), headers={"Content-Type": "application/json"})
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                r.read()
                self.assertEqual(ctrl.commands.get(timeout=1), ("refresh", "ytmusic--KHyR24ng"))

                conn.request("POST", "/api/check")
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                r.read()
                self.assertEqual(ctrl.commands.get(timeout=1), ("check", None))

                conn.request("POST", "/api/login_done")
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                r.read()
                self.assertEqual(ctrl.commands.get(timeout=1), ("login_done", None))

                conn.request("POST", "/api/login_cancel")
                r = conn.getresponse()
                self.assertEqual(r.status, 200)
                r.read()
                self.assertEqual(ctrl.commands.get(timeout=1), ("login_cancel", None))

                conn.request("POST", "/api/nonexistent")
                r = conn.getresponse()
                self.assertEqual(r.status, 404)
                r.read()
                conn.close()
            finally:
                server.shutdown()
                server.server_close()

    def test_empty_notify_service_suppresses_persistent_notification(self):
        requests_made: list[tuple[str, str, str, dict]] = []

        class _FakeResp:
            def read(self) -> bytes:
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=15):
            body = json.loads(req.data.decode("utf-8")) if req.data else {}
            requests_made.append((req.get_method(), req.full_url, req.headers.get("Authorization", ""), body))
            return _FakeResp()

        with (
            mock.patch.dict(os.environ, {"SUPERVISOR_TOKEN": "fake-token"}),
            mock.patch.object(coordinator_mod.urllib.request, "urlopen", side_effect=fake_urlopen),
        ):
            ha = HomeAssistant("", Translator("en"))
            ha.notify("Title", "Message")
            ha.dismiss()
            self.assertEqual(requests_made, [])

            ha.fire_status_refresh({"status": "ok"})
            ha.set_sensor({"status": "ok", "message": "Working", "accounts": []})

        self.assertEqual(
            requests_made,
            [
                (
                    "POST",
                    "http://supervisor/core/api/events/ytmusic_status_refresh",
                    "Bearer fake-token",
                    {"status": "ok"},
                ),
                (
                    "POST",
                    "http://supervisor/core/api/states/sensor.ytm_cookie_sync",
                    "Bearer fake-token",
                    {
                        "state": "ok",
                        "attributes": {
                            "friendly_name": "YTM Cookie Sync",
                            "icon": "mdi:check-circle",
                            "message": "Working",
                            "last_check": None,
                            "last_ok": None,
                            "active_login_instance": None,
                            "accounts": [],
                        },
                    },
                ),
            ],
        )


if __name__ == "__main__":
    unittest.main()
