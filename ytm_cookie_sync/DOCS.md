# YTM Cookie Sync

*(Deutsch weiter unten)*

## How it works
Music Assistant's YouTube Music provider authenticates with browser cookies. Google rotates short-lived cookies (`__Secure-*PSIDTS`), and Windows/Desktop Chrome sessions with Device Bound Session Credentials (DBSC) cannot be reused on Linux.

This app (fork `SalikLP/ytm-cookie-sync`) manages isolated per-account Chromium sessions on your Home Assistant host for all enabled `ytmusic` providers in Music Assistant:

1. **Auto-discovery & isolation:** Discovers all configured `ytmusic` provider instances (and their stored usernames) directly from Music Assistant. Each `instance_id` gets its own profile under `/data/profiles/<instance_id>` with DBSC explicitly disabled (`EnableBoundSessionCredentials`, `DeviceBoundSessions`) and zero CDP remote control. Already-healthy MA accounts without a local profile stay `unmanaged_ok` and are never touched.
2. **Silent Xvfb self-heal:** Every `check_interval_minutes` (default `20`) and ~60 s after a Music Assistant restart, the app checks MA provider health locally. When an account with a saved profile fails in MA (or when optional `deep_check_hours > 0` detects signed-out cookies), the app runs Chromium silently on `Xvfb :99` for `headless_settle_seconds` (default `20`), flushes SQLite via `SIGINT`, and pushes refreshed cookies through MA's `config/providers/reconfigure` flow (retries at 5/15/45 min up to `max_retries: 3`, then a 6 h pause).
3. **Interactive VNC fallback & mobile paste bar:** If no profile exists or the master Google session is signed out, the account enters `login_required`. Opening **YTM Login** auto-selects the broken account, starts VNC sign-in with its Gmail pre-filled, provides a masked `xdotool` paste bar (`Send` / `Send + Enter`), and auto-finishes 45 s after new sign-in cookies stabilize.
4. **Home Assistant integration:** Updates `sensor.ytm_cookie_sync` (aggregate status + `accounts` attribute list) and fires `ytmusic_status_refresh` immediately after `check` commands, self-heal attempts, and sign-in completion. `notify_service` is empty by default so Home Assistant automations handle notifications.

## Setup
1. Install and start **Music Assistant** and **YT Music PO Token Generator**.
2. In Music Assistant: **Settings → Profile → Long-lived access tokens → Create** (as an **admin** user). The token may include or omit a `"Bearer "` prefix.
3. App configuration: set `ma_token`, adjust `language` (`da` default, `en`, or `de`), and optionally `notify_service`. Defaults are `check_interval_minutes: 20`, `deep_check_hours: 0` (off), `headless_settle_seconds: 20`, `max_retries: 3`, `dry_run: false`.
4. Start the app and open **YTM Login**. Healthy MA accounts show `unmanaged_ok`; any broken account shows `login_required` and starts VNC sign-in automatically.

## Entities & Events
- `sensor.ytm_cookie_sync` – state `ok`, `refreshing`, `login_required`, `login_mode`, `error`, `ma_error`, `no_provider`, `dry_run`; attributes: `message`, `last_check`, `last_ok`, `active_login_instance`, and `accounts` (`instance_id`, `name`, `provider_state`, `profile_state`, `last_refresh`, `last_refresh_result`, `pushed_fingerprint`).
- Event `ytmusic_status_refresh` – fired in Home Assistant immediately after `check` commands, self-heal runs, or `login_done`.

## Commands
Panel buttons or `hassio.addon_stdin` (`input`): `check`, `refresh` (or `refresh <instance_id>`), `login` (or `login <instance_id>`), `login_done`.

## Security
- No Google passwords are stored, and typed paste-bar input is piped via `xdotool` stdin (never logged or passed on argv).
- Cookie values, tokens, JWTs, and authorization headers are redacted from logs.
- Chromium runs as non-root user `chrome` without CDP; VNC binds to localhost only; ingress accepts only Home Assistant (`172.30.32.2` / `127.0.0.1`).
- `/data/profiles/<instance_id>` holds live Google sessions – keep Home Assistant backups encrypted (caches are excluded from backups).

---

# YTM Cookie Sync (Deutsch)

## Funktionsweise
Dieser Fork (`SalikLP/ytm-cookie-sync`) verwaltet isolierte Chromium-Profile pro Music-Assistant-`ytmusic`-Instanz unter `/data/profiles/<instance_id>` ohne CDP-Fernsteuerung und mit deaktiviertem DBSC (`EnableBoundSessionCredentials`, `DeviceBoundSessions`):

1. **Auto-Erkennung:** Alle `ytmusic`-Provider (samt gespeichertem Benutzernamen) werden automatisch aus Music Assistant gelesen. Bereits funktionierende Konten ohne lokales Profil bleiben als `unmanaged_ok` unangetastet.
2. **Stille Xvfb-Selbstheilung:** Alle `check_interval_minutes` (Standard `20`) sowie ~60 s nach einem MA-Neustart prüft die App lokal den Provider-Status. Bei Ausfall eines Kontos mit gespeichertem Profil (oder bei optionalem `deep_check_hours > 0`) startet Chromium für `headless_settle_seconds` (`20` s) still auf `Xvfb :99`, schreibt Cookies per `SIGINT` und überträgt sie über `config/providers/reconfigure` an MA (Wiederholungen nach 5/15/45 min bis `max_retries: 3`, danach 6 h Pause).
3. **VNC-Anmeldung & Paste-Leiste:** Ist kein Profil vorhanden oder die Google-Sitzung abgemeldet, wechselt das Konto auf `login_required`. Im Panel **YTM Login** (Standard `da`, wählbar `en`/`de`) wird das Konto automatisch gewählt, VNC mit vorausgefüllter E-Mail gestartet, eine maskierte `xdotool`-Eingabeleiste bereitgestellt und nach 45 s automatisch abgeschlossen.
4. **Home Assistant:** Aktualisiert `sensor.ytm_cookie_sync` (inkl. `accounts`-Attributliste) und sendet bei Prüfungen, Selbstheilung und abgeschlossenem Login sofort das Event `ytmusic_status_refresh`. `notify_service` ist standardmäßig leer.

## Einrichtung & Befehle
`ma_token` (Admin-Token, mit oder ohne `"Bearer "`) setzen; `dry_run` ist standardmäßig `false`, `deep_check_hours` `0` (aus). Befehle über `hassio.addon_stdin`: `check`, `refresh [instance_id]`, `login [instance_id]`, `login_done`.

## Sicherheit
Keine gespeicherten Google-Passwörter; Eingaben über `xdotool` laufen ausschließlich über stdin; Cookies/Tokens/Passwörter werden aus allen Logs gefiltert. Sicherungen verschlüsselt halten.
