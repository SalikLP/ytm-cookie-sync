# Changelog

## 0.4.2
- Switch the masked password/text paste helper from keystroke-by-keystroke `xdotool type` to atomic UTF-8 X11 clipboard paste (`xclip` + `Ctrl+V`), clearing the clipboard immediately afterward.
- Enable `-xkb` on `x11vnc` and set `LANG=C.UTF-8` / `LC_ALL=C.UTF-8` so special symbols and international characters are preserved accurately.

## 0.4.1
- Fix VNC sign-in lock deadlock (`Browser busy`) when Chromium inside the VNC window is closed directly: clean up orphaned `Xvfb`/`x11vnc` processes, release the display lock, and allow `Start sign-in` to re-open immediately.
- Add `login_cancel` action (`POST /api/login_cancel`) and prevent premature `login_done` from marking healthy `unmanaged_ok` accounts as `login_required`.
- Redesign the `YTM Login` panel into a clean two-mode UI: contextual per-account cards when idle, and a focused sign-in toolbar (`Save & finish`, `Reload view`, `Cancel`, and the masked paste bar) with full-height noVNC and fast startup feedback when active.

## 0.4.0
- Multi-account auto-discovery: automatically discovers all `ytmusic` providers and stored usernames from Music Assistant (removed `yt_username`, `auto_create_provider`, and `ma_instance_id` options).
- Isolated per-account Chromium profiles at `/data/profiles/<instance_id>` (cache directories excluded from HA backups) with Device Bound Session Credentials (DBSC) disabled (`EnableBoundSessionCredentials`, `DeviceBoundSessions`).
- `unmanaged_ok` state: already-healthy Music Assistant accounts without a local browser profile are left untouched.
- Silent Xvfb self-heal: automatically refreshes rotated cookies via headless non-CDP Chromium (`headless_settle_seconds: 20`), with local polling every `check_interval_minutes: 20` and `deep_check_hours: 0` (disabled) and `dry_run: false` by default.
- Danish (`da`) default localization alongside `en` and `de`, plus mobile-friendly masked `xdotool` paste bar ("Send" / "Send + Enter") and automatic VNC startup for `login_required` accounts.
- `sensor.ytm_cookie_sync` now includes a per-account `accounts` attribute list; fires `ytmusic_status_refresh` in Home Assistant after checks, self-heals, and sign-in completion; accepts `ma_token` with or without `"Bearer "` prefix.

## 0.3.1
- Re-publish `sensor.ytm_cookie_sync` within a minute after a Home Assistant restart (previously it was missing until the next check).

## 0.3.0
- First public version.
- Cookies are read directly from the Chromium profile database (no remote-controlled browser).
- Hand-over to Music Assistant through the official setup-flow API (MA validates premium itself and rolls back on failure).
- Music Assistant restart detection, deep check, limited retries with back-off.
- Sign-in panel (noVNC through ingress) starts automatically when a new sign-in is required; sign-in is finished automatically once new cookies are detected.
- English and German texts; amd64 and aarch64.
