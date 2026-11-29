import os
import sys

APP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "ytm_cookie_sync", "rootfs", "app")
)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
