"""Single $49 audit: inline-price checkout, server-side order record, webhook,
admin orders page, paywall states."""
import hashlib
import hmac
import json
import pathlib
import sqlite3
import sys
import time
from unittest.mock import patch

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app as appmod  # noqa: E402

SID = "aaaaaaaaaaaa"
FINAL = "bbbbbbbbbbbb"
WHSEC = "whsec_test_secret"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "SCANS_DIR", tmp_path)
    monkeypatch.setattr(appmod, "_STORE_PATH", tmp_path / "store.db")
    appmod._init_store()
    appmod.app.config["TESTING"] = True
    monkeypatch.setattr(appmod, "_browser_available", lambda: True)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WHSEC)
    monkeypatch.delenv("DEV_MODE", raising=False)

    def fetch_must_not_run(*a, **k):
        raise AssertionError("a paid scan started when it should not")
    monkeypatch.setattr(appmod.fetchmod, "fetch", fetch_must_not_run)
    _write(tmp_path, SID, {"target": "https://shop.example/p"})
    return tmp_path


def _write(d, scan_id, meta, **extra):
    (d / f"{scan_id}.json").write_text(json.dumps({"scan_id": scan_id, "meta": meta, **extra}))


def _rows(env):
    conn = sqlite3.connect(str(env / "store.db"))
    try:
        return conn.execute("SELECT scan_id, stripe_session_id, buyer_email, amount_cents "
                            "FROM single_purchases").fetchall()
    finally:
        conn.close()


def _signed(payload: str) -> str:
    t = int(time.time())
    sig = hmac.new(WHSEC.encode(), f"{t}.{payload}".encode(), hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def _single_event(scan_id=SID, cs_id="cs_single_1", status="paid"):
    return json.dumps({
        "id": "evt_1", "object": "event", "type": "checkout.session.completed",
        "data": {"object": {"id": cs_id, "object": "checkout.session",
                            "payment_status": status, "amount_total": 4900,
                            "customer_details": {"email": "buyer@shop.example"},
                            "metadata": {"scan_id": scan_id, "kind": "single"}}},
    })


def _post_webhook(client, payload):
    return client.post("/stripe/webhook", data=payload,
                       headers={"Stripe-Signature": _signed(payload)})


class _Meta(dict):
    def to_dict(self):
        return dict(self)


class _Details:
    email = "buyer@shop.example"


class _CS:
    def __init__(self, scan_id=SID, status="paid"):
        self.payment_status = status
        self.metadata = _Meta(scan_id=scan_id, kind="single")
        self.customer_details = _Details()
        self.amount_total = 4900


class _Created:
    url = "https://checkout.stripe.example/pay"


# ---- checkout ----------------------------------------------------------------

def test_checkout_uses_inline_price(env):
    with patch("stripe.checkout.Session.create", return_value=_Created()) as create:
        r = appmod.app.test_client().post(f"/checkout/{SID}")
    assert r.status_code == 303
    kwargs = create.call_args.kwargs
    item = kwargs["line_items"][0]
    assert "price" not in item
    assert item["price_data"]["unit_amount"] == 4900
    assert item["price_data"]["currency"] == "usd"
    assert kwargs["metadata"] == {"scan_id": SID, "kind": "single"}


def test_checkout_refused_when_already_fulfilled(env):
    _write(env, SID, {"target": "https://shop.example/p", "final_scan_id": FINAL})
    _write(env, FINAL, {"target": "https://shop.example/p", "paid": True})
    with patch("stripe.checkout.Session.create", return_value=_Created()) as create:
        r = appmod.app.test_client().post(f"/checkout/{SID}")
    assert r.status_code == 409
    assert FINAL not in r.get_data(as_text=True)
    assert FINAL not in (r.headers.get("Location") or "")
    create.assert_not_called()


def test_checkout_refused_when_order_exists(env):
    appmod._record_single_purchase(SID, "cs_prev", "x@y.z", 4900)
    with patch("stripe.checkout.Session.create", return_value=_Created()) as create:
        r = appmod.app.test_client().post(f"/checkout/{SID}")
    assert r.status_code == 409
    create.assert_not_called()


def test_checkout_503_when_stripe_unset(env, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    r = appmod.app.test_client().post(f"/checkout/{SID}")
    assert r.status_code == 503


def test_checkout_503_when_browser_down(env, monkeypatch):
    monkeypatch.setattr(appmod, "_browser_available", lambda: False)
    r = appmod.app.test_client().post(f"/checkout/{SID}")
    assert r.status_code == 503


def test_unavailable_reason_states(env, monkeypatch):
    assert appmod._single_unavailable_reason() is None
    monkeypatch.setattr(appmod, "_browser_available", lambda: False)
    assert appmod._single_unavailable_reason() == "unavailable"
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    assert appmod._single_unavailable_reason() == "coming_soon"


# ---- recording the order -----------------------------------------------------

def test_redirect_then_webhook_one_row(env):
    client = appmod.app.test_client()
    with patch("stripe.checkout.Session.retrieve", return_value=_CS()):
        r = client.get(f"/payment-success/{SID}?session_id=cs_single_1")
    assert r.status_code == 302 and f"/processing/{SID}" in r.headers["Location"]
    _post_webhook(client, _single_event())
    assert _rows(env) == [(SID, "cs_single_1", "buyer@shop.example", 4900)]


def test_webhook_then_redirect_one_row(env):
    client = appmod.app.test_client()
    assert _post_webhook(client, _single_event()).status_code == 200
    with patch("stripe.checkout.Session.retrieve", return_value=_CS()):
        client.get(f"/payment-success/{SID}?session_id=cs_single_1")
    assert len(_rows(env)) == 1
    assert client.get(f"/processing/{SID}").status_code == 200


def test_webhook_alone_records_but_does_not_unlock(env):
    _post_webhook(appmod.app.test_client(), _single_event())
    assert len(_rows(env)) == 1
    stranger = appmod.app.test_client()
    assert stranger.get(f"/processing/{SID}").status_code == 403
    assert stranger.get(f"/paid-scan-stream/{SID}").status_code == 403


def test_webhook_ignores_unpaid_single(env):
    _post_webhook(appmod.app.test_client(), _single_event(status="unpaid"))
    assert _rows(env) == []


def test_webhook_ignores_unknown_scan(env):
    _post_webhook(appmod.app.test_client(), _single_event(scan_id="cccccccccccc"))
    assert _rows(env) == []


# ---- admin orders page -------------------------------------------------------

def _admin(client, monkeypatch, token="admin-tok"):
    monkeypatch.setenv("ADMIN_TOKEN", token)
    with client.session_transaction() as s:
        s["admin_token_hash"] = hashlib.sha256(token.encode()).hexdigest()
        s["csrf_token"] = "test-csrf"
    return client


def test_orders_page_hidden_without_admin(env, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "admin-tok")
    c = appmod.app.test_client()
    assert c.get("/admin/orders").status_code == 404
    assert c.post(f"/admin/orders/{SID}/start", data={"csrf_token": "x"}).status_code == 404


def test_orders_page_hidden_when_token_unset(env, monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    assert appmod.app.test_client().get("/admin/orders").status_code == 404


def test_orders_page_lists_single_order(env, monkeypatch):
    appmod._record_single_purchase(SID, "cs_1", "buyer@shop.example", 4900)
    c = _admin(appmod.app.test_client(), monkeypatch)
    r = c.get("/admin/orders")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "no-store"
    assert "buyer@shop.example" in html and "https://shop.example/p" in html
    assert f'action="/admin/orders/{SID}/start"' in html


def test_orders_page_links_fulfilled_order(env, monkeypatch):
    _write(env, SID, {"target": "https://shop.example/p", "final_scan_id": FINAL})
    _write(env, FINAL, {"target": "https://shop.example/p", "paid": True})
    appmod._record_single_purchase(SID, "cs_1", "buyer@shop.example", 4900)
    html = _admin(appmod.app.test_client(), monkeypatch).get("/admin/orders").get_data(as_text=True)
    assert f'href="/results/{FINAL}"' in html
    assert f'action="/admin/orders/{SID}/start"' not in html


def test_orders_page_lists_pack_purchase(env, monkeypatch):
    conn = sqlite3.connect(str(env / "store.db"))
    conn.execute("INSERT INTO agencies (name, email, password_hash, api_key, credits, created_at) "
                 "VALUES ('A', 'owner@store.example', 'h', 'k', 0, 0)")
    conn.commit()
    conn.close()
    appmod._fulfill_credit_purchase(1, "pages_5", "cs_pack")
    html = _admin(appmod.app.test_client(), monkeypatch).get("/admin/orders").get_data(as_text=True)
    assert "owner@store.example" in html and "5 pages" in html


def test_start_unknown_order_404(env, monkeypatch):
    c = _admin(appmod.app.test_client(), monkeypatch)
    assert c.post(f"/admin/orders/{SID}/start", data={"csrf_token": "test-csrf"}).status_code == 404


def test_start_requires_csrf(env, monkeypatch):
    appmod._record_single_purchase(SID, "cs_1", "buyer@shop.example", 4900)
    c = _admin(appmod.app.test_client(), monkeypatch)
    assert c.post(f"/admin/orders/{SID}/start", data={"csrf_token": "wrong"}).status_code == 400


def test_start_order_unlocks_processing_for_admin(env, monkeypatch):
    appmod._record_single_purchase(SID, "cs_1", "buyer@shop.example", 4900)
    c = _admin(appmod.app.test_client(), monkeypatch)
    r = c.post(f"/admin/orders/{SID}/start", data={"csrf_token": "test-csrf"})
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/processing/{SID}")
    assert c.get(f"/processing/{SID}").status_code == 200


# ---- results paywall ----------------------------------------------------------

def _paywall(env, meta_extra=None):
    meta = {"target": "https://shop.example/p", "tier": "free", **(meta_extra or {})}
    _write(env, SID, meta, results=[], headline="h", readiness_score=50)
    html = appmod.app.test_client().get(f"/results/{SID}").get_data(as_text=True)
    i = html.index('id="paywall"')
    return html[i:i + 8000]


def test_paywall_offers_single_audit(env):
    pw = _paywall(env)
    assert f'action="/checkout/{SID}"' in pw
    assert "Full audit of this page — $49" in pw
    assert "5 pages $149" in pw and "10 pages $249" in pw


def test_paywall_coming_soon_without_stripe(env, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    pw = _paywall(env)
    assert "Coming soon" in pw and "/checkout/" not in pw


def test_paywall_unavailable_when_browser_down(env, monkeypatch):
    monkeypatch.setattr(appmod, "_browser_available", lambda: False)
    pw = _paywall(env)
    assert "Temporarily unavailable" in pw and "/checkout/" not in pw


def test_paywall_after_purchase_has_no_buy_button(env):
    appmod._record_single_purchase(SID, "cs_1", "b@x.y", 4900)
    pw = _paywall(env)
    assert "/checkout/" not in pw
    assert "already bought" in pw


# ---- final review fixes ---------------------------------------------------------

def test_bought_paywall_links_payer_to_report(env):
    appmod._record_single_purchase(SID, "cs_1", "b@x.y", 4900)
    _write(env, SID, {"target": "https://shop.example/p", "tier": "free"},
           results=[], headline="h", readiness_score=50)
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s[f"paid_verified_{SID}"] = True
    html = c.get(f"/results/{SID}").get_data(as_text=True)
    pw = html[html.index('id="paywall"'):]
    assert f'href="/processing/{SID}"' in pw
    assert "run a new free scan" not in pw.lower()


def test_bought_paywall_without_cookie_points_to_email(env):
    appmod._record_single_purchase(SID, "cs_1", "b@x.y", 4900)
    pw = _paywall(env)
    assert "sergeigodev@gmail.com" in pw
    assert "/processing/" not in pw
    assert "run a new free scan" not in pw.lower()


def test_admin_start_resets_exhausted_run_count(env, monkeypatch):
    appmod._record_single_purchase(SID, "cs_1", "b@x.y", 4900)
    for _ in range(appmod.MAX_PAID_RUNS):
        appmod._claim_paid_run(SID)
    c = _admin(appmod.app.test_client(), monkeypatch)
    c.post(f"/admin/orders/{SID}/start", data={"csrf_token": "test-csrf"})
    claimed, runs = appmod._claim_paid_run(SID)
    assert claimed and runs == 1


def test_admin_start_asks_before_restarting_attempted_order(env, monkeypatch):
    appmod._record_single_purchase(SID, "cs_1", "b@x.y", 4900)
    appmod._claim_paid_run(SID)
    html = _admin(appmod.app.test_client(), monkeypatch).get("/admin/orders").get_data(as_text=True)
    assert "may still be running" in html and "confirm(" in html


def test_account_scan_is_not_white_labelled(env):
    conn = sqlite3.connect(str(env / "store.db"))
    conn.execute("INSERT INTO agencies (name, email, password_hash, api_key, credits, created_at) "
                 "VALUES ('Jane Smith', 'j@x.y', 'h', 'k', 3, 0)")
    conn.commit()
    conn.close()
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s["agency_id"] = 1
    c.post("/account/scan", data={"url": "https://shop.example/products/x"})
    stubs = [json.loads(p.read_text()) for p in env.glob("*.json") if p.stem != SID]
    assert len(stubs) == 1
    assert stubs[0]["meta"].get("agency_id") == 1
    assert "agency_name" not in stubs[0]["meta"]
