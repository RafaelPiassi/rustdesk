"""Approximate value of a charge in the customer's currency, shown next to
PayPal on the payment page. Display only: the PayPal order stays in BRL.

The rates are the European Central Bank's reference rates, served by
Frankfurter (https://frankfurter.dev, open data, no key). The request carries
only the currency codes, nothing about the customer or the charge. Rates are
kept in memory for 6 hours; if they can't be fetched, no conversion is shown.
"""

import json
import logging
import threading
import time
import urllib.request

log = logging.getLogger(__name__)

# v1 (/v1/latest?symbols=) answers with a Deprecation header pointing at v2;
# providers=ecb keeps v2 on the ECB rates instead of a blend of central banks.
URL = "https://api.frankfurter.dev/v2/rates?base=BRL&quotes=USD,EUR,CNY,INR&providers=ecb"
CURRENCIES = ("USD", "EUR", "CNY", "INR")
TTL = 6 * 3600
RETRY_AFTER = 10 * 60          # after a failure, the page doesn't wait on the API again for 10 minutes
TIMEOUT = 3

# Tests replace this with a callable (url) -> bytes.
TRANSPORT = None

# The customer's language decides the currency; USD is also shown when it's another one.
CURRENCY_BY_LANG = {"en": "USD", "es": "EUR", "fr": "EUR", "zh": "CNY", "hi": "INR"}

_cache: dict = {"rates": None, "until": 0.0}
_lock = threading.Lock()


def _fetch() -> bytes:
    if TRANSPORT is not None:
        return TRANSPORT(URL)
    req = urllib.request.Request(URL, headers={"User-Agent": "license-panel", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read(64 * 1024)


def _parse(raw: bytes) -> dict[str, float]:
    data = json.loads(raw)
    if isinstance(data, list):                         # v2: [{"base", "quote", "rate", "date"}, ...]
        pairs = {d.get("quote"): d.get("rate") for d in data if isinstance(d, dict) and d.get("base") == "BRL"}
    else:                                              # v1: {"base": "BRL", "rates": {...}}
        pairs = (data.get("rates") or {}) if isinstance(data, dict) and data.get("base") == "BRL" else {}
    rates = {}
    for code in CURRENCIES:
        value = pairs.get(code)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            rates[code] = float(value)
    if "USD" not in rates:
        raise ValueError("sem cotação do dólar")
    return rates


def rates() -> dict[str, float] | None:
    """BRL -> currency rates, or None when they couldn't be fetched."""
    with _lock:
        now = time.time()
        if now < _cache["until"]:
            return _cache["rates"]
        try:
            fresh = _parse(_fetch())
        except Exception as exc:                       # network, HTTP, JSON: the page just skips the conversion
            log.warning("cotações indisponíveis: %s", exc)
            fresh = None
        _cache.update(rates=fresh, until=now + (TTL if fresh else RETRY_AFTER))
        return fresh


def clear():
    with _lock:
        _cache.update(rates=None, until=0.0)


# --- formatting ----------------------------------------------------------------

# lang: (decimal, group, Indian grouping, minimum digits to group, digits, pattern)
_FORMATS = {
    "pt": (",", ".", False, 4, None, "{s} {n}"),
    "en": (".", ",", False, 4, None, "{s}{n}"),
    "es": (",", ".", False, 5, None, "{n}\u00a0{s}"),
    "fr": (",", "\u202f", False, 4, None, "{n}\u00a0{s}"),
    "zh": (".", ",", False, 4, None, "{s}{n}"),
    "hi": (".", ",", True, 4, None, "{s}{n}"),
    "ar": ("\u066b", "\u066c", False, 4, "٠١٢٣٤٥٦٧٨٩", "\u200f{n}\u00a0{s}\u200e"),   # LRM: "R$"/"US$" keep their order in RTL text
    "bn": (".", ",", True, 4, "০১২৩৪৫৬৭৮৯", "{n}\u00a0{s}"),
    "ru": (",", "\u00a0", False, 4, None, "{n}\u00a0{s}"),
}
_SYMBOLS = {
    "pt": {"USD": "US$"},
    "en": {"USD": "$"},
    "es": {"USD": "US$", "EUR": "€"},
    "fr": {"USD": "$US", "EUR": "€"},
    "zh": {"USD": "US$", "CNY": "¥"},
    "hi": {"USD": "$", "INR": "₹"},
    "ar": {"USD": "US$"},
    "bn": {"USD": "US$"},
    "ru": {"USD": "$"},
}


def _group(digits: str, sep: str, indian: bool, minimum: int) -> str:
    if len(digits) < minimum:
        return digits
    head, groups = digits[:-3], [digits[-3:]]
    size = 2 if indian else 3
    while head:
        groups.insert(0, head[-size:])
        head = head[:-size]
    return sep.join(groups)


def fmt(value: float, currency: str, lang: str) -> str:
    """value in currency, written the way lang writes money (2 decimals)."""
    dec, grp, indian, minimum, digits, pattern = _FORMATS.get(lang, _FORMATS["pt"])
    whole, cents = f"{abs(value):.2f}".split(".")
    number = _group(whole, grp, indian, minimum) + dec + cents
    if digits:
        number = number.translate(str.maketrans("0123456789", digits))
    symbol = "R$" if currency == "BRL" else _SYMBOLS.get(lang, {}).get(currency, currency)
    return ("-" if value < 0 else "") + pattern.format(s=symbol, n=number)


def paypal_estimate(amount_cents: int, lang: str) -> str | None:
    """E.g. "30,12 € (34,87 US$)" for Spanish, or None without rates."""
    r = rates()
    currency = CURRENCY_BY_LANG.get(lang, "USD")
    if not r or currency not in r:
        return None
    brl = amount_cents / 100
    text = fmt(brl * r[currency], currency, lang)
    if currency != "USD":
        text += f" ({fmt(brl * r['USD'], 'USD', lang)})"
    return text
