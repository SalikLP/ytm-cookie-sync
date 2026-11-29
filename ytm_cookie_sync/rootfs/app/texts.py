"""User-facing texts (status messages, notifications). Logs stay in English."""
from __future__ import annotations

TEXTS: dict[str, dict[str, str]] = {
    "da": {
        "ok": "YouTube Music i Music Assistant virker",
        "ok_refreshed": "Cookies fornyet og bekræftet af Music Assistant",
        "no_provider": "Ingen YouTube Music-udbyder er konfigureret i Music Assistant",
        "provider_disabled": "Alle YouTube Music-udbydere er deaktiveret i Music Assistant – ingen handling",
        "refreshing": "Fornyelse i gang ({reason})",
        "next_attempt": "{reason} – næste fornyelsesforsøg om {wait} min",
        "login_required": "Login krævet for {accounts}{hint}. "
                          "Åbn \"YTM Login\" i Home Assistant, vælg kontoen, og log ind.",
        "login_required_title": "YouTube Music: login krævet",
        "consent_hint": " (samtykkeside)",
        "dry_run": "Testtilstand (dry_run): gyldige browser-cookies fundet for {name}, men IKKE sendt til Music Assistant "
                   "(fingeraftryk {fp}).",
        "login_mode": "Logintilstand aktiv ({name}) – log ind på YouTube Music i appens browser",
        "login_failed_start": "Logintilstand kunne ikke startes: {err}",
        "login_not_detected_title": "YouTube Music: login ikke registreret",
        "login_not_detected": "Intet gyldigt YouTube Music-login fundet i appens browser{hint}. Log ind igen.",
        "fail_retry": "Fornyelse mislykkedes (forsøg {n}/{max}): {msg}. Næste forsøg om {wait} min.",
        "fail_final": "Fornyelse mislykkedes {n} gange: {msg}. Næste forsøg om 6 t.",
        "fail_final_title": "YouTube Music: automatisk fornyelse mislykkedes",
        "internal_error": "Intern fejl: {err}",
        "check_unclear": "YouTube-loginkontrol gav intet entydigt resultat (ikke tilgængelig eller samtykkeside)",
        "push_verify_failed": "Cookies sendt, men efterfølgende kontrol i Music Assistant mislykkedes",
        "notify_suffix": " Åbn Home Assistant-appen → sidepanel \"YTM Login\".",
        "stamp": "%d.%m.%Y · %H:%M",
    },
    "en": {
        "ok": "YouTube Music in Music Assistant is working",
        "ok_refreshed": "Cookies renewed and confirmed by Music Assistant",
        "no_provider": "No YouTube Music provider is configured in Music Assistant",
        "provider_disabled": "All YouTube Music providers are disabled in Music Assistant – no action",
        "refreshing": "Renewal in progress ({reason})",
        "next_attempt": "{reason} – next renewal attempt in {wait} min",
        "login_required": "Sign-in required for {accounts}{hint}. "
                          "Open \"YTM Login\" in Home Assistant, select the account, and sign in.",
        "login_required_title": "YouTube Music: sign-in required",
        "consent_hint": " (consent page)",
        "dry_run": "Test mode (dry_run): valid browser cookies found for {name} but NOT sent to Music Assistant "
                   "(fingerprint {fp}).",
        "login_mode": "Sign-in mode active ({name}) – sign in to YouTube Music in the app browser",
        "login_failed_start": "Sign-in mode could not be started: {err}",
        "login_not_detected_title": "YouTube Music: sign-in not detected",
        "login_not_detected": "No valid YouTube Music sign-in found in the app browser{hint}. Please sign in again.",
        "fail_retry": "Renewal failed (attempt {n}/{max}): {msg}. Next attempt in {wait} min.",
        "fail_final": "Renewal failed {n} times: {msg}. Next attempt in 6 h.",
        "fail_final_title": "YouTube Music: automatic renewal failed",
        "internal_error": "Internal error: {err}",
        "check_unclear": "YouTube sign-in check inconclusive (unreachable or consent page)",
        "push_verify_failed": "Cookies sent, but the follow-up check in Music Assistant failed",
        "notify_suffix": " Open the Home Assistant app → sidebar \"YTM Login\".",
        "stamp": "%Y-%m-%d %H:%M",
    },
    "de": {
        "ok": "YouTube Music in Music Assistant funktioniert",
        "ok_refreshed": "Cookies erneuert und von Music Assistant bestätigt",
        "no_provider": "In Music Assistant ist kein YouTube-Music-Provider eingerichtet",
        "provider_disabled": "Alle YouTube-Music-Provider sind in Music Assistant deaktiviert – keine Aktion",
        "refreshing": "Erneuerung läuft ({reason})",
        "next_attempt": "{reason} – nächster Erneuerungsversuch in {wait} min",
        "login_required": "Anmeldung nötig für {accounts}{hint}. "
                          "Bitte „YTM Login“ in Home Assistant öffnen, Konto wählen und anmelden.",
        "login_required_title": "YouTube Music: neue Anmeldung nötig",
        "consent_hint": " (Einwilligungsseite)",
        "dry_run": "Testmodus (dry_run): gültige Browser-Cookies für {name} gefunden, aber NICHT an Music Assistant "
                   "übertragen (Fingerabdruck {fp}).",
        "login_mode": "Anmeldemodus aktiv ({name}) – YouTube Music im App-Browser anmelden",
        "login_failed_start": "Anmeldemodus nicht startbar: {err}",
        "login_not_detected_title": "YouTube Music: Anmeldung nicht erkannt",
        "login_not_detected": "Im App-Browser ist keine gültige YouTube-Music-Anmeldung erkenbar{hint}. "
                              "Bitte erneut anmelden.",
        "fail_retry": "Erneuerung fehlgeschlagen (Versuch {n}/{max}): {msg}. Neuer Versuch in {wait} min.",
        "fail_final": "Erneuerung {n}x fehlgeschlagen: {msg}. Nächster Versuch in 6 h.",
        "fail_final_title": "YouTube Music: automatische Erneuerung fehlgeschlagen",
        "internal_error": "Interner Fehler: {err}",
        "check_unclear": "YouTube-Anmeldeprüfung ohne eindeutiges Ergebnis (nicht erreichbar oder Einwilligungsseite)",
        "push_verify_failed": "Cookies übertragen, Nachkontrolle in Music Assistant aber nicht erfolgreich",
        "notify_suffix": " Home-Assistant-App öffnen → Seitenleiste „YTM Login“.",
        "stamp": "%d.%m.%Y · %H:%M Uhr",
    },
}


class Translator:
    """Localized string formatter with Danish fallback."""

    def __init__(self, language: str = "da") -> None:
        self.lang = language if language in TEXTS else "da"

    def __call__(self, key: str, **kw) -> str:
        text = TEXTS[self.lang].get(key) or TEXTS["da"][key]
        return text.format(**kw) if kw else text
