import base64
import hashlib
import http.server
import json
import os
import socket
import sys
import threading
import unittest

APP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "ytm_cookie_sync", "rootfs", "app")
)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from ma_client import MAError, MusicAssistantClient, normalize_token  # noqa: E402
from wsclient import WSClosed, recv_frame, send_frame  # noqa: E402


class FakeMAServer:
    """Minimal local WebSocket JSON-RPC + HTTP /info server mimicking Music Assistant."""

    def __init__(self, expected_token: str = "secret-ma-token"):
        self.expected_token = expected_token
        self.received_auth_tokens: list[str] = []
        self.commands_seen: list[tuple[str, dict]] = []
        self.aborted_flows: list[str] = []
        self.pushed_payloads: list[dict] = []
        self.reconfigure_polls = 0
        self.reject_push = False
        self.info_status = 200

        self._ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._ws_sock.bind(("127.0.0.1", 0))
        self._ws_sock.listen(5)
        self.port = self._ws_sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop = True
        try:
            self._ws_sock.close()
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._ws_sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req += chunk
            first_line = req.split(b"\r\n", 1)[0].decode()
            if first_line.startswith("GET /info "):
                body = b'{"server_version":"2.10.14"}'
                conn.sendall(
                    f"HTTP/1.1 {self.info_status} OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                )
                return
            key = ""
            for line in req.split(b"\r\n")[1:]:
                if line.lower().startswith(b"sec-websocket-key:"):
                    key = line.split(b":", 1)[1].strip().decode()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            ).decode()
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode()
            )
            send_frame(conn, json.dumps({"server_version": "2.10.14"}).encode(), mask=False)
            while True:
                _op, raw = recv_frame(conn)
                msg = json.loads(raw)
                mid = msg["message_id"]
                cmd = msg["command"]
                args = msg.get("args") or {}
                self.commands_seen.append((cmd, args))
                resp = self._dispatch(cmd, args)
                resp["message_id"] = mid
                send_frame(conn, json.dumps(resp).encode(), mask=False)
        except (WSClosed, OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch(self, cmd: str, args: dict) -> dict:
        if cmd == "auth":
            tok = args.get("token", "")
            self.received_auth_tokens.append(tok)
            if tok != self.expected_token:
                return {"error_code": 401, "details": "Invalid token"}
            return {"result": {"authenticated": True}}
        if cmd == "config/providers":
            return {
                "result": [
                    {
                        "instance_id": "ytmusic--KHyR24ng",
                        "name": "Salik YT Music",
                        "enabled": True,
                        "status": "loaded",
                        "last_error": None,
                        "values": {"username": "salik@example.com"},
                    },
                    {
                        "instance_id": "ytmusic--iiwuaW3H",
                        "name": "Minik YT Music",
                        "enabled": True,
                        "status": "loaded",
                        "last_error": None,
                        "config_entries": [{"key": "username", "type": "string", "value": "minik@example.com"}],
                    },
                    {
                        "instance_id": "ytmusic--nqh6Evkn",
                        "name": "Pipaluk YT Music",
                        "enabled": True,
                        "status": "auth_required",
                        "last_error": {"message": "Your YouTube Music cookies have expired."},
                    },
                ]
            }
        if cmd == "providers":
            return {
                "result": [
                    {"instance_id": "ytmusic--KHyR24ng", "name": "Salik YT Music", "available": True},
                    {"instance_id": "ytmusic--iiwuaW3H", "name": "Minik YT Music", "available": True},
                ]
            }
        if cmd == "config/providers/reconfigure":
            inst = args.get("instance_id")
            uname = "pipaluk@example.com" if inst == "ytmusic--nqh6Evkn" else "salik@example.com"
            return {
                "result": {
                    "type": "form",
                    "flow_id": f"flow-{inst}",
                    "config_entries": [
                        {"key": "username", "type": "string", "value": uname},
                        {"key": "cookie", "type": "secure_string", "value": None},
                        {"key": "po_token", "type": "string", "default_value": "po123"},
                    ],
                }
            }
        if cmd == "config/flows/abort":
            self.aborted_flows.append(args.get("flow_id", ""))
            return {"result": {}}
        if cmd == "config/flows/submit":
            self.pushed_payloads.append(args.get("values") or {})
            if self.reject_push:
                return {
                    "result": {
                        "type": "form",
                        "flow_id": args["flow_id"],
                        "errors": {"cookie": "Invalid YouTube Music cookies"},
                    }
                }
            self.reconfigure_polls = 0
            return {"result": {"type": "progress", "flow_id": args["flow_id"]}}
        if cmd == "config/flows/get":
            self.reconfigure_polls += 1
            if self.reconfigure_polls < 2:
                return {"result": {"type": "progress", "flow_id": args["flow_id"]}}
            return {"result": {"type": "finish", "flow_id": args["flow_id"]}}
        return {"error_code": 404, "details": f"Unknown command {cmd}"}


class MAClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeMAServer("secret-ma-token")

    def tearDown(self) -> None:
        self.server.close()

    def test_normalize_token(self):
        self.assertEqual(normalize_token("Bearer abc.123"), "abc.123")
        self.assertEqual(normalize_token("bearer   abc.123 "), "abc.123")
        self.assertEqual(normalize_token("abc.123"), "abc.123")

    def test_discovery_username_extraction_and_bearer_strip(self):
        client = MusicAssistantClient(
            f"http://127.0.0.1:{self.server.port}",
            "Bearer secret-ma-token",
            poll_interval=0.01,
        )
        self.assertTrue(client.reachable())
        accts = client.list_ytmusic_accounts()
        self.assertEqual(len(accts), 3)
        self.assertTrue(all(t == "secret-ma-token" for t in self.server.received_auth_tokens))

        by_id = {a.instance_id: a for a in accts}
        self.assertTrue(by_id["ytmusic--KHyR24ng"].healthy)
        self.assertEqual(by_id["ytmusic--KHyR24ng"].username, "salik@example.com")

        self.assertTrue(by_id["ytmusic--iiwuaW3H"].healthy)
        self.assertEqual(by_id["ytmusic--iiwuaW3H"].username, "minik@example.com")

        self.assertFalse(by_id["ytmusic--nqh6Evkn"].healthy)
        self.assertEqual(by_id["ytmusic--nqh6Evkn"].last_error, "Your YouTube Music cookies have expired.")
        self.assertEqual(by_id["ytmusic--nqh6Evkn"].username, "pipaluk@example.com")
        self.assertIn("flow-ytmusic--nqh6Evkn", self.server.aborted_flows)

        # Second call uses cached username without another reconfigure+abort
        aborts_before = len(self.server.aborted_flows)
        client.list_ytmusic_accounts()
        self.assertEqual(len(self.server.aborted_flows), aborts_before)

    def test_push_cookie_progress_finish_and_rejection_abort(self):
        client = MusicAssistantClient(
            f"http://127.0.0.1:{self.server.port}",
            "secret-ma-token",
            poll_interval=0.01,
        )
        ok, msg = client.push_cookie("ytmusic--nqh6Evkn", "SAPISID=abc; LOGIN_INFO=def", "pipaluk@example.com")
        self.assertTrue(ok)
        self.assertIn("accepted", msg.lower())
        self.assertEqual(self.server.pushed_payloads[-1]["po_token"], "po123")
        self.assertEqual(self.server.pushed_payloads[-1]["username"], "pipaluk@example.com")

        self.server.reject_push = True
        ok2, msg2 = client.push_cookie("ytmusic--nqh6Evkn", "SAPISID=bad")
        self.assertFalse(ok2)
        self.assertIn("rejected", msg2.lower())
        self.assertIn("flow-ytmusic--nqh6Evkn", self.server.aborted_flows)

    def test_bad_token_raises_ma_error(self):
        client = MusicAssistantClient(f"http://127.0.0.1:{self.server.port}", "wrong-token")
        with self.assertRaises(MAError):
            client.list_ytmusic_accounts()


if __name__ == "__main__":
    unittest.main()
