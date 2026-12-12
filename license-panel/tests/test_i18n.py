"""The customer's payment page in several languages, and the approximate
PayPal value in the customer's currency (rates simulated, no network)."""

import json
import re
from pathlib import Path

import pytest

from panel import fx, i18n
from test_billing import app, client, fake, new_customer, new_order, row  # noqa: F401  (fixtures)
from test_panel import login

RATES_V2 = json.dumps([
    {"date": "2026-12-11", "base": "BRL", "quote": "CNY", "rate": 1.1644},
    {"date": "2026-12-11", "base": "BRL", "quote": "EUR", "rate": 0.16109},
    {"date": "2026-12-11", "base": "BRL", "quote": "INR", "rate": 16.1094},
    {"date": "2026-12-11", "base": "BRL", "quote": "USD", "rate": 0.1743},
]).encode()


class Rates:
    def __init__(self, raw=RATES_V2):
        self.raw, self.urls = raw, []

    def __call__(self, url):
        self.urls.append(url)
        if isinstance(self.raw, Exception):
            raise self.raw
        return self.raw


@pytest.fixture
def rates(monkeypatch):
    r = Rates()
    monkeypatch.setattr(fx, "TRANSPORT", r)
    fx.clear()
    return r


@pytest.fixture
def order(client):
    login(client)
    cid, token = new_customer(client)
    oid, ptoken = new_order(client, cid, token)          # R$ 199,90, 2 serials
    return oid, ptoken, token


def html_tag(page):
    return re.search(r"<html[^>]*>", page).group(0)


# --- choosing the language ------------------------------------------------------

def test_portuguese_without_any_hint(app, order):
    page = app.test_client().get(f"/pagar/{order[1]}").get_data(as_text=True)
    assert 'lang="pt-BR"' in html_tag(page) and 'dir="ltr"' in html_tag(page)
    assert "<h1>Pagamento</h1>" in page and "R$ 199,90" in page
    assert "2 licença(s) de acesso remoto, 365 dias" in page


def test_lang_parameter_wins_and_is_remembered(app, order):
    visitor = app.test_client()
    r = visitor.get(f"/pagar/{order[1]}?lang=en", headers={"Accept-Language": "fr"})
    page = r.get_data(as_text=True)
    assert 'lang="en"' in html_tag(page) and "<h1>Payment</h1>" in page
    assert "2 remote access license(s), 365 days" in page and "R$199.90" in page
    cookie = r.headers["Set-Cookie"]
    assert cookie.startswith("lang=en;") and "Path=/pagar" in cookie and "HttpOnly" in cookie
    assert "Accept-Language" in r.headers["Vary"]
    # Next visit, no parameter: the cookie beats Accept-Language.
    again = visitor.get(f"/pagar/{order[1]}", headers={"Accept-Language": "fr"}).get_data(as_text=True)
    assert "<h1>Payment</h1>" in again
    # The parameter beats the cookie.
    assert "<h1>Оплата</h1>" in visitor.get(f"/pagar/{order[1]}?lang=ru").get_data(as_text=True)


@pytest.mark.parametrize("header, title", [
    ("fr-CA,fr;q=0.9,en;q=0.5", "Paiement"),
    ("de-DE,de;q=0.9,es;q=0.8", "Pago"),
    ("zh-CN,zh;q=0.9", "付款"),
    ("hi-IN", "भुगतान"),
    ("bn-BD,bn;q=0.9", "পেমেন্ট"),
    ("en;q=0, ru;q=0.5", "Оплата"),
    ("de-DE,ja;q=0.8", "Pagamento"),       # nothing supported: Portuguese
    ("", "Pagamento"),
])
def test_accept_language_and_fallback(app, order, header, title):
    page = app.test_client().get(f"/pagar/{order[1]}", headers={"Accept-Language": header}).get_data(as_text=True)
    assert f"<h1>{title}</h1>" in page


def test_unknown_lang_parameter_falls_back(app, order):
    visitor = app.test_client()
    r = visitor.get(f"/pagar/{order[1]}?lang=xx", headers={"Accept-Language": "es"})
    assert "<h1>Pago</h1>" in r.get_data(as_text=True)
    assert not any(c.startswith("lang=") for c in r.headers.getlist("Set-Cookie"))


def test_arabic_is_right_to_left(app, order):
    page = app.test_client().get(f"/pagar/{order[1]}?lang=ar").get_data(as_text=True)
    tag = html_tag(page)
    assert 'lang="ar"' in tag and 'dir="rtl"' in tag
    assert "<h1>الدفع</h1>" in page and "<b>\u200f١٩٩٫٩٠\u00a0R$\u200e</b>" in page
    # The codes the customer copies stay left to right.
    assert all('dir="ltr"' in m for m in re.findall(r"<textarea[^>]*>", page))


def test_language_picker_names_each_language_in_itself(app, order):
    page = app.test_client().get(f"/pagar/{order[1]}?lang=es").get_data(as_text=True)
    picker = re.search(r'<nav class="langs".*?</nav>', page, re.S).group(0)
    for code, (name, tag, _dir) in i18n.LANGUAGES.items():
        assert f'href="?lang={code}"' in picker and f'lang="{tag}"' in picker and name in picker
    assert 'aria-current="true">Español<' in picker and 'aria-label="Idioma"' in picker


def test_flash_messages_are_translated(app, client, order):
    oid, ptoken, token = order
    client.post(f"/orders/{oid}/cancel", data={"csrf": token})
    visitor = app.test_client()
    page = visitor.get(f"/pagar/{ptoken}?lang=en").get_data(as_text=True)
    assert "This payment request is no longer open. Please contact whoever sent it to you." in page
    with visitor.session_transaction() as s:     # a closed charge has no form (and so no CSRF token) to copy
        s["csrf"] = "x"
    done = visitor.post(f"/pagar/{ptoken}", data={"method": "manual", "csrf": "x"}, follow_redirects=True)
    assert '<div class="flash error">This payment request is no longer open.</div>' in done.get_data(as_text=True)


def test_admin_pages_stay_in_portuguese(client, order):
    client.set_cookie("lang", "en", path="/")
    page = client.get(f"/orders/{order[0]}", headers={"Accept-Language": "en"}).get_data(as_text=True)
    assert 'lang="pt-BR"' in html_tag(page) and "Cobrança" in page and "Payment" not in page


def test_catalogs_cover_every_text_with_the_same_placeholders():
    folder = Path(i18n.__file__).parent
    template = (folder.parent / "templates" / "pay.html").read_text(encoding="utf-8")
    keys = set(re.findall(r"""\bt\((["'])(.+?)\1""", template))
    keys = {k for _q, k in keys} | {"Aguardando pagamento", "Paga", "Cancelada",
                                    "{n} licença(s) de acesso remoto, {dias} dias",
                                    "Renovação de {n} licença(s) de acesso remoto por {dias} dias",
                                    "Esta cobrança não está mais aberta.",
                                    "Muitas tentativas. Aguarde alguns minutos.",
                                    "Esta cobrança já foi paga. Obrigado!",
                                    "Não foi possível gerar o pagamento por esta forma agora. Tente outra."}
    codes = [c for c in i18n.LANGUAGES if c != i18n.DEFAULT]
    assert sorted(p.stem for p in folder.glob("*.json")) == sorted(codes)
    for code in codes:
        cat = json.loads((folder / f"{code}.json").read_text(encoding="utf-8"))
        assert keys <= set(cat), (code, keys - set(cat))
        for key, text in cat.items():
            assert set(re.findall(r"{\w+}", key)) == set(re.findall(r"{\w+}", text)), (code, key)
            assert text.strip(), (code, key)


# --- PayPal in the customer's currency -------------------------------------------

def paypal_note(page):
    m = re.search(r'<p class="muted fx">(.*?)</p>', page, re.S)
    return m.group(1) if m else None


@pytest.mark.parametrize("lang, expected", [
    ("pt", "PayPal: Aprox. US$ 34,84. A cobrança é em reais; o PayPal converte pela cotação dele no pagamento."),
    ("en", "PayPal: Approx. $34.84. The charge is in Brazilian reais"),
    ("es", "PayPal: Aprox. 32,20\u00a0€ (34,84\u00a0US$)."),
    ("fr", "PayPal: Env. 32,20\u00a0€ (34,84\u00a0$US)."),
    ("zh", "PayPal: 约 ¥232.76 (US$34.84)。"),
    ("hi", "PayPal: लगभग ₹3,220.27 ($34.84)।"),
    ("ar", "PayPal: حوالي \u200f٣٤٫٨٤\u00a0US$\u200e."),
    ("bn", "PayPal: আনুমানিক ৩৪.৮৪\u00a0US$।"),
    ("ru", "PayPal: Примерно 34,84\u00a0$."),
])
def test_paypal_estimate_in_the_language_currency(app, order, rates, lang, expected):
    page = app.test_client().get(f"/pagar/{order[1]}?lang={lang}").get_data(as_text=True)
    note = paypal_note(page)
    assert note is not None and note.startswith(expected), note
    assert rates.urls == [fx.URL]


def test_paypal_estimate_next_to_the_chosen_paypal_and_order_stays_in_brl(app, fake, order, rates):
    oid, ptoken, _ = order
    visitor = app.test_client()
    page = visitor.get(f"/pagar/{ptoken}?lang=en").get_data(as_text=True)
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    page = visitor.post(f"/pagar/{ptoken}", data={"method": "paypal", "csrf": csrf},
                        follow_redirects=True).get_data(as_text=True)
    assert "Continue to PayPal" in page
    assert paypal_note(page).startswith("Approx. $34.84.")         # no "PayPal:" prefix once chosen
    pp = row(app, oid)["gateway_id"]
    assert fake.pp_orders[pp]["purchase_units"][0]["amount"] == {"currency_code": "BRL", "value": "199.90"}
    assert len(rates.urls) == 1                                     # cached


def test_no_estimate_when_rates_fail_or_paypal_is_off(app, order, rates):
    rates.raw = OSError("timeout")
    page = app.test_client().get(f"/pagar/{order[1]}?lang=en").get_data(as_text=True)
    assert paypal_note(page) is None and "<h1>Payment</h1>" in page
    # A failure is not retried on every visit.
    app.test_client().get(f"/pagar/{order[1]}?lang=en")
    assert len(rates.urls) == 1
    fx.clear()
    rates.raw = RATES_V2
    app.config["PAY_METHODS"] = "manual,mercadopago"
    page = app.test_client().get(f"/pagar/{order[1]}?lang=en").get_data(as_text=True)
    assert paypal_note(page) is None and len(rates.urls) == 1        # without PayPal, no request at all


def test_no_estimate_on_a_paid_charge(app, client, order, rates):
    oid, ptoken, token = order
    client.post(f"/orders/{oid}/paid", data={"csrf": token})
    page = app.test_client().get(f"/pagar/{ptoken}?lang=en").get_data(as_text=True)
    assert "Payment confirmed" in page and paypal_note(page) is None and rates.urls == []


# --- fx ---------------------------------------------------------------------------

def test_rates_are_cached_for_six_hours(monkeypatch, rates):
    now = [1_000_000.0]
    monkeypatch.setattr(fx.time, "time", lambda: now[0])
    assert fx.rates()["USD"] == 0.1743
    now[0] += fx.TTL - 1
    fx.rates()
    assert len(rates.urls) == 1
    now[0] += 2
    fx.rates()
    assert len(rates.urls) == 2


@pytest.mark.parametrize("raw, ok", [
    (RATES_V2, True),
    (json.dumps({"amount": 1.0, "base": "BRL", "date": "2026-12-11",
                 "rates": {"CNY": 1.1644, "EUR": 0.16109, "INR": 16.1088, "USD": 0.1743}}).encode(), True),   # v1
    (json.dumps({"status": 422, "message": "unknown parameter"}).encode(), False),
    (json.dumps([{"base": "USD", "quote": "USD", "rate": 1}]).encode(), False),
    (json.dumps({"base": "BRL", "rates": {"USD": -1}}).encode(), False),
    (b"<html>", False),
])
def test_rates_parsing(rates, raw, ok):
    rates.raw = raw
    assert (fx.rates() is not None) == ok


def test_money_formats():
    assert fx.fmt(1234567.891, "INR", "hi") == "₹12,34,567.89"
    assert fx.fmt(1234.5, "EUR", "es") == "1234,50\u00a0€"
    assert fx.fmt(12345.6, "EUR", "es") == "12.345,60\u00a0€"
    assert fx.fmt(12345.6, "EUR", "fr") == "12\u202f345,60\u00a0€"
    assert fx.fmt(1234.5, "USD", "en") == "$1,234.50"
    assert fx.fmt(1234.5, "USD", "ru") == "1\u00a0234,50\u00a0$"
    assert fx.fmt(1234.5, "USD", "ar") == "\u200f١٬٢٣٤٫٥٠\u00a0US$\u200e"
    assert fx.fmt(123456.7, "USD", "bn") == "১,২৩,৪৫৬.৭০\u00a0US$"
    assert fx.fmt(199.9, "BRL", "pt") == "R$ 199,90"
