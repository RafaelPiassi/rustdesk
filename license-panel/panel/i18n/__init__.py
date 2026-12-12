"""Translations of the customer's payment page. The administration stays in
Portuguese.

The Portuguese text is the key and each language has panel/i18n/<code>.json;
a text without a translation is shown in Portuguese. The language comes from
?lang=xx, then the cookie that remembers it, then Accept-Language; without
any of them, Portuguese.
"""

import json
from pathlib import Path

from flask import current_app, g, request

DEFAULT = "pt"
COOKIE = "lang"
# code: (name written in the language itself, <html lang>, direction)
LANGUAGES = {
    "pt": ("Português", "pt-BR", "ltr"),
    "en": ("English", "en", "ltr"),
    "zh": ("简体中文", "zh-Hans", "ltr"),
    "hi": ("हिन्दी", "hi", "ltr"),
    "es": ("Español", "es", "ltr"),
    "ar": ("العربية", "ar", "rtl"),
    "fr": ("Français", "fr", "ltr"),
    "bn": ("বাংলা", "bn", "ltr"),
    "ru": ("Русский", "ru", "ltr"),
}

_catalogs: dict[str, dict[str, str]] = {}


def catalog(code: str) -> dict[str, str]:
    if code not in _catalogs:
        path = Path(__file__).with_name(f"{code}.json")
        _catalogs[code] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return _catalogs[code]


def choose() -> str:
    """The language of this request (only the payment page calls it)."""
    wanted = request.args.get("lang", "").strip().lower()
    if wanted in LANGUAGES:
        return wanted
    saved = request.cookies.get(COOKIE, "")
    if saved in LANGUAGES:
        return saved
    for value, quality in request.accept_languages:
        primary = value.replace("_", "-").split("-")[0].lower()
        if quality > 0 and primary in LANGUAGES:
            return primary
    return DEFAULT


def current() -> str:
    return g.get("lang", DEFAULT)


def translate(text: str, lang: str | None = None, **values) -> str:
    lang = lang or current()
    out = text if lang == DEFAULT else (catalog(lang).get(text) or text)
    return out.format(**values) if values else out


def remember(response):
    """Keeps a language picked with ?lang for the next visits to the payment pages."""
    wanted = request.args.get("lang", "").strip().lower()
    if wanted in LANGUAGES and request.cookies.get(COOKIE) != wanted:
        response.set_cookie(COOKIE, wanted, max_age=365 * 86400, path="/pagar", httponly=True,
                            samesite="Lax", secure=current_app.config["SESSION_COOKIE_SECURE"])
    response.vary.add("Accept-Language")
    response.vary.add("Cookie")
    return response


def register(app):
    app.jinja_env.globals["t"] = translate
    app.jinja_env.filters["t"] = translate
    app.jinja_env.globals["LANGUAGES"] = LANGUAGES
