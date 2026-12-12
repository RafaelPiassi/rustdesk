import hashlib
import hmac
import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest

from panel import billing, create_app, db, licensing, payments
from test_panel import M1, call, csrf, decode, login


class Fake:
    """Mercado Pago, PayPal and PicPay as far as the panel uses them."""

    def __init__(self):
        self.calls = []
        self.mp_payments = {}
        self.pp_orders = {}
        self.pc_charges = {}
        self.pp_verification = "SUCCESS"

    def __call__(self, method, url, headers, body):
        u = urlsplit(url)
        path, q = u.path, parse_qs(u.query)
        self.calls.append((method, u.netloc + path))
        data = json.loads(body) if body and headers.get("Content-Type") == "application/json" else {}

        def ok(obj, status=200):
            return status, json.dumps(obj).encode()

        if u.netloc == "api.mercadopago.com":
            assert headers["Authorization"] == "Bearer TEST-mp"
            if path == "/checkout/preferences":
                return ok({"id": "pref-1", "init_point": "https://mp.test/pref-1"}, 201)
            if path.startswith("/checkout/preferences/"):
                return ok({})
            if path == "/v1/payments/search":
                ref = q["external_reference"][0]
                return ok({"results": [p for p in self.mp_payments.values() if p["external_reference"] == ref]})
            if path.startswith("/v1/payments/"):
                p = self.mp_payments.get(path.rsplit("/", 1)[1])
                return ok(p) if p else (404, b"{}")
        if u.netloc == "api-m.sandbox.paypal.com":
            if path == "/v1/oauth2/token":
                assert headers["Authorization"].startswith("Basic ")
                return ok({"access_token": "pp", "expires_in": 3600})
            if path == "/v2/checkout/orders":
                oid = f"PP{len(self.pp_orders) + 1}"
                unit = data["purchase_units"][0]
                self.pp_orders[oid] = {"id": oid, "status": "CREATED", "purchase_units": [
                    {"custom_id": unit["custom_id"], "amount": unit["amount"]}], "return": data["payment_source"]}
                return ok({"id": oid, "links": [{"rel": "payer-action", "href": f"https://pp.test/?token={oid}"}]}, 201)
            if path.endswith("/capture"):
                o = self.pp_orders[path.split("/")[4]]
                if o["status"] != "APPROVED":
                    return 422, b"{}"
                o["status"] = "COMPLETED"
                unit = o["purchase_units"][0]
                unit["payments"] = {"captures": [{"status": "COMPLETED", "amount": unit["amount"]}]}
                return ok(o, 201)
            if path.startswith("/v2/checkout/orders/"):
                return ok(self.pp_orders[path.rsplit("/", 1)[1]])
            if path == "/v1/notifications/verify-webhook-signature":
                return ok({"verification_status": self.pp_verification})
        if u.netloc == "ecommerce-api.svcp.ppay.me":
            if path == "/oauth2/token":
                return ok({"access_token": "pc", "expires_in": 300})
            assert headers["Authorization"] == "Bearer pc"
            if path == "/charge/wallet":
                mcid = data["merchantChargeId"]
                self.pc_charges[mcid] = {"merchantChargeId": mcid, "chargeStatus": "PRE_AUTHORIZED",
                                         "amount": data["transactions"][0]["amount"]}
                return ok({**self.pc_charges[mcid], "transactions": [{"wallet": {
                    "qrCode": f"https://picpay.test/{mcid}", "qrCodeBase64": "data:image/png;base64,AAAA"}}]}, 201)
            if path.endswith("/refund"):
                self.pc_charges[path.split("/")[2]]["chargeStatus"] = "CANCELED"
                return ok({})
            if path.startswith("/charge/"):
                c = self.pc_charges.get(path.split("/")[2])
                return ok(c) if c else (404, b"{}")
        return 599, f"not simulated: {method} {url}".encode()


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(payments, "TRANSPORT", f)
    payments._tokens.clear()
    return f


@pytest.fixture
def app(tmp_path, fake):
    app = create_app({
        "DATA_DIR": tmp_path, "DATABASE": str(tmp_path / "t.sqlite3"), "ADMIN_PASSWORD": "senha-de-teste",
        "SECRET_KEY": "test", "SESSION_COOKIE_SECURE": False, "PUBLIC_URL": "https://licencas.test",
    })
    app.config.update(
        PAY_METHODS="manual,mercadopago,paypal,picpay", PIX_KEY="pix@empresa.com",
        MERCADOPAGO_ACCESS_TOKEN="TEST-mp", MERCADOPAGO_WEBHOOK_SECRET="mp-secret",
        PAYPAL_CLIENT_ID="id", PAYPAL_CLIENT_SECRET="s", PAYPAL_WEBHOOK_ID="WH",
        PICPAY_CLIENT_ID="id", PICPAY_CLIENT_SECRET="s", PICPAY_WEBHOOK_TOKEN="pc-token",
    )
    from panel import api, billing, web
    api.limiter.hits.clear()
    web.login_limiter.hits.clear()
    billing.choose_limiter.hits.clear()
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def new_customer(client, email="ti@agro.com", document="11.222.333/0001-81"):
    token = csrf(client, "/customers")
    r = client.post("/customers", data={"name": "Agro Ltda", "email": email, "document": document, "csrf": token})
    return int(r.headers["Location"].rsplit("/", 1)[1]), token


def new_order(client, cid, token, **form):
    data = {"kind": "new", "count": "2", "validity_days": "365", "amount": "199,90", "csrf": token, **form}
    r = client.post(f"/customers/{cid}/orders", data=data)
    assert r.status_code == 302, r.get_data(as_text=True)
    oid = int(r.headers["Location"].rsplit("/", 1)[1])
    with client.application.app_context():
        return oid, db.get().execute("SELECT token FROM orders WHERE id = ?", (oid,)).fetchone()[0]


def row(app, oid):
    with app.app_context():
        return dict(db.get().execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone())


def choose(client, ptoken, method):
    page = client.get(f"/pagar/{ptoken}").get_data(as_text=True)
    return client.post(f"/pagar/{ptoken}", data={"method": method, "csrf": csrf_of(page)}, follow_redirects=True)


def csrf_of(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_enabled_methods_need_credentials(app):
    with app.app_context():
        assert [g.name for g in payments.enabled()] == ["manual", "mercadopago", "paypal", "picpay"]
        app.config["PAYPAL_CLIENT_SECRET"] = ""
        assert [g.name for g in payments.enabled()] == ["manual", "mercadopago", "picpay"]
        assert payments.order_from_ref("BS-7-ab") == 7 and payments.order_from_ref("HML-7") is None
        code = payments.pix_code("pix@empresa.com", "Boa Safra", "Goiânia", 19990, "BS1")
        assert code.startswith("000201") and "5406199.90" in code and code[-4:] == payments.crc16(code[:-4])


def test_order_link_choice_and_mercadopago_webhook(app, client, fake):
    login(client)
    cid, token = new_customer(client)
    oid, ptoken = new_order(client, cid, token)
    admin_page = client.get(f"/orders/{oid}").get_data(as_text=True)
    assert f"https://licencas.test/pagar/{ptoken}" in admin_page and "R$ 199,90" in admin_page

    visitor = app.test_client()                      # the customer has no login
    page = visitor.get(f"/pagar/{ptoken}").get_data(as_text=True)
    for m in ("manual", "mercadopago", "paypal", "picpay"):
        assert f'value="{m}"' in page
    html = choose(visitor, ptoken, "manual").get_data(as_text=True)
    assert "Pix copia e cola" in html and re.search(r"000201\d+", html)
    html = choose(visitor, ptoken, "mercadopago").get_data(as_text=True)
    assert "Continuar no Mercado Pago" in html and "https://mp.test/pref-1" in html
    assert row(app, oid)["pay_code"] == ""          # the Pix code gave way to the link

    fake.mp_payments["55"] = {"status": "approved", "currency_id": "BRL", "external_reference": f"BS-{oid}",
                              "transaction_amount": 199.9}

    def signed(data_id, secret="mp-secret"):
        msg = f"id:{data_id};request-id:r1;ts:1;"
        return {"x-signature": f"ts=1,v1={hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()}",
                "x-request-id": "r1"}

    url = "/webhooks/pagamento/mercadopago?data.id=55&type=payment"
    assert visitor.post(url, json={"type": "payment"}).status_code == 401
    assert visitor.post(url, json={"type": "payment"}, headers=signed("55", "other")).status_code == 401
    assert visitor.post(url, json={"type": "payment"}, headers=signed("55")).status_code == 200
    assert visitor.post(url, json={"type": "payment"}, headers=signed("55")).status_code == 200
    o = row(app, oid)
    assert o["status"] == "paid" and o["paid_via"] == "mercadopago"
    with app.app_context():
        serials = [r[0] for r in db.get().execute("SELECT serial FROM licenses WHERE customer_id = ?", (cid,))]
    assert len(serials) == 2 and sorted(o["serials"].split()) == sorted(serials)   # issued once
    done = visitor.get(f"/pagar/{ptoken}").get_data(as_text=True)
    assert "Pagamento confirmado" in done and serials[0] in done
    assert decode(app, call(visitor, "/api/v1/activate", serials[0]).json["token"])["state"] == "active"


def test_short_or_foreign_payment_is_ignored(app, client, fake):
    login(client)
    cid, token = new_customer(client)
    oid, ptoken = new_order(client, cid, token)
    choose(app.test_client(), ptoken, "mercadopago")
    app.config["MERCADOPAGO_WEBHOOK_SECRET"] = ""
    fake.mp_payments["1"] = {"status": "approved", "currency_id": "BRL", "external_reference": f"BS-{oid}",
                             "transaction_amount": 10}
    fake.mp_payments["2"] = {"status": "approved", "currency_id": "BRL", "external_reference": f"HML-{oid}",
                             "transaction_amount": 199.9}
    for pid in ("1", "2"):
        assert client.post(f"/webhooks/pagamento/mercadopago?data.id={pid}&type=payment", json={}).status_code == 200
    assert row(app, oid)["status"] == "pending"


def test_paypal_return_captures_and_renews(app, client, fake):
    login(client)
    cid, token = new_customer(client)
    with app.app_context():
        licensing.create_licenses(cid, 1, 30, False, "", "t")
        lid, serial = db.get().execute("SELECT id, serial FROM licenses WHERE customer_id = ?", (cid,)).fetchone()
    call(client, "/api/v1/activate", serial)
    with app.app_context():
        before = db.get().execute("SELECT expires_at FROM licenses WHERE id = ?", (lid,)).fetchone()[0]
    oid, ptoken = new_order(client, cid, token, kind="renew", license_ids=str(lid), count="", amount="99")

    visitor = app.test_client()
    html = choose(visitor, ptoken, "paypal").get_data(as_text=True)
    pp = row(app, oid)["gateway_id"]
    assert f"https://pp.test/?token={pp}" in html
    assert fake.pp_orders[pp]["return"]["paypal"]["experience_context"]["return_url"] == \
        f"https://licencas.test/pagar/{ptoken}/paypal"
    visitor.get(f"/pagar/{ptoken}/paypal?token={pp}")
    assert row(app, oid)["status"] == "pending"       # not approved yet
    fake.pp_orders[pp]["status"] = "APPROVED"
    r = visitor.get(f"/pagar/{ptoken}/paypal?token={pp}&PayerID=X", follow_redirects=True)
    assert "renovadas por 365 dias" in r.get_data(as_text=True)
    with app.app_context():
        after = db.get().execute("SELECT expires_at FROM licenses WHERE id = ?", (lid,)).fetchone()[0]
    assert after - before == 365 * licensing.DAY

    event = {"event_type": "PAYMENT.CAPTURE.COMPLETED",
             "resource": {"supplementary_data": {"related_ids": {"order_id": pp}}}}
    fake.pp_verification = "FAILURE"
    assert visitor.post("/webhooks/pagamento/paypal", json=event).status_code == 401
    fake.pp_verification = "SUCCESS"
    assert visitor.post("/webhooks/pagamento/paypal", json=event).status_code == 200
    with app.app_context():                           # renewed once, not twice
        assert db.get().execute("SELECT expires_at FROM licenses WHERE id = ?", (lid,)).fetchone()[0] == after


def test_picpay_qr_switch_and_webhook(app, client, fake):
    login(client)
    cid, token = new_customer(client)
    oid, ptoken = new_order(client, cid, token)
    visitor = app.test_client()
    html = choose(visitor, ptoken, "picpay").get_data(as_text=True)
    first = row(app, oid)["gateway_id"]
    assert "Abra o app PicPay" in html and first.startswith(f"BS-{oid}-") and len(first) <= 36
    choose(visitor, ptoken, "mercadopago")
    assert fake.pc_charges[first]["chargeStatus"] == "CANCELED"
    choose(visitor, ptoken, "picpay")
    second = row(app, oid)["gateway_id"]
    assert second != first
    fake.pc_charges[second]["chargeStatus"] = "PAID"
    body = {"type": "PAYMENT", "data": {"merchantChargeId": second}}
    assert visitor.post("/webhooks/pagamento/picpay", json=body).status_code == 401
    assert visitor.post("/webhooks/pagamento/picpay", json=body, headers={"Authorization": "pc-token"}).status_code == 200
    assert row(app, oid)["status"] == "paid"


def test_switch_after_paying_elsewhere_settles_without_refund(app, client, fake):
    login(client)
    cid, token = new_customer(client)
    oid, ptoken = new_order(client, cid, token)
    visitor = app.test_client()
    choose(visitor, ptoken, "picpay")
    mcid = row(app, oid)["gateway_id"]
    fake.pc_charges[mcid]["chargeStatus"] = "PAID"         # paid, but the webhook has not arrived
    with app.test_request_context():                       # switching method checks the old charge first
        assert billing.choose(row(app, oid), "paypal") == "paid"
    assert row(app, oid)["status"] == "paid" and fake.pc_charges[mcid]["chargeStatus"] == "PAID"
    assert not fake.pp_orders                               # no PayPal order, no PicPay refund


def test_opening_the_page_settles_a_paid_charge(app, client, fake):
    login(client)
    cid, token = new_customer(client)
    oid, ptoken = new_order(client, cid, token)
    visitor = app.test_client()
    choose(visitor, ptoken, "picpay")
    fake.pc_charges[row(app, oid)["gateway_id"]]["chargeStatus"] = "PAID"
    assert "Pagamento confirmado" in visitor.get(f"/pagar/{ptoken}").get_data(as_text=True)


def test_picpay_needs_document_and_email(app, client):
    login(client)
    cid, token = new_customer(client, email="")
    oid, ptoken = new_order(client, cid, token)
    html = choose(app.test_client(), ptoken, "picpay").get_data(as_text=True)
    assert "Tente outra" in html and row(app, oid)["gateway"] == ""


def test_admin_manual_payment_cancel_and_pages(app, client):
    login(client)
    cid, token = new_customer(client)
    oid, ptoken = new_order(client, cid, token)
    client.post(f"/orders/{oid}/paid", data={"csrf": token})
    assert row(app, oid)["status"] == "paid" and len(row(app, oid)["serials"].split()) == 2
    oid2, ptoken2 = new_order(client, cid, token)
    client.post(f"/orders/{oid2}/cancel", data={"csrf": token})
    assert row(app, oid2)["status"] == "canceled"
    assert "não está mais aberta" in app.test_client().get(f"/pagar/{ptoken2}").get_data(as_text=True)
    assert client.post(f"/customers/{cid}/orders", data={"kind": "renew", "amount": "10", "csrf": token}).status_code == 302
    with app.app_context():
        assert db.get().execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2     # renewal without licenses refused
    for page in ("/orders", f"/orders/{oid}", f"/customers/{cid}", "/events"):
        assert client.get(page).status_code == 200, page
    assert client.post("/orders/check", data={"csrf": token}).status_code == 302
    assert app.test_client().get("/pagar/nao-existe").status_code == 404
    assert app.test_client().get("/orders").status_code == 302                       # admin only


def test_pay_public_url_overrides_only_the_payment_links(app, client, fake):
    app.config["PAY_PUBLIC_URL"] = "https://licencas.exemplo.duckdns.org/"
    login(client)
    cid, token = new_customer(client)
    oid, ptoken = new_order(client, cid, token)
    assert f"https://licencas.exemplo.duckdns.org/pagar/{ptoken}" in client.get(f"/orders/{oid}").get_data(as_text=True)
    choose(app.test_client(), ptoken, "paypal")
    ctx = next(iter(fake.pp_orders.values()))["return"]["paypal"]["experience_context"]
    assert ctx["return_url"] == f"https://licencas.exemplo.duckdns.org/pagar/{ptoken}/paypal"
    assert app.config["PUBLIC_URL"] == "https://licencas.test"
