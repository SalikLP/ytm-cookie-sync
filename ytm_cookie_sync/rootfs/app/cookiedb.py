"""Read cookies directly from Chromium's SQLite cookie database (--password-store=basic).

No browser launch, no remote debugging, no page request. Values are decrypted in
memory only and never logged.
Format (Chromium/Linux): 'v10'/'v11' prefix, AES-128-CBC, IV = 16 spaces, key =
PBKDF2-HMAC-SHA1("peanuts", "saltysalt", 1 iteration, 16 bytes). From DB version 24
onward, plaintext is prefixed with the 32-byte SHA-256 digest of the host_key.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import tempfile
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_KEY = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, 16)
_IV = b" " * 16
# Chromium stores timestamps in microseconds since 1601-01-01.
_EPOCH_DELTA = 11644473600
NEEDED_COOKIES = ("__Secure-3PAPISID", "SAPISID", "LOGIN_INFO")


class CookieDBError(Exception):
    """Raised when the Chromium cookie database is missing or unreadable."""


def _decrypt(blob: bytes, host: str, strip_hash: bool) -> str:
    if not blob:
        return ""
    if blob[:3] not in (b"v10", b"v11"):
        raise CookieDBError("Unknown cookie encryption format")
    dec = Cipher(algorithms.AES(_KEY), modes.CBC(_IV)).decryptor()
    data = dec.update(blob[3:]) + dec.finalize()
    pad = data[-1]
    if not 1 <= pad <= 16:
        raise CookieDBError("Cookie decryption failed (unexpected padding)")
    data = data[:-pad]
    if strip_hash:
        if data[:32] != hashlib.sha256(host.encode()).digest():
            raise CookieDBError("Host checksum mismatch")
        data = data[32:]
    return data.decode("utf-8")


def find_db(profile_dir: str) -> str:
    """Locate the Chromium Cookies SQLite file inside a profile directory."""
    for rel in (("Default", "Network", "Cookies"), ("Default", "Cookies")):
        path = os.path.join(profile_dir, *rel)
        if os.path.exists(path):
            return path
    raise CookieDBError("Cookie database not found")


def profile_exists(profile_dir: str) -> bool:
    """Return True if a Chromium cookie database exists in profile_dir."""
    try:
        find_db(profile_dir)
        return True
    except CookieDBError:
        return False


def db_mtime(profile_dir: str) -> float | None:
    """Return the modification timestamp of the profile's cookie database, or None."""
    try:
        return os.stat(find_db(profile_dir)).st_mtime
    except (CookieDBError, OSError):
        return None


def read_cookies(profile_dir: str, hosts: tuple[str, ...]) -> list[dict]:
    """Return non-expired cookies matching the given host_key values."""
    src = find_db(profile_dir)
    with tempfile.TemporaryDirectory() as tmp:
        # Copy-on-read (including journal/WAL sidecars) so a running browser is untouched.
        dst = os.path.join(tmp, "c.db")
        for suffix in ("", "-journal", "-wal", "-shm"):
            if os.path.exists(src + suffix):
                shutil.copy2(src + suffix, dst + suffix)
        con = sqlite3.connect(dst)
        try:
            meta = dict(con.execute("select key, value from meta").fetchall())
            strip_hash = int(meta.get("version", 0)) >= 24
            cols = {r[1] for r in con.execute("pragma table_info(cookies)")}
            partition = "top_frame_site_key" if "top_frame_site_key" in cols else "''"
            q = (
                f"select host_key, name, encrypted_value, value, path, expires_utc, has_expires, {partition} "
                f"from cookies where host_key in ({','.join('?' * len(hosts))})"
            )
            rows = con.execute(q, hosts).fetchall()
        finally:
            con.close()
    now_us = (time.time() + _EPOCH_DELTA) * 1_000_000
    out = []
    for host, name, enc, plain, path, expires, has_exp, part in rows:
        if has_exp and expires and expires < now_us:
            continue
        value = plain if plain else _decrypt(enc, host, strip_hash)
        out.append({"host": host, "name": name, "value": value, "path": path, "partitioned": bool(part)})
    return out


def cookie_header(cookies: list[dict]) -> str:
    """Build the Cookie header browser sends to music.youtube.com (excluding partitioned)."""
    seen: dict[str, str] = {}
    # More specific hosts last so they win on duplicate cookie names.
    for c in sorted(cookies, key=lambda c: len(c["host"])):
        if c.get("partitioned") or c.get("path", "/") not in ("/", ""):
            continue
        seen[c["name"]] = c["value"]
    return "; ".join(f"{k}={v}" for k, v in seen.items())


def has_signin_cookies(cookies: list[dict]) -> bool:
    """Return True if all required YouTube Music sign-in cookies are present."""
    names = {
        c["name"]
        for c in cookies
        if not c.get("partitioned") and c.get("path", "/") in ("/", "") and c.get("value")
    }
    return all(n in names for n in NEEDED_COOKIES)


def fingerprint(header: str) -> str:
    """Return a short non-reversible SHA-256 prefix of a Cookie header."""
    return hashlib.sha256(header.encode()).hexdigest()[:10] if header else "-"
