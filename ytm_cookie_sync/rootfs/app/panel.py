"""Home Assistant ingress HTTP/WebSocket server and stdin command parser."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import socket
import socketserver
import threading
import urllib.parse
from typing import Any

from browser import BrowserError, VNC_PORT
from wsclient import WSClosed, recv_frame, send_frame

HTTP_PORT = 8099
INGRESS_PROXY_IP = "172.30.32.2"
ALLOWED_CLIENT_IPS = (INGRESS_PROXY_IP, "127.0.0.1")
NOVNC_DIR = "/usr/share/novnc"
VALID_ACTIONS = ("login", "login_done", "login_cancel", "refresh", "check")


def parse_stdin_command(line: str) -> tuple[str, str | None] | None:
    """Parse a command line from hassio.addon_stdin / app_stdin into (action, instance_id)."""
    raw = (line or "").strip()
    if not raw:
        return None
    if raw.startswith("{") and raw.endswith("}"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                cmd = str(obj.get("command") or obj.get("action") or obj.get("input") or "").strip()
                inst = obj.get("instance_id")
                if cmd:
                    parts = cmd.split(None, 1)
                    action = parts[0].lower()
                    if inst is None and len(parts) > 1:
                        inst = parts[1].strip()
                    return (action, str(inst).strip() if inst else None)
        except ValueError:
            pass
    cleaned = raw.strip('"').strip("'").strip()
    if not cleaned:
        return None
    parts = cleaned.split(None, 1)
    action = parts[0].lower()
    instance_id = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    return (action, instance_id)


class Handler(http.server.SimpleHTTPRequestHandler):
    """Ingress-only HTTP handler serving noVNC assets, status JSON, and control actions."""

    controller: Any = None
    static_dir: str = NOVNC_DIR

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=self.static_dir, **kwargs)

    def log_message(self, fmt, *args):  # suppress access logs
        return

    def _allowed(self) -> bool:
        if self.client_address[0] in ALLOWED_CLIENT_IPS:
            return True
        self.send_error(403, "Only reachable through Home Assistant ingress")
        return False

    def _read_json_body(self) -> dict[str, Any]:
        length_hdr = self.headers.get("Content-Length")
        if not length_hdr:
            return {}
        try:
            length = int(length_hdr)
        except ValueError:
            return {}
        if length <= 0 or length > 65536:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def do_GET(self):
        if not self._allowed():
            return
        p = urllib.parse.urlparse(self.path).path
        if p.endswith("/websockify"):
            return self._ws_bridge()
        if p.endswith("/api/status"):
            return self._json(self.controller.status_payload())
        return super().do_GET()

    def do_POST(self):
        if not self._allowed():
            return
        path = urllib.parse.urlparse(self.path).path
        if path.endswith("/api/type"):
            return self._handle_type()
        action = path.rsplit("/", 1)[-1]
        if action in VALID_ACTIONS:
            body = self._read_json_body()
            raw_id = body.get("instance_id")
            instance_id = str(raw_id).strip() if isinstance(raw_id, str) and raw_id.strip() else None
            self.controller.commands.put((action, instance_id))
            return self._json({"ok": True, "queued": action, "instance_id": instance_id})
        self.send_error(404)

    def _handle_type(self) -> None:
        """Type masked text into the active VNC browser without logging the payload."""
        if not self.controller.browser.login_active():
            self.send_error(409, "Sign-in mode not active")
            return
        body = self._read_json_body()
        text = body.get("text")
        enter = body.get("enter", False)
        if not isinstance(text, str) or not text or not isinstance(enter, bool):
            self.send_error(400, "Invalid or empty text")
            return
        try:
            self.controller.browser.type_text(text, enter=enter)
        except BrowserError as err:
            status = 409 if not self.controller.browser.login_active() else 500
            self.send_error(status, str(err))
            return
        self._json({"ok": True})

    def _json(self, obj: dict[str, Any]):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ws_bridge(self):
        """Bridge WebSocket (noVNC) <-> TCP (x11vnc) while sign-in mode is active."""
        if not self.controller.browser.login_active():
            self.send_error(409, "Sign-in mode not active")
            return
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        )
        proto = (self.headers.get("Sec-WebSocket-Protocol") or "").split(",")[0].strip()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept.decode())
        if proto:
            self.send_header("Sec-WebSocket-Protocol", proto)
        self.end_headers()
        client = self.connection
        try:
            vnc = socket.create_connection(("127.0.0.1", VNC_PORT), timeout=10)
        except OSError:
            return
        vnc.settimeout(None)
        client.settimeout(None)
        stop = threading.Event()

        def vnc_to_ws():
            try:
                while not stop.is_set():
                    data = vnc.recv(65536)
                    if not data:
                        break
                    send_frame(client, data, opcode=0x2, mask=False)
            except OSError:
                pass
            stop.set()

        threading.Thread(target=vnc_to_ws, daemon=True).start()
        try:
            while not stop.is_set():
                _op, data = recv_frame(client)
                vnc.sendall(data)
        except (WSClosed, OSError):
            pass
        stop.set()
        try:
            vnc.close()
        except OSError:
            pass
        self.close_connection = True


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(controller: Any, static_dir: str = NOVNC_DIR) -> type[Handler]:
    """Bind a Handler subclass to a specific controller and static directory."""

    class BoundHandler(Handler):
        pass

    BoundHandler.controller = controller
    BoundHandler.static_dir = static_dir
    return BoundHandler
