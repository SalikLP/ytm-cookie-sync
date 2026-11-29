"""Music Assistant WebSocket JSON-RPC adapter for multi-account ytmusic providers."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from wsclient import WSClient, WSClosed


class MAError(Exception):
    """Raised when Music Assistant communication or authentication fails."""


def normalize_token(token: str) -> str:
    """Strip an optional leading 'Bearer ' prefix (case-insensitive) from ma_token."""
    return re.sub(r"(?i)^bearer\s+", "", (token or "").strip())


def _normalize_error(val: object) -> str | None:
    if val is None:
        return None
    if isinstance(val, dict):
        msg = val.get("message") or val.get("error") or val.get("details")
        if msg is not None:
            s = str(msg).strip()
            return s or None
        return json.dumps(val, ensure_ascii=False) if val else None
    s = str(val).strip()
    return s or None


@dataclass
class MAAccount:
    """Normalized state of one YouTube Music provider instance in Music Assistant."""

    instance_id: str
    name: str
    enabled: bool
    loaded: bool
    available: bool
    status: str
    last_error: str | None
    username: str = ""

    @property
    def healthy(self) -> bool:
        return bool(self.enabled and self.loaded and self.available and not self.last_error)


class MusicAssistantClient:
    """High-level wrapper over Music Assistant's WebSocket JSON-RPC API."""

    def __init__(self, url: str, token: str, poll_interval: float = 5.0) -> None:
        u = urllib.parse.urlparse(url or "http://d5369777-music-assistant:8095")
        self.scheme = u.scheme or "http"
        self.host = u.hostname or "d5369777-music-assistant"
        self.port = u.port or 8095
        self.token = normalize_token(token)
        self.poll_interval = poll_interval
        self._username_cache: dict[str, str] = {}

    def call(self, commands: list[tuple[str, dict]], timeout: float = 180) -> list:
        """Run commands sequentially within one authenticated WebSocket session."""
        if not self.token:
            raise MAError("No Music Assistant token configured (option ma_token)")
        try:
            ws = WSClient(self.host, self.port, "/ws", timeout=timeout)
        except OSError as err:
            raise MAError(f"Music Assistant unreachable ({self.host}:{self.port}): {err}") from err
        try:
            ws.recv_json()  # server info frame
            results = []
            for idx, (cmd, args) in enumerate([("auth", {"token": self.token})] + commands, 1):
                ws.send_json({"message_id": str(idx), "command": cmd, "args": args})
                while True:
                    msg = ws.recv_json()
                    if msg.get("message_id") != str(idx) or msg.get("partial"):
                        continue
                    if "error_code" in msg:
                        if idx == 1:
                            raise MAError(f"Music Assistant rejected the token: {msg.get('details')}")
                        raise MAError(f"{cmd}: {msg.get('details')} (code {msg.get('error_code')})")
                    if idx > 1:
                        results.append(msg.get("result"))
                    break
            return results
        except (WSClosed, OSError, ValueError) as err:
            raise MAError(f"Connection to Music Assistant lost: {err}") from err
        finally:
            ws.close()

    def reachable(self) -> bool:
        """Check whether Music Assistant's HTTP /info endpoint responds with 200."""
        try:
            with urllib.request.urlopen(f"{self.scheme}://{self.host}:{self.port}/info", timeout=5) as resp:
                return resp.status == 200
        except (urllib.error.URLError, OSError):
            return False

    @staticmethod
    def _form_values(step: dict) -> dict:
        vals: dict = {}
        for entry in step.get("config_entries") or step.get("entries") or []:
            if entry.get("type") in ("secure_string", "label", "divider", "alert"):
                continue
            val = entry.get("value")
            if val is None:
                val = entry.get("default_value")
            if val is not None and "key" in entry:
                vals[entry["key"]] = val
        return vals

    @staticmethod
    def _extract_username_from_conf(conf: dict) -> str:
        values = conf.get("values")
        if isinstance(values, dict) and values.get("username"):
            return str(values["username"]).strip()
        if conf.get("username"):
            return str(conf["username"]).strip()
        for entry in conf.get("config_entries") or conf.get("entries") or []:
            if entry.get("key") == "username" and entry.get("type") not in (
                "secure_string", "label", "divider", "alert"
            ):
                val = entry.get("value")
                if val is None:
                    val = entry.get("default_value")
                if val:
                    return str(val).strip()
        return ""

    def _fetch_username_via_reconfigure(self, instance_id: str) -> str:
        """Inspect non-secret username from reconfigure form, then immediately abort."""
        if instance_id in self._username_cache:
            return self._username_cache[instance_id]
        username = ""
        try:
            (step,) = self.call([("config/providers/reconfigure", {"instance_id": instance_id})])
            if isinstance(step, dict):
                if step.get("type") == "form":
                    username = str(self._form_values(step).get("username") or "").strip()
                if step.get("flow_id"):
                    self._abort(step)
        except MAError:
            return ""
        self._username_cache[instance_id] = username
        return username

    def list_ytmusic_accounts(self) -> list[MAAccount]:
        """Discover all configured YouTube Music provider instances in Music Assistant."""
        configs, loaded = self.call([("config/providers", {"provider_domain": "ytmusic"}), ("providers", {})])
        configs = configs or []
        loaded_by_id = {p.get("instance_id"): p for p in (loaded or []) if p.get("instance_id")}
        accounts: list[MAAccount] = []
        for conf in configs:
            inst = str(conf.get("instance_id") or "")
            if not inst:
                continue
            loaded_inst = loaded_by_id.get(inst)
            enabled = bool(conf.get("enabled", True))
            is_loaded = loaded_inst is not None
            available = bool(loaded_inst and loaded_inst.get("available", True))
            last_error = _normalize_error(conf.get("last_error"))
            name = str(conf.get("name") or (loaded_inst.get("name") if loaded_inst else "") or inst)
            status = str(
                conf.get("status")
                or ("disabled" if not enabled else ("loaded" if (is_loaded and available and not last_error) else "error"))
            )
            username = self._extract_username_from_conf(conf)
            if username:
                self._username_cache[inst] = username
            elif enabled:
                username = self._fetch_username_via_reconfigure(inst)
            accounts.append(
                MAAccount(
                    instance_id=inst,
                    name=name,
                    enabled=enabled,
                    loaded=is_loaded,
                    available=available,
                    status=status,
                    last_error=last_error,
                    username=username,
                )
            )
        return accounts

    def push_cookie(self, instance_id: str | None, cookie: str, username: str = "") -> tuple[bool, str]:
        """Send cookies through MA's official provider reconfigure/setup flow."""
        if instance_id:
            (step,) = self.call([("config/providers/reconfigure", {"instance_id": instance_id})])
        else:
            (step,) = self.call([("config/providers/setup", {"provider_domain": "ytmusic"})])
        if step.get("type") != "form":
            self._abort(step)
            return False, f"Unexpected flow step {step.get('type')}: {step.get('reason') or step.get('errors')}"
        values = self._form_values(step)
        values["cookie"] = cookie
        if username:
            values["username"] = username
        if not values.get("username"):
            self._abort(step)
            return False, "No YouTube username found in provider configuration"
        if instance_id:
            self._username_cache[instance_id] = str(values["username"]).strip()
        (res,) = self.call([("config/flows/submit", {"flow_id": step["flow_id"], "values": values})], timeout=300)
        deadline = time.time() + 240
        while res.get("type") == "progress" and time.time() < deadline:
            time.sleep(self.poll_interval)
            (res,) = self.call([("config/flows/get", {"flow_id": step["flow_id"]})])
        rtype = res.get("type")
        if rtype == "finish":
            return True, "Music Assistant accepted the cookies (premium check passed)"
        if rtype == "form":
            self._abort(res)
            return False, f"Music Assistant rejected the cookies: {res.get('errors')}"
        self._abort(res)
        return False, f"Flow ended with {rtype}: {res.get('reason') or res.get('errors')}"

    def _abort(self, step: dict) -> None:
        flow_id = step.get("flow_id") if isinstance(step, dict) else None
        if not flow_id:
            return
        try:
            self.call([("config/flows/abort", {"flow_id": flow_id})])
        except MAError:
            pass
