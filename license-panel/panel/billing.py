"""Charges: the administrator bills a customer for new serials or for renewing
some of their licenses and sends the payment link. The customer opens it,
chooses how to pay, and once the payment is confirmed the serials are issued
(or the licenses renewed) and shown on that same page.
"""

import logging
import secrets

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db, fx, i18n, licensing, payments
from .api import RateLimiter, client_ip
from .web import actor, login_required

bp = Blueprint("billing", __name__)
hooks = Blueprint("webhooks", __name__, url_prefix="/webhooks/pagamento")
log = logging.getLogger(__name__)
choose_limiter = RateLimiter(limit=20, window=10 * 60)

STATUS_LABELS = {"pending": "Aguardando pagamento", "paid": "Paga", "canceled": "Cancelada"}


def _cents(text) -> int | None:
    v = (text or "").strip().replace("R$", "").replace(" ", "")
    v = v.replace(".", "").replace(",", ".") if "," in v else v
    try:
        c = round(float(v) * 100)
    except ValueError:
        return None
    return c if c > 0 else None


def default_description(kind, quantity, days, lang=i18n.DEFAULT) -> str:
    if kind == "new":
        return i18n.translate("{n} licença(s) de acesso remoto, {dias} dias", lang, n=quantity, dias=days)
    return i18n.translate("Renovação de {n} licença(s) de acesso remoto por {dias} dias", lang, n=quantity, dias=days)


def _base_url() -> str:
    """Where customers and gateways reach the payment pages. PAY_PUBLIC_URL lets a
    LAN-only panel publish just those pages without changing PANEL_PUBLIC_URL,
    which the clients and the brand builds use."""
    cfg = current_app.config
    return (cfg.get("PAY_PUBLIC_URL") or cfg["PUBLIC_URL"] or request.url_root).rstrip("/")


def _order(oid=None, token=None):
    conn = db.get()
    if token is not None:
        row = conn.execute("SELECT * FROM orders WHERE token = ?", (token,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
    if row is None:
        abort(404)
    return row


def _customer(cid):
    row = db.get().execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
    if row is None:
        abort(404)
    return row


# --- settling -----------------------------------------------------------------

def fulfil(order_id, via, paid_cents=None) -> bool:
    """Marks the order paid exactly once and delivers it: new serials, or
    the renewal of the chosen licenses."""
    conn = db.get()
    o = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if o is None or o["status"] == "paid":
        return False
    if paid_cents is not None and paid_cents < o["amount_cents"]:
        log.warning("%s: pagamento menor que a cobrança #%s, ignorado", via, order_id)
        return False
    if o["status"] == "canceled":
        db.log_event("order_paid_canceled", f"#{order_id} {via}", actor=via)
        conn.commit()
        return False
    now = db.now()
    done = conn.execute("UPDATE orders SET status = 'paid', paid_at = ?, paid_via = ? WHERE id = ? AND status = 'pending'",
                        (now, via, order_id)).rowcount
    if not done:
        conn.rollback()
        return False
    note = f"cobrança #{order_id}"
    if o["kind"] == "new":
        serials = licensing.create_licenses(o["customer_id"], o["quantity"], o["validity_days"], False, note, via)
        conn.execute("UPDATE orders SET serials = ? WHERE id = ?", ("\n".join(serials), order_id))
    else:
        for lid in [int(x) for x in o["license_ids"].split(",") if x.isdigit()]:
            lic = conn.execute("SELECT * FROM licenses WHERE id = ? AND customer_id = ?",
                               (lid, o["customer_id"])).fetchone()
            if lic is None:
                continue
            if lic["activated_at"]:
                start = max(lic["expires_at"] or now, now)
                conn.execute("UPDATE licenses SET expires_at = ? WHERE id = ?",
                             (start + o["validity_days"] * licensing.DAY, lid))
            else:
                conn.execute("UPDATE licenses SET validity_days = validity_days + ? WHERE id = ?",
                             (o["validity_days"], lid))
            db.log_event("renew", f"+{o['validity_days']} dias ({note})", lid, actor=via)
    db.log_event("order_paid", f"#{order_id} · {via}", actor=via)
    conn.commit()
    return True


def check(order) -> bool:
    """Asks the order's gateway whether it was paid (backs up the webhooks)."""
    if order["status"] != "pending" or not order["gateway"] or not order["gateway_id"]:
        return False
    try:
        if payments.get(order["gateway"]).status(order) == "paid":
            return fulfil(order["id"], order["gateway"])
    except payments.PaymentError as exc:
        log.warning("cobrança #%s: não conferida em %s: %s", order["id"], order["gateway"], exc)
    return False


def choose(order, name) -> str:
    """Creates (or reuses) the charge at the gateway the customer chose."""
    if name not in [g.name for g in payments.enabled()]:
        raise payments.PaymentError("Forma de pagamento indisponível.")
    gw = payments.get(name)
    conn = db.get()
    if order["gateway"] == name and gw.reusable and (order["pay_link"] or order["pay_code"]):
        return "ok"
    if order["gateway"] and order["gateway_id"]:
        previous = payments.get(order["gateway"]) if order["gateway"] in payments.GATEWAYS else None
        try:
            if previous and previous.status(order) == "paid":
                fulfil(order["id"], previous.name)
                return "paid"
            if previous:
                previous.cancel(order)
        except payments.PaymentError as exc:
            log.warning("cobrança #%s: cobrança anterior em %s não conferida: %s", order["id"], order["gateway"], exc)
    customer = _customer(order["customer_id"])
    charge = gw.create(order, customer, _base_url())
    conn.execute("UPDATE orders SET gateway = ?, gateway_id = ?, pay_code = ?, pay_qr = ?, pay_link = ? WHERE id = ?",
                 (gw.name, charge.gateway_id, charge.code, charge.qr, charge.link, order["id"]))
    conn.commit()
    return "ok"


# --- administration ------------------------------------------------------------

@bp.post("/customers/<int:cid>/orders")
@login_required
def order_create(cid):
    customer = _customer(cid)
    f = request.form
    kind = "renew" if f.get("kind") == "renew" else "new"
    amount = _cents(f.get("amount"))
    try:
        days = max(1, min(3650, int(f.get("validity_days", "365") or 365)))
        quantity = max(1, min(500, int(f.get("count", "1") or 1)))
    except ValueError:
        days = quantity = 0
    ids = []
    if kind == "renew":
        wanted = {int(x) for x in f.getlist("license_ids") if x.isdigit()}
        ids = [r["id"] for r in db.get().execute("SELECT id FROM licenses WHERE customer_id = ?", (cid,))
               if r["id"] in wanted]
    if not amount or not days or (kind == "renew" and not ids):
        flash("Informe o valor, a validade e, na renovação, as licenças.", "error")
        return redirect(url_for("web.customer", cid=cid))
    description = (f.get("description", "").strip()[:200]
                   or default_description(kind, quantity if kind == "new" else len(ids), days))
    now = db.now()
    due_days = max(1, min(60, int(current_app.config["PAY_DUE_DAYS"] or 7)))
    cur = db.get().execute(
        "INSERT INTO orders (token, customer_id, kind, quantity, license_ids, validity_days, description,"
        " amount_cents, created_by, created_at, due_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (secrets.token_urlsafe(24), cid, kind, quantity if kind == "new" else len(ids), ",".join(map(str, ids)),
         days, description, amount, actor(), now, now + due_days * licensing.DAY),
    )
    db.log_event("order_created", f"#{cur.lastrowid} {customer['name']} · R$ {amount / 100:.2f}", actor=actor())
    db.get().commit()
    flash("Cobrança criada. Envie o link de pagamento ao cliente.", "ok")
    return redirect(url_for("billing.order", oid=cur.lastrowid))


@bp.get("/orders")
@login_required
def orders():
    rows = db.get().execute(
        "SELECT o.*, c.name AS customer FROM orders o JOIN customers c ON c.id = o.customer_id"
        " ORDER BY o.id DESC LIMIT 300"
    ).fetchall()
    return render_template("orders.html", orders=rows, STATUS=STATUS_LABELS,
                           methods=[g.label for g in payments.enabled()])


@bp.post("/orders/check")
@login_required
def orders_check():
    pending = db.get().execute("SELECT * FROM orders WHERE status = 'pending' AND gateway_id != ''").fetchall()
    settled = sum(1 for o in pending if check(o))
    flash(f"{settled} pagamento(s) confirmado(s) agora.", "ok")
    return redirect(url_for("billing.orders"))


@bp.get("/orders/<int:oid>")
@login_required
def order(oid):
    o = _order(oid)
    return render_template("order.html", o=o, customer=_customer(o["customer_id"]), STATUS=STATUS_LABELS,
                           pay_url=f"{_base_url()}/pagar/{o['token']}")


@bp.post("/orders/<int:oid>/<action>")
@login_required
def order_action(oid, action):
    o = _order(oid)
    if action == "paid":
        if fulfil(oid, f"manual ({actor()})"):
            flash("Cobrança marcada como paga e entregue.", "ok")
        else:
            flash("A cobrança não está aguardando pagamento.", "error")
    elif action == "cancel" and o["status"] == "pending":
        if o["gateway"] and o["gateway_id"]:
            try:
                payments.get(o["gateway"]).cancel(o)
            except payments.PaymentError as exc:
                log.warning("cobrança #%s: não cancelada em %s: %s", oid, o["gateway"], exc)
        db.get().execute("UPDATE orders SET status = 'canceled' WHERE id = ?", (oid,))
        db.log_event("order_canceled", f"#{oid}", actor=actor())
        db.get().commit()
        flash("Cobrança cancelada.", "ok")
    else:
        abort(404)
    return redirect(url_for("billing.order", oid=oid))


# --- the customer's page --------------------------------------------------------

@bp.get("/pagar/<token>")
def pay(token):
    o = _order(token=token)
    if o["status"] == "pending" and check(o):
        o = _order(token=token)
    lang = g.lang = i18n.choose()
    methods = payments.enabled()
    expired = o["status"] == "pending" and o["due_at"] < db.now()
    description = o["description"]
    if lang != i18n.DEFAULT and description == default_description(o["kind"], o["quantity"], o["validity_days"]):
        description = default_description(o["kind"], o["quantity"], o["validity_days"], lang)
    # Approximate value in the customer's currency, next to PayPal (display only: the order stays in BRL).
    paypal = (o["status"] == "pending" and not expired
              and (o["gateway"] == "paypal" or any(m.name == "paypal" for m in methods)))
    html = render_template("pay.html", o=o, customer=_customer(o["customer_id"]), STATUS=STATUS_LABELS,
                           methods=methods, expired=expired, lang=lang, description=description,
                           amount=fx.fmt(o["amount_cents"] / 100, "BRL", lang),
                           paypal_estimate=fx.paypal_estimate(o["amount_cents"], lang) if paypal else None)
    return i18n.remember(make_response(html))


@bp.post("/pagar/<token>")
def pay_choose(token):
    o = _order(token=token)
    if o["status"] != "pending" or o["due_at"] < db.now():
        flash("Esta cobrança não está mais aberta.", "error")
    elif not choose_limiter.allow(client_ip()):
        flash("Muitas tentativas. Aguarde alguns minutos.", "error")
    else:
        try:
            if choose(o, request.form.get("method", "")) == "paid":
                flash("Esta cobrança já foi paga. Obrigado!", "ok")
        except payments.PaymentError as exc:
            log.warning("cobrança #%s: %s", o["id"], exc)
            flash("Não foi possível gerar o pagamento por esta forma agora. Tente outra.", "error")
    return redirect(url_for("billing.pay", token=token))


@bp.get("/pagar/<token>/paypal")
def pay_paypal_return(token):
    """PayPal sends the buyer back here with ?token=<PayPal order>: capture it now."""
    o = _order(token=token)
    pp_order = request.args.get("token", "")
    if o["gateway"] == "paypal" and pp_order == o["gateway_id"]:
        try:
            _settle_paypal(pp_order)
        except payments.PaymentError:
            pass                          # the webhook or the next visit settles it
    return redirect(url_for("billing.pay", token=token))


def _settle_paypal(pp_order):
    try:
        paid = payments.PayPal.paid(payments.get("paypal").complete(pp_order))
    except payments.PaymentError as exc:
        log.warning("paypal: pedido %s não concluído: %s", pp_order, exc)
        raise
    if paid:
        fulfil(paid[0], "paypal", paid[1])


# --- webhooks (no CSRF: see web.load_user_and_check_csrf) ----------------------

@hooks.post("/mercadopago")
def webhook_mercadopago():
    body = request.get_json(silent=True) or {}
    data_id = str(request.args.get("data.id") or (body.get("data") or {}).get("id") or request.args.get("id") or "")
    kind = request.args.get("type") or request.args.get("topic") or body.get("type") or ""
    if current_app.config["MERCADOPAGO_WEBHOOK_SECRET"] and not payments.mercadopago_signature_ok(
            request.headers.get("x-signature", ""), request.headers.get("x-request-id", ""), data_id):
        return jsonify(error="unauthorized"), 401
    if kind != "payment" or not data_id.isdigit() or not payments.MercadoPago.configured():
        return jsonify(ok=True)
    try:
        paid = payments.MercadoPago.paid(payments.get("mercadopago").payment(data_id))
    except payments.PaymentError as exc:
        log.warning("mercadopago: pagamento %s não conferido: %s", data_id, exc)
        return jsonify(error="retry"), 503
    if paid:
        fulfil(paid[0], "mercadopago", paid[1])
    return jsonify(ok=True)


@hooks.post("/paypal")
def webhook_paypal():
    event = request.get_json(silent=True)
    if not isinstance(event, dict):
        return jsonify(error="expected a JSON object"), 400
    pp_order = payments.paypal_order_of(event)
    if not pp_order or not payments.PayPal.configured():
        return jsonify(ok=True)
    try:
        if current_app.config["PAYPAL_WEBHOOK_ID"] and not payments.get("paypal").signature_ok(request.headers, event):
            return jsonify(error="unauthorized"), 401
        _settle_paypal(pp_order)
    except payments.PaymentError:
        return jsonify(error="retry"), 503
    return jsonify(ok=True)


@hooks.post("/picpay")
def webhook_picpay():
    import hmac

    expected = current_app.config["PICPAY_WEBHOOK_TOKEN"]
    sent = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if expected and not hmac.compare_digest(sent, expected):
        return jsonify(error="unauthorized"), 401
    body = request.get_json(silent=True) or {}
    mcid = str((body.get("data") or {}).get("merchantChargeId") or body.get("merchantChargeId") or "")
    if not mcid or not mcid.replace("-", "").isalnum() or len(mcid) > 36 or not payments.PicPay.configured():
        return jsonify(ok=True)
    try:
        paid = payments.PicPay.paid(payments.get("picpay").charge(mcid))
    except payments.PaymentError as exc:
        log.warning("picpay: cobrança %s não conferida: %s", mcid, exc)
        return jsonify(error="retry"), 503
    if paid:
        fulfil(paid[0], "picpay", paid[1])
    return jsonify(ok=True)
