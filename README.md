# YTM Cookie Sync

**Keep multiple YouTube Music providers in [Music Assistant](https://music-assistant.io) signed in – with isolated browser profiles, anti-DBSC settings, silent Xvfb self-heal, and a mobile-friendly Home Assistant panel.**

Forked at [`SalikLP/ytm-cookie-sync`](https://github.com/SalikLP/ytm-cookie-sync) (`0.4.0`) from `fastbag/ytm-cookie-sync`.

> ⚠️ **Unofficial project.** Not affiliated with Music Assistant, Nabu Casa, Google, or YouTube.

🇩🇪 [Deutsche Anleitung weiter unten](#deutsch)

---

## How it works

```
 Music Assistant (N ytmusic providers) ◄── auto-discovery (config/providers)
        │
        ├── healthy + no profile ──► unmanaged_ok (left untouched)
        │
        ├── broken + saved profile ─► silent Xvfb Chromium (20s, DBSC off, no CDP)
        │                               └─► SIGINT flush ─► reconfigure MA ─► ok
        │                               └─► signed out ──► login_required
        │
        └── broken + no profile ────► login_required ─► YTM Login panel (noVNC + xdotool)
                                                          └─► 45s auto-finish ─► ok
```

1. **Multi-account auto-discovery:** Automatically discovers all `ytmusic` provider instances and their stored usernames from Music Assistant—no `yt_username`, `ma_instance_id`, or `auto_create_provider` options needed.
2. **Isolated profiles & DBSC disabled:** Each `instance_id` uses `/data/profiles/<instance_id>` with `--disable-features=Translate,MediaRouter,EnableBoundSessionCredentials,DeviceBoundSessions`, zero CDP/remote debugging, and clean `SIGINT` shutdown so SQLite flushes cookies reliably.
3. **`unmanaged_ok` preservation:** Already-healthy providers in Music Assistant without a local browser profile remain `unmanaged_ok` and are never disrupted.
4. **Silent Xvfb self-heal:** Polls Music Assistant locally every `check_interval_minutes` (`20`) and ~60 s after an MA restart. When an account with a saved profile breaks (or when optional `deep_check_hours > 0` finds signed-out cookies), headless Chromium refreshes rotated `SIDTS` cookies on `Xvfb :99` for `headless_settle_seconds` (`20`) and reconfigures MA automatically.
5. **Transient backoff:** Transient check or MA errors retry per account at 5 min, 15 min, and 45 min (with `max_retries: 3`) before pausing 6 h, without blocking other accounts.
6. **Danish-default `YTM Login` panel & mobile paste bar:** Defaults to Danish (`da`, with `en` and `de` selectable), auto-selects and starts VNC for `login_required` accounts with Gmail pre-filled, includes a masked `xdotool` input bar (`Send` / `Send + Enter`) for mobile password managers, and auto-finishes 45 s after new cookies stabilize.
7. **Immediate HA sync:** Updates `sensor.ytm_cookie_sync` (with per-account `accounts` attributes) and fires `ytmusic_status_refresh` after `check` commands, self-heal attempts, and `login_done`.

## Requirements
- Home Assistant OS or Supervised (`amd64` or `aarch64`).
- **Music Assistant** app (2.10+) and **YT Music PO Token Generator**.
- Google account(s) with **YouTube Premium / YouTube Music Premium**.

## Installation
1. In Home Assistant: **Settings → Apps → App store → ⋮ → Repositories**, add:
   `https://github.com/SalikLP/ytm-cookie-sync`
2. Install **YTM Cookie Sync** and configure `ma_token` before starting.

## Setup
1. In Music Assistant (**Settings → Profile → Long-lived access tokens → Create** as an **admin** user), create a token. `ma_token` accepts the token with or without a `"Bearer "` prefix.
2. Configure **YTM Cookie Sync** (`ma_token`, `language`, optional `notify_service`).
3. Start the app and open **YTM Login** in the sidebar:
   - Healthy existing MA providers without a local profile show `unmanaged_ok`.
   - Any broken provider shows `login_required`, auto-starts VNC with its Gmail pre-filled, and pushes cookies to MA ~45 s after login completes.

## Options
| Option | Default | Meaning |
|---|---|---|
| `ma_url` | `http://d5369777-music-assistant:8095` | Internal Music Assistant address |
| `ma_token` | `""` | Long-lived MA **admin** token (with or without `"Bearer "`) |
| `language` | `da` | `da` / `en` / `de` for sensor messages and panel UI |
| `notify_service` | `""` | Optional HA notify service (empty by default when HA automations alert) |
| `check_interval_minutes` | `20` | Local MA provider health check interval |
| `deep_check_hours` | `0` | Optional YouTube HTML check interval (`0` = disabled) |
| `headless_settle_seconds` | `20` | Headless Chromium settle time on `Xvfb` (`10..60`) |
| `max_retries` | `3` | Retry count (5/15/45 min) before 6 h pause per account |
| `dry_run` | `false` | Validate cookies without pushing to Music Assistant |
| `log_level` | `info` | `debug` / `info` / `warning` / `error` |

## Sensor, events & commands
- **`sensor.ytm_cookie_sync` states:** `ok`, `refreshing`, `login_required`, `login_mode`, `error`, `ma_error`, `no_provider`, `dry_run`.
- **Attributes:** `message`, `last_check`, `last_ok`, `active_login_instance`, and `accounts` (list of `{instance_id, name, provider_state, profile_state, last_refresh, last_refresh_result, pushed_fingerprint}`).
- **Event:** `ytmusic_status_refresh` is fired immediately after `check` commands, self-heal runs, and `login_done`.
- **Commands (`hassio.addon_stdin` or panel):** `check`, `refresh [instance_id]`, `login [instance_id]`, `login_done`.

## Security
- No Google passwords are stored. Text submitted in the paste bar is piped via `xdotool` stdin and never passed on argv or logged.
- Cookie values, Bearer tokens, JWTs, and typed payloads are redacted from all logs.
- Chromium runs as non-root user `chrome` without CDP; VNC binds to `127.0.0.1`; ingress accepts only `172.30.32.2` / `127.0.0.1`.
- `/data/profiles/<instance_id>` contains live Google sessions; keep Home Assistant backups encrypted (browser cache directories are excluded from backups).

---

<a id="deutsch"></a>
# 🇩🇪 Deutsch

**Hält mehrere YouTube-Music-Provider in [Music Assistant](https://music-assistant.io) angemeldet – mit isolierten Profilen, deaktiviertem DBSC, stiller Xvfb-Selbstheilung und mobiler Paste-Leiste.**

Fork unter [`SalikLP/ytm-cookie-sync`](https://github.com/SalikLP/ytm-cookie-sync) (`0.4.0`).

- **Auto-Erkennung:** Entdeckt alle `ytmusic`-Instanzen (inkl. Benutzername) automatisch in Music Assistant; `yt_username`, `ma_instance_id` und `auto_create_provider` entfallen. Bereits gesunde Provider ohne lokales Profil bleiben als `unmanaged_ok` unverändert.
- **Stille Selbstheilung:** Prüft alle `20` min (`check_interval_minutes`) sowie ~60 s nach MA-Neustart lokal den Provider-Status. Bei Ausfall mit gespeichertem Profil startet Chromium `20` s (`headless_settle_seconds`) still auf `Xvfb :99`, beendet per `SIGINT` und überträgt die frischen Cookies an MA (Wiederholungen nach 5/15/45 min bis `max_retries: 3`, danach 6 h Pause). `deep_check_hours` steht standardmäßig auf `0` (aus), `dry_run` auf `false`.
- **Panel & Paste-Leiste:** Standardmäßig auf Dänisch (`da`, wählbar `en`/`de`), startet VNC für `login_required`-Konten automatisch mit vorausgefüllter E-Mail, bietet eine maskierte `xdotool`-Eingabeleiste („Senden“ / „Senden + Enter“) und schließt nach 45 s selbst ab.
- **Sensor & Event:** `sensor.ytm_cookie_sync` meldet Gesamtzustand und `accounts`-Attributliste; bei `check`, Selbstheilung und Abschluss der Anmeldung wird sofort `ytmusic_status_refresh` ausgelöst. `notify_service` ist standardmäßig leer.

Repository: `https://github.com/SalikLP/ytm-cookie-sync`.
