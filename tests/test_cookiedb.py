import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import unittest

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

APP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "ytm_cookie_sync", "rootfs", "app")
)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import cookiedb  # noqa: E402

_KEY = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, 16)
_IV = b" " * 16
_EPOCH_DELTA = 11644473600


def _encrypt_v10(host: str, plaintext: str, include_host_hash: bool = True, prefix: bytes = b"v10") -> bytes:
    raw = (hashlib.sha256(host.encode()).digest() if include_host_hash else b"") + plaintext.encode("utf-8")
    pad = 16 - (len(raw) % 16)
    padded = raw + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(_KEY), modes.CBC(_IV)).encryptor()
    return prefix + enc.update(padded) + enc.finalize()


def _create_cookie_db(
    profile_dir: str,
    rows: list[tuple],
    db_version: int = 24,
    wal_mode: bool = False,
) -> str:
    db_path = os.path.join(profile_dir, "Default", "Network", "Cookies")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        if wal_mode:
            con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO meta (key, value) VALUES ('version', ?)", (str(db_version),))
        con.execute(
            """
            CREATE TABLE cookies (
                host_key TEXT NOT NULL,
                name TEXT NOT NULL,
                value TEXT NOT NULL,
                encrypted_value BLOB NOT NULL,
                path TEXT NOT NULL,
                expires_utc INTEGER NOT NULL,
                has_expires INTEGER NOT NULL,
                top_frame_site_key TEXT NOT NULL
            )
            """
        )
        con.executemany(
            "INSERT INTO cookies (host_key, name, value, encrypted_value, path, expires_utc, has_expires, top_frame_site_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        if not wal_mode:
            con.close()
    if wal_mode:
        # Leave WAL open briefly or close after checkpoint? Even closed, let's verify copy-on-read.
        con.close()
    return db_path


class CookieDBTests(unittest.TestCase):
    def test_v24_decryption_expiry_partition_and_header(self):
        future_us = int((time.time() + 3600 + _EPOCH_DELTA) * 1_000_000)
        past_us = int((time.time() - 3600 + _EPOCH_DELTA) * 1_000_000)
        rows = [
            (".youtube.com", "__Secure-3PAPISID", "", _encrypt_v10(".youtube.com", "val_3pa"), "/", future_us, 1, ""),
            (".youtube.com", "SAPISID", "", _encrypt_v10(".youtube.com", "val_sapi_root", prefix=b"v11"), "/", future_us, 1, ""),
            ("music.youtube.com", "SAPISID", "", _encrypt_v10("music.youtube.com", "val_sapi_music"), "/", future_us, 1, ""),
            (".youtube.com", "LOGIN_INFO", "", _encrypt_v10(".youtube.com", "val_login"), "/", future_us, 1, ""),
            (".youtube.com", "EXPIRED", "", _encrypt_v10(".youtube.com", "old"), "/", past_us, 1, ""),
            (".youtube.com", "PARTITIONED", "", _encrypt_v10(".youtube.com", "part"), "/", future_us, 1, "https://example.com"),
            (".youtube.com", "SUBPATH", "", _encrypt_v10(".youtube.com", "sub"), "/watch", future_us, 1, ""),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(cookiedb.profile_exists(tmp))
            self.assertIsNone(cookiedb.db_mtime(tmp))
            _create_cookie_db(tmp, rows, db_version=24)
            self.assertTrue(cookiedb.profile_exists(tmp))
            self.assertIsNotNone(cookiedb.db_mtime(tmp))

            cookies = cookiedb.read_cookies(tmp, (".youtube.com", "music.youtube.com"))
            names = {c["name"] for c in cookies}
            self.assertNotIn("EXPIRED", names)
            self.assertIn("PARTITIONED", names)
            self.assertTrue(cookiedb.has_signin_cookies(cookies))

            header = cookiedb.cookie_header(cookies)
            self.assertIn("__Secure-3PAPISID=val_3pa", header)
            self.assertIn("SAPISID=val_sapi_music", header)  # more specific host wins
            self.assertIn("LOGIN_INFO=val_login", header)
            self.assertNotIn("PARTITIONED=", header)
            self.assertNotIn("SUBPATH=", header)

            fp = cookiedb.fingerprint(header)
            self.assertEqual(len(fp), 10)
            self.assertEqual(fp, cookiedb.fingerprint(header))
            self.assertEqual(cookiedb.fingerprint(""), "-")

    def test_v23_without_host_hash_and_missing_signin(self):
        future_us = int((time.time() + 3600 + _EPOCH_DELTA) * 1_000_000)
        rows = [
            (".youtube.com", "SAPISID", "", _encrypt_v10(".youtube.com", "only_sapi", include_host_hash=False), "/", future_us, 1, ""),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            _create_cookie_db(tmp, rows, db_version=23, wal_mode=True)
            cookies = cookiedb.read_cookies(tmp, (".youtube.com",))
            self.assertEqual(cookies[0]["value"], "only_sapi")
            self.assertFalse(cookiedb.has_signin_cookies(cookies))

    def test_missing_db_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(cookiedb.CookieDBError):
                cookiedb.find_db(tmp)


if __name__ == "__main__":
    unittest.main()
