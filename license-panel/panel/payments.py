"""Payment gateways the customer can choose from: Pix (static BR Code to the
company's key, confirmed by hand), Mercado Pago, PayPal and PicPay.

Only the standard library is used, like github.py. A gateway's notification is
never trusted on its own: the status, the amount and the order always come from
a call to that gateway's API.
"""

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

from flask import current_app


class PaymentError(Exception):
    pass


@dataclass
class Charge:
    gateway_id: str = ""
    code: str = ""        # Pix copia e cola, or the PicPay QR code content
    qr: str = ""          # PNG in base64, when the gateway returns one
    link: str = ""        # the gateway's checkout page


# Tests replace this with a callable (method, url, headers, body) -> (status, bytes).
TRANSPORT = None


def http(label, method, url, *, json_body=None, form=None, headers=None, basic=None, ok404=False) -> dict:
    hdrs = {"User-Agent": "license-panel", "Accept": "application/json", **(headers or {})}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        hdrs["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    if basic:
        hdrs["Authorization"] = "Basic " + base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
    if TRANSPORT is not None:
        status, raw = TRANSPORT(method, url, hdrs, data)
    else:
        req = urllib.request.Request(url, method=method, data=data, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except urllib.error.URLError as exc:
            raise PaymentError(f"{label}: sem comunicação ({exc.reason})") from exc
    if ok404 and status == 404:
        return {}
    if status >= 400:
        raise PaymentError(f"{label} HTTP {status}: {raw[:300].decode(errors='replace')}")
    try:
        return json.loads(raw) if raw else {}
    except ValueError as exc:
        raise PaymentError(f"{label}: resposta inválida") from exc


def cents(value) -> int:
    try:
        return round(float(value) * 100)
    except (TypeError, ValueError):
        return -1


def ref(order_id: int) -> str:
    """The reference sent to the gateways, e.g. BS-12. The prefix keeps a test
    panel sharing the same gateway account from settling this panel's orders."""
    prefix = "".join(c for c in current_app.config["PAY_REF_PREFIX"] if c.isalnum()) or "BS"
    return f"{prefix}-{order_id}"


def order_from_ref(value) -> int | None:
    parts = str(value or "").split("-")
    if len(parts) < 2 or parts[0] != ref(0).split("-")[0] or not parts[1].isdigit():
        return None
    return int(parts[1])


def _cfg(name):
    return current_app.config.get(name, "")


# --- Pix (BR Code) ------------------------------------------------------------

def _field(fid, value):
    return f"{fid}{len(value):02d}{value}"


def _clean(text, size):
    t = unicodedata.normalize("NFD", text or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return "".join(c for c in t if c.isalnum() or c in " .-/").upper()[:size].strip() or "NA"


def crc16(payload: str) -> str:
    crc = 0xFFFF
    for b in payload.encode():
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return f"{crc:04X}"


def pix_code(key, name, city, amount_cents, txid) -> str:
    account = _field("00", "br.gov.bcb.pix") + _field("01", key.strip())
    if len(account) > 99:
        raise PaymentError("Chave Pix longa demais")
    txid = "".join(c for c in txid if c.isalnum())[:25] or "***"
    payload = (
        _field("00", "01") + _field("26", account) + _field("52", "0000") + _field("53", "986")
        + _field("54", f"{amount_cents / 100:.2f}") + _field("58", "BR") + _field("59", _clean(name, 25))
        + _field("60", _clean(city, 15)) + _field("62", _field("05", txid)) + "6304"
    )
    return payload + crc16(payload)


class Manual:
    name, label, reusable = "manual", "Pix", True

    @staticmethod
    def configured():
        return bool(_cfg("PIX_KEY"))

    def create(self, order, customer, base_url):
        code = pix_code(_cfg("PIX_KEY"), _cfg("PIX_NAME") or "BOA SAFRA", _cfg("PIX_CITY") or "SAO PAULO",
                        order["amount_cents"], ref(order["id"]).replace("-", ""))
        return Charge(code=code)

    def status(self, order):
        return None                       # the administrator confirms by hand

    def cancel(self, order):
        return None


# --- Mercado Pago (Checkout Pro) --------------------------------------------------

class MercadoPago:
    name, label, reusable = "mercadopago", "Mercado Pago", True
    BASE = "https://api.mercadopago.com"

    @staticmethod
    def configured():
        return bool(_cfg("MERCADOPAGO_ACCESS_TOKEN"))

    def _req(self, method, path, **kw):
        headers = {"Authorization": f"Bearer {_cfg('MERCADOPAGO_ACCESS_TOKEN')}", **kw.pop("headers", {})}
        return http("Mercado Pago", method, self.BASE + path, headers=headers, **kw)

    def create(self, order, customer, base_url):
        back = f"{base_url}/pagar/{order['token']}"
        body = {
            "items": [{"id": ref(order["id"]), "title": order["description"][:250], "quantity": 1,
                       "currency_id": "BRL", "unit_price": round(order["amount_cents"] / 100, 2)}],
            "external_reference": ref(order["id"]),
            "notification_url": f"{base_url}/webhooks/pagamento/mercadopago",
            "back_urls": {"success": back, "pending": back, "failure": back},
            "expires": True,
            "expiration_date_to": _iso(order["due_at"]),
        }
        if base_url.startswith("https://"):
            body["auto_return"] = "approved"
        if customer["email"]:
            body["payer"] = {"email": customer["email"]}
        p = self._req("POST", "/checkout/preferences", json_body=body,
                      headers={"X-Idempotency-Key": f"{ref(order['id'])}-{order['token'][:12]}"})
        if not p.get("id") or not p.get("init_point"):
            raise PaymentError("Mercado Pago: preferência sem link")
        return Charge(gateway_id=p["id"], link=p["init_point"])

    def payment(self, payment_id):
        return self._req("GET", f"/v1/payments/{payment_id}")

    @staticmethod
    def paid(p):
        oid = order_from_ref(p.get("external_reference"))
        if p.get("status") != "approved" or p.get("currency_id", "BRL") != "BRL" or not oid:
            return None
        return oid, cents(p.get("transaction_amount"))

    def status(self, order):
        q = urllib.parse.urlencode({"external_reference": ref(order["id"]), "sort": "date_created",
                                    "criteria": "desc"})
        for p in self._req("GET", f"/v1/payments/search?{q}").get("results") or []:
            ok = self.paid(p)
            if ok and ok[0] == order["id"] and ok[1] >= order["amount_cents"]:
                return "paid"
        return "pending"

    def cancel(self, order):
        if order["gateway_id"]:
            self._req("PUT", f"/checkout/preferences/{order['gateway_id']}",
                      json_body={"expires": True, "expiration_date_to": _iso(int(time.time()))})


def _iso(ts) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+00:00")


def mercadopago_signature_ok(header, request_id, data_id) -> bool:
    """x-signature "ts=...,v1=...": HMAC-SHA256 of "id:<data.id>;request-id:<x-request-id>;ts:<ts>;"."""
    secret = _cfg("MERCADOPAGO_WEBHOOK_SECRET")
    parts = dict(p.strip().split("=", 1) for p in (header or "").split(",") if "=" in p)
    ts, v1 = parts.get("ts", ""), parts.get("v1", "")
    if not secret or not ts or not v1:
        return False
    manifest = (f"id:{data_id.lower()};" if data_id else "") + (f"request-id:{request_id};" if request_id else "")
    manifest += f"ts:{ts};"
    return hmac.compare_digest(hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest(), v1)


# --- OAuth tokens (PayPal, PicPay) -------------------------------------------------

_tokens: dict[str, tuple[str, float]] = {}
_lock = threading.Lock()


def _cached_token(key, fetch) -> str:
    with _lock:
        tok, until = _tokens.get(key, ("", 0.0))
        if tok and until > time.time() + 30:
            return tok
        d = fetch()
        if not d.get("access_token"):
            raise PaymentError("autenticação sem token")
        _tokens[key] = (d["access_token"], time.time() + int(d.get("expires_in") or 300))
        return d["access_token"]


# --- PayPal (Orders v2) ------------------------------------------------------------

class PayPal:
    name, label, reusable = "paypal", "PayPal", False

    @staticmethod
    def configured():
        return bool(_cfg("PAYPAL_CLIENT_ID") and _cfg("PAYPAL_CLIENT_SECRET"))

    @staticmethod
    def base():
        return "https://api-m.paypal.com" if _cfg("PAYPAL_ENV") == "producao" else "https://api-m.sandbox.paypal.com"

    def _req(self, method, path, **kw):
        cid, secret = _cfg("PAYPAL_CLIENT_ID"), _cfg("PAYPAL_CLIENT_SECRET")
        tok = _cached_token(f"paypal|{self.base()}|{cid}", lambda: http(
            "PayPal", "POST", self.base() + "/v1/oauth2/token", form={"grant_type": "client_credentials"},
            basic=(cid, secret)))
        headers = {"Authorization": f"Bearer {tok}", **kw.pop("headers", {})}
        return http("PayPal", method, self.base() + path, headers=headers, **kw)

    def create(self, order, customer, base_url):
        r = ref(order["id"])
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": r, "custom_id": r, "invoice_id": f"{r}-{secrets.token_hex(4)}",
                "description": order["description"][:127],
                "amount": {"currency_code": "BRL", "value": f"{order['amount_cents'] / 100:.2f}"},
            }],
            "payment_source": {"paypal": {"experience_context": {
                "locale": "pt-BR", "user_action": "PAY_NOW", "shipping_preference": "NO_SHIPPING",
                "return_url": f"{base_url}/pagar/{order['token']}/paypal",
                "cancel_url": f"{base_url}/pagar/{order['token']}",
            }}},
        }
        o = self._req("POST", "/v2/checkout/orders", json_body=body,
                      headers={"PayPal-Request-Id": f"{r}-{secrets.token_hex(8)}"})
        link = next((x.get("href") for x in o.get("links") or [] if x.get("rel") in ("payer-action", "approve")), "")
        if not o.get("id") or not link:
            raise PaymentError("PayPal: pedido sem link de aprovação")
        return Charge(gateway_id=o["id"], link=link)

    def complete(self, paypal_order_id) -> dict:
        """Reads the PayPal order and captures it once the buyer approved."""
        o = self._req("GET", f"/v2/checkout/orders/{paypal_order_id}")
        if o.get("status") == "APPROVED":
            try:
                o = self._req("POST", f"/v2/checkout/orders/{paypal_order_id}/capture", json_body={},
                              headers={"PayPal-Request-Id": f"capture-{paypal_order_id}"})
            except PaymentError:
                o = self._req("GET", f"/v2/checkout/orders/{paypal_order_id}")   # captured by the other path
        return o

    @staticmethod
    def paid(o):
        if o.get("status") != "COMPLETED":
            return None
        unit = (o.get("purchase_units") or [{}])[0]
        oid = order_from_ref(unit.get("custom_id") or unit.get("reference_id"))
        caps = [c for c in (unit.get("payments") or {}).get("captures") or []
                if c.get("status") == "COMPLETED" and (c.get("amount") or {}).get("currency_code") == "BRL"]
        if not oid or not caps:
            return None
        return oid, sum(cents(c["amount"].get("value")) for c in caps)

    def status(self, order):
        if not order["gateway_id"]:
            return None
        ok = self.paid(self.complete(order["gateway_id"]))
        return "paid" if ok and ok[0] == order["id"] and ok[1] >= order["amount_cents"] else "pending"

    def cancel(self, order):
        return None                       # an uncaptured order just expires

    def signature_ok(self, headers, event) -> bool:
        webhook_id = _cfg("PAYPAL_WEBHOOK_ID")
        if not webhook_id:
            return False
        h = {k.lower(): v for k, v in headers.items()}
        d = self._req("POST", "/v1/notifications/verify-webhook-signature", json_body={
            "auth_algo": h.get("paypal-auth-algo", ""), "cert_url": h.get("paypal-cert-url", ""),
            "transmission_id": h.get("paypal-transmission-id", ""),
            "transmission_sig": h.get("paypal-transmission-sig", ""),
            "transmission_time": h.get("paypal-transmission-time", ""),
            "webhook_id": webhook_id, "webhook_event": event})
        return d.get("verification_status") == "SUCCESS"


def paypal_order_of(event) -> str | None:
    r = event.get("resource") or {}
    kind = event.get("event_type", "")
    if kind.startswith("CHECKOUT.ORDER."):
        return r.get("id")
    if kind.startswith("PAYMENT.CAPTURE."):
        return ((r.get("supplementary_data") or {}).get("related_ids") or {}).get("order_id")
    return None


# --- PicPay (Checkout, wallet QR code) ----------------------------------------------

class PicPay:
    name, label, reusable = "picpay", "PicPay", False
    HOSTS = {"producao": "https://ecommerce-api.svcp.picpay.com", "sandbox": "https://ecommerce-api.svcp.ppay.me"}

    @staticmethod
    def configured():
        return bool(_cfg("PICPAY_CLIENT_ID") and _cfg("PICPAY_CLIENT_SECRET"))

    def base(self):
        return self.HOSTS["producao" if _cfg("PICPAY_ENV") == "producao" else "sandbox"]

    def _req(self, method, path, **kw):
        cid, secret = _cfg("PICPAY_CLIENT_ID"), _cfg("PICPAY_CLIENT_SECRET")
        tok = _cached_token(f"picpay|{self.base()}|{cid}", lambda: http(
            "PicPay", "POST", self.base() + "/oauth2/token",
            json_body={"grant_type": "client_credentials", "client_id": cid, "client_secret": secret}))
        return http("PicPay", method, self.base() + path, headers={"Authorization": f"Bearer {tok}"}, **kw)

    def create(self, order, customer, base_url):
        doc = "".join(c for c in customer["document"] or "" if c.isdigit())
        if len(doc) not in (11, 14) or not customer["email"]:
            raise PaymentError("PicPay exige CPF/CNPJ e e-mail do cliente")
        mcid = f"{ref(order['id'])}-{secrets.token_hex(4)}"
        c = self._req("POST", "/charge/wallet", json_body={
            "paymentSource": "GATEWAY",
            "merchantChargeId": mcid,
            "customer": {"name": customer["name"][:255], "email": customer["email"],
                         "documentType": "CPF" if len(doc) == 11 else "CNPJ", "document": doc},
            "expiration": max(5, int(_cfg("PICPAY_EXPIRY_MIN") or 60)) * 60,
            "transactions": [{"paymentType": "WALLET", "amount": order["amount_cents"]}],
        })
        wallet = next((t.get("wallet") or {} for t in c.get("transactions") or [] if t.get("wallet")), {})
        if not wallet.get("qrCode"):
            raise PaymentError("PicPay: cobrança sem QR Code")
        return Charge(gateway_id=c.get("merchantChargeId") or mcid, code=wallet["qrCode"],
                      qr=(wallet.get("qrCodeBase64") or "").split("base64,", 1)[-1])

    def charge(self, mcid):
        return self._req("GET", f"/charge/{mcid}")

    @staticmethod
    def paid(c):
        oid = order_from_ref(c.get("merchantChargeId"))
        if c.get("chargeStatus") != "PAID" or not oid:
            return None
        return oid, int(c.get("amount") or 0) - int(c.get("refundedAmount") or 0)

    def status(self, order):
        if not order["gateway_id"]:
            return None
        ok = self.paid(self.charge(order["gateway_id"]))
        return "paid" if ok and ok[0] == order["id"] and ok[1] >= order["amount_cents"] else "pending"

    def cancel(self, order):
        # The cancellation endpoint also refunds paid charges: only an unpaid QR is cancelled.
        if order["gateway_id"] and self.charge(order["gateway_id"]).get("chargeStatus") == "PRE_AUTHORIZED":
            self._req("POST", f"/charge/{order['gateway_id']}/refund", json_body={"amount": order["amount_cents"]})


GATEWAYS = {g.name: g for g in (Manual, MercadoPago, PayPal, PicPay)}


def get(name):
    cls = GATEWAYS.get(name)
    if cls is None or not cls.configured():
        raise PaymentError(f"Forma de pagamento indisponível: {name}")
    return cls()


def enabled() -> list:
    """The methods offered to the customer: PAY_METHODS, only those with credentials."""
    names = [n.strip().lower() for n in (_cfg("PAY_METHODS") or "manual").split(",") if n.strip()]
    return [GATEWAYS[n] for n in dict.fromkeys(names) if n in GATEWAYS and GATEWAYS[n].configured()]
