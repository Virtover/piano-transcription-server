"""Stripe: checkouts, subscriptions, refunds, webhooks, and the sync, against
a small Stripe in memory. Also on PostgreSQL with PIANO_TEST_POSTGRES_URL, as
tests/test_subscriptions.py."""

import hashlib
import hmac
import json
import os
import time
from uuid import uuid4

import pytest

from decimal import Decimal

from app import stripe_billing, stripe_prices
from app.api.routes.stripe import MAX_WEBHOOK_BYTES, webhooks
from app.billing import DELETED_USER_ID, Billing
from app.config import SubscriptionPlan
from app.online_check import check_stripe

DAY = 24 * 60 * 60
USER = {"Authorization": "Bearer valid"}
SECRET = "whsec_test"
POSTGRES_URL = os.environ.get("PIANO_TEST_POSTGRES_URL")


class FakeStripe:
    def __init__(self):
        self.prices = {
            "starter": self.price("starter", 1899), "big": self.price("big", 6149),
            "sub_pro": self.price("sub_pro", 4599, "month"), "sub_unlimited": self.price("sub_unlimited", 12299, "month"),
        }
        self.sessions, self.subscriptions, self.invoices, self.intents = {}, {}, {}, {}
        self.disputes, self.invoice_payments, self.schedules, self.events, self.portal = {}, {}, {}, [], []
        self.customers, self.keys, self.calls, self.down = {}, {}, [], False
        self.number = 0

    def price(self, key, amount, interval=None):
        return {"id": f"price_{key}", "lookup_key": key, "unit_amount": amount, "currency": "pln", "active": True,
                "product": f"prod_{key}", "recurring": {"interval": interval, "interval_count": 1} if interval else None}

    def new(self, prefix):
        self.number += 1
        return f"{prefix}{self.number:012d}"

    def __call__(self, method, path, params=None, idempotency_key=None, config=None):
        self.calls.append((method, path, params))
        if self.down:
            raise stripe_billing.StripeError("Stripe could not be reached")
        if idempotency_key in self.keys:
            return self.keys[idempotency_key]
        answer = self.answer(method, path.removeprefix("/v1/"), params or {})
        if idempotency_key:
            self.keys[idempotency_key] = answer
        return answer

    def found(self, kind, key):
        if key not in kind:
            raise stripe_billing.StripeError("Stripe answered HTTP 404", 404, "resource_missing")
        return kind[key]

    def answer(self, method, path, params):
        parts = path.split("/")
        if path == "prices":
            if method == "POST":
                made = {**params, "id": self.new("price_"), "active": True}
                made["currency_options"] = {**params["currency_options"], params["currency"]: {
                    "unit_amount": params["unit_amount"], "tax_behavior": params["tax_behavior"]}}
                self.prices[params["lookup_key"]] = made
                return made
            return {"data": [self.prices[key] for key in params.get("lookup_keys", []) if key in self.prices]}
        if parts[0] == "prices":
            return {"id": parts[1], "lookup_key": None}
        if path == "customers" and method == "POST":
            made = {"id": self.new("cus_"), **params}
            self.customers[made["id"]] = made
            return made
        if path == "checkout/sessions" and method == "POST":
            if params["customer"] not in self.customers:
                raise stripe_billing.StripeError("gone", 400, "resource_missing", "customer")
            made = {"id": self.new("cs_test_"), "status": "open", "payment_status": "unpaid", **params}
            made["url"] = f"https://checkout.stripe.com/c/pay/{made['id']}"
            self.sessions[made["id"]] = made
            return made
        if path == "checkout/sessions":
            return {"data": [s for s in self.sessions.values()
                             if s["customer"] == params["customer"] and s["status"] == params["status"]]}
        if parts[:2] == ["checkout", "sessions"]:
            session = self.found(self.sessions, parts[2])
            if parts[-1] == "expire":
                session["status"] = "expired"
            return session
        if path == "billing_portal/configurations":
            if method == "POST":
                self.portal.append({"id": self.new("bpc_"), **params})
                return self.portal[-1]
            return {"data": self.portal}
        if path == "billing_portal/sessions":
            return {"url": "https://billing.stripe.com/p/session/x"}
        if path == "subscriptions":
            return {"data": [s for s in self.subscriptions.values()
                             if s["customer"] == params["customer"] and s["status"] != "canceled"]}
        if parts[0] == "subscriptions":
            subscription = self.found(self.subscriptions, parts[1])
            if method == "DELETE":
                subscription.update(status="canceled", ended_at=int(time.time()))
            elif method == "POST":
                subscription.update(params)
            return subscription
        if parts[0] == "subscription_schedules":
            schedule = self.found(self.schedules, parts[1])
            if parts[-1] == "release":
                schedule["status"] = "released"
                for subscription in self.subscriptions.values():
                    if subscription.get("schedule") == parts[1]:
                        subscription["schedule"] = None
            return schedule
        if path == "invoices":
            return {"data": [i for i in self.invoices.values()
                             if i["subscription"] == params["subscription"] and i["status"] == "paid"]}
        if parts[0] == "invoices":
            return self.found(self.invoices, parts[1])
        if path == "invoice_payments":
            return {"data": self.invoice_payments.get(params["payment"]["payment_intent"], [])}
        if parts[0] == "payment_intents":
            return self.found(self.intents, parts[1])
        if path == "disputes":
            return {"data": self.disputes.get(params["payment_intent"], [])}
        if path == "events":
            within = [e for e in reversed(self.events)
                      if params["created"]["gte"] <= e["created"] < params["created"]["lt"]]
            if params.get("starting_after"):
                within = within[[e["id"] for e in within].index(params["starting_after"]) + 1:]
            return {"data": within[:params["limit"]], "has_more": len(within) > params["limit"]}
        raise AssertionError((method, path))

    # What happens at Stripe.

    def event(self, kind, subject):
        event = {"id": self.new("evt_"), "type": kind, "livemode": False, "created": int(time.time()),
                 "data": {"object": subject}}
        self.events.append(event)
        return event

    def intent(self, amount=1899):
        made = {"id": self.new("pi_"), "latest_charge": {"amount": amount, "amount_refunded": 0, "disputed": False}}
        self.intents[made["id"]] = made
        return made["id"]

    def pay(self, session_id):
        session = self.sessions[session_id]
        session.update(status="complete", payment_status="paid")
        if session["mode"] == "payment":
            session["payment_intent"] = self.intent()
        else:
            product = session["metadata"]["product_id"]
            token = self.new("sub_")
            self.subscriptions[token] = {
                "id": token, "customer": session["customer"], "status": "active", "cancel_at_period_end": False,
                "created": self.number,
                "metadata": session["subscription_data"]["metadata"],
                "items": {"data": [{"id": "si_1", "price": {"id": f"price_{product}"}}]},
            }
            session["subscription"] = token
            self.invoice(token, product, "subscription_create")
        return self.event("checkout.session.completed", {"id": session_id})

    def invoice(self, token, product, reason, credit_for=None):
        made = {
            "id": self.new("in_"), "subscription": token, "status": "paid", "billing_reason": reason,
            "created": int(time.time()) + self.number,
            "parent": {"subscription_details": {"subscription": token}},
            "lines": {"data": [{"amount": 4599, "period": {"end": int(time.time() + 30 * DAY)},
                                "pricing": {"price_details": {"product": f"prod_{product}", "price": "price_x"}}}]},
        }
        if credit_for:
            made["lines"]["data"].append({
                "amount": -2000, "period": {"end": int(time.time() + 90 * DAY)},
                "pricing": {"price_details": {"product": f"prod_{credit_for}", "price": "price_y"}},
            })
        self.invoices[made["id"]] = made
        made["payment"] = self.intent()
        self.invoice_payments[made["payment"]] = [{"invoice": made["id"]}]
        return made["id"]


@pytest.fixture(params=["sqlite"] + (["postgres"] if POSTGRES_URL else []))
def shop(request, api_context, monkeypatch):
    client, settings, billing = api_context
    settings.billing.providers = ["stripe"]
    settings.billing.products = {"starter": 25, "big": 100}
    settings.billing.subscriptions = {
        "sub_pro": SubscriptionPlan(name="Pro", minutes=100),
        "sub_unlimited": SubscriptionPlan(name="Unlimited", minutes="unlimited"),
    }
    settings.stripe.return_url = "https://example.com/api/billing/stripe/return"
    settings.secrets.stripe_api_key = "rk_test_key"
    settings.secrets.stripe_webhook_secret = SECRET
    settings.stripe.currencies = ["eur", "usd", "jpy"]
    if request.param == "postgres":
        import psycopg

        from app.api.routes import billing as billing_routes
        from app.api.routes import transcriptions as transcription_routes
        from app.worker import tasks

        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute("DROP SCHEMA public CASCADE")
            connection.execute("CREATE SCHEMA public")
        settings.database.url = POSTGRES_URL
        billing = Billing()
        for module in (billing_routes, transcription_routes, tasks):
            monkeypatch.setattr(module, "billing", billing)
    stripe = FakeStripe()
    monkeypatch.setattr(stripe_billing, "request", stripe)
    monkeypatch.setattr(stripe_billing, "synced_catalog", None)
    monkeypatch.setattr(stripe_billing, "portal_configuration", None)
    assert stripe_billing.sync_catalog(billing)
    return client, billing, stripe


def checkout(client, product="starter", request_id=None, status=200):
    answer = client.post("/api/billing/stripe/checkout", headers=USER,
                         json={"product_id": product, "request_id": str(request_id or uuid4())})
    assert answer.status_code == status, answer.text
    return answer.json()


def status(client, session_id, code=200):
    answer = client.post("/api/billing/stripe/checkout/status", headers=USER, json={"session_id": session_id})
    assert answer.status_code == code, answer.text
    return answer.json()


def balance(client):
    return client.get("/api/billing/balance", headers=USER).json()


def send(client, event, secret=SECRET, stamp=None):
    payload = json.dumps(event).encode()
    stamp = int(time.time()) if stamp is None else stamp
    signature = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return client.post("/api/billing/stripe/webhook", content=payload,
                       headers={"stripe-signature": f"t={stamp},v1={signature}"})


def user_id(client):
    return balance(client)["user_id"]


# --- Offers --------------------------------------------------------------------

def test_server_info_has_the_prices_of_stripe(shop):
    client, _, _ = shop
    info = client.get("/api/billing/server-info").json()

    assert info["billing_provider"] == "stripe" and info["billing_providers"] == ["stripe"]
    assert info["offers"] == [] and info["subscriptions"] == []
    assert info["stripe"]["offers"][0] == {
        "product_id": "starter", "transcription_minutes": 25, "price_minor": 1899, "currency": "pln",
        "prices": {"pln": 1899},
    }
    assert [plan["product_id"] for plan in info["stripe"]["subscriptions"]] == ["sub_pro", "sub_unlimited"]
    assert info["stripe"]["subscriptions"][0]["interval"] == "month"


def test_a_price_of_the_wrong_kind_is_not_offered(shop):
    client, billing, stripe = shop
    stripe.prices["starter"]["recurring"] = {"interval": "month"}
    stripe.prices["sub_pro"]["recurring"] = None
    stripe_billing.sync_catalog(billing)

    info = client.get("/api/billing/server-info").json()["stripe"]
    assert [offer["product_id"] for offer in info["offers"]] == ["big"]
    assert [plan["product_id"] for plan in info["subscriptions"]] == ["sub_unlimited"]


def test_prices_stay_while_stripe_is_down(shop):
    _, billing, stripe = shop
    stripe.down = True

    assert stripe_billing.sync_catalog(billing) is False
    assert "starter" in stripe_billing.catalog().packs


# --- Packs ---------------------------------------------------------------------

def test_a_paid_pack_is_given_once_by_app_webhook_and_sync(shop):
    client, billing, stripe = shop
    made = checkout(client)
    assert made["url"].startswith("https://checkout.stripe.com/")
    assert status(client, made["session_id"])["status"] == "open"
    event = stripe.pay(made["session_id"])

    answer = status(client, made["session_id"])
    assert (answer["status"], answer["credited_minutes"], answer["balance"]["paid_minutes"]) == ("paid", 25, 25)
    assert send(client, event).status_code == 200
    assert stripe_billing.sync_events(billing) == 0
    assert status(client, made["session_id"])["credited_minutes"] == 0
    assert balance(client)["paid_minutes"] == 25


def test_the_sync_gives_what_no_webhook_brought(shop):
    client, billing, stripe = shop
    stripe.pay(checkout(client)["session_id"])
    stripe.down = True
    with pytest.raises(stripe_billing.StripeError):
        stripe_billing.sync_events(billing)
    stripe.down = False

    assert stripe_billing.sync_events(billing) == 1
    assert balance(client)["paid_minutes"] == 25


def test_a_payment_under_way_gives_nothing_yet(shop):
    client, _, stripe = shop
    made = checkout(client)
    stripe.pay(made["session_id"])
    stripe.sessions[made["session_id"]]["payment_status"] = "unpaid"

    assert status(client, made["session_id"])["status"] == "processing"
    assert balance(client)["paid_minutes"] == 0


def test_the_minutes_are_those_shown_when_buying(shop):
    client, _, stripe = shop
    from app.config import settings

    made = checkout(client)
    settings.billing.products = {"starter": 1}
    stripe.pay(made["session_id"])

    assert status(client, made["session_id"])["credited_minutes"] == 25


def test_the_same_request_gets_the_same_checkout(shop):
    client, _, _ = shop
    request_id = uuid4()

    assert checkout(client, request_id=request_id) == checkout(client, request_id=request_id)
    assert checkout(client)["session_id"] != checkout(client)["session_id"]


def test_another_accounts_checkout_is_unknown(shop):
    client, _, stripe = shop
    made = checkout(client)
    stripe.pay(made["session_id"])
    stripe.sessions[made["session_id"]]["client_reference_id"] = "someone-else"

    status(client, made["session_id"], 404)
    status(client, "cs_test_../../customers", 404)
    assert balance(client)["paid_minutes"] == 0


def test_a_session_this_server_did_not_make_gives_nothing(shop):
    client, _, stripe = shop
    made = checkout(client)
    event = stripe.pay(made["session_id"])
    stripe.sessions[made["session_id"]]["metadata"] = {}

    assert send(client, event).status_code == 200
    assert balance(client)["paid_minutes"] == 0


def test_unknown_products_and_a_price_from_the_app_are_refused(shop):
    client, _, stripe = shop
    checkout(client, "free", status=400)
    client.post("/api/billing/stripe/checkout", headers=USER,
                json={"product_id": "starter", "request_id": str(uuid4()), "price_minor": 1, "user_id": "x"})

    made = [params for method, path, params in stripe.calls if path == "/v1/checkout/sessions" and method == "POST"]
    assert made[-1]["line_items"] == [{"price": "price_starter", "quantity": 1}]
    assert made[-1]["client_reference_id"] == user_id(client)
    assert made[-1]["managed_payments"] == {"enabled": True}


@pytest.mark.parametrize("url", [
    "https://checkout.stripe.com.evil.example/", "http://checkout.stripe.com/", "https://x@checkout.stripe.com/",
    "https://checkout.stripe.com:444/", "javascript:alert(1)", None,
])
def test_only_stripes_own_pages_are_opened(url):
    with pytest.raises(stripe_billing.StripeError):
        stripe_billing.checked_url(url, stripe_billing.CHECKOUT_HOST)


def test_a_customer_deleted_at_stripe_is_made_again(shop):
    client, _, stripe = shop
    checkout(client)
    stripe.customers.clear()

    checkout(client)
    assert len(stripe.customers) == 1


def test_stripe_down_is_a_502_and_changes_nothing(shop):
    client, _, stripe = shop
    stripe.down = True

    checkout(client, status=502)
    assert balance(client)["paid_minutes"] == 0


def test_a_request_stripe_refuses_is_no_outage(shop, monkeypatch):
    client, _, _ = shop

    def refused(*args, **kwargs):
        raise stripe_billing.StripeError("Stripe answered HTTP 400 (parameter_unknown)", 400, "parameter_unknown", "x")

    monkeypatch.setattr(stripe_billing, "request", refused)
    assert checkout(client, status=500)["detail"] == "The payment service refused this request"


def test_signing_in_is_needed(shop):
    client, _, _ = shop
    for path, body in (("checkout", {"product_id": "starter", "request_id": str(uuid4())}),
                       ("checkout/status", {"session_id": "cs_test_aaaaaaaaaaaa"}), ("portal", {})):
        assert client.post(f"/api/billing/stripe/{path}", json=body).status_code == 401


def test_off_means_off(shop):
    client, _, _ = shop
    from app.config import settings

    settings.billing.providers = ["google_play"]
    checkout(client, status=409)
    assert client.post("/api/billing/stripe/webhook", content=b"{}").status_code == 404


# --- Refunds and disputes --------------------------------------------------------

def bought(client, stripe):
    made = checkout(client)
    stripe.pay(made["session_id"])
    status(client, made["session_id"])
    return stripe.sessions[made["session_id"]]["payment_intent"]


def test_refunds_take_back_their_share_once(shop):
    client, _, stripe = shop
    payment = bought(client, stripe)
    charge = stripe.intents[payment]["latest_charge"]
    charge["amount_refunded"] = 1899 // 2

    for _ in range(2):
        assert send(client, stripe.event("charge.refunded", {"payment_intent": payment})).status_code == 200
    assert balance(client)["paid_minutes"] == 12
    charge["amount_refunded"] = 1899
    send(client, stripe.event("refund.updated", {"payment_intent": payment}))
    assert balance(client)["paid_minutes"] == 0
    # A refund that failed afterwards.
    charge["amount_refunded"] = 0
    send(client, stripe.event("refund.failed", {"payment_intent": payment}))
    assert balance(client)["paid_minutes"] == 25


def test_a_dispute_takes_back_and_a_won_one_gives_back(shop):
    client, _, stripe = shop
    payment = bought(client, stripe)
    stripe.intents[payment]["latest_charge"]["disputed"] = True
    stripe.disputes[payment] = [{"status": "needs_response"}]
    send(client, stripe.event("charge.dispute.created", {"payment_intent": payment}))
    assert balance(client)["paid_minutes"] == 0

    stripe.disputes[payment] = [{"status": "won"}]
    send(client, stripe.event("charge.dispute.closed", {"payment_intent": payment}))
    assert balance(client)["paid_minutes"] == 25


def test_a_refund_handled_before_its_purchase_still_counts(shop):
    client, _, stripe = shop
    made = checkout(client)
    paid = stripe.pay(made["session_id"])
    payment = stripe.sessions[made["session_id"]]["payment_intent"]
    stripe.intents[payment]["latest_charge"]["amount_refunded"] = 1899
    assert send(client, stripe.event("charge.refunded", {"payment_intent": payment})).status_code == 200

    send(client, paid)
    assert balance(client)["paid_minutes"] == 0


# --- Subscriptions ---------------------------------------------------------------

def subscribed(client, stripe, product="sub_pro"):
    made = checkout(client, product)
    stripe.pay(made["session_id"])
    assert status(client, made["session_id"])["status"] == "paid"
    return stripe.sessions[made["session_id"]]["subscription"]


def test_a_paid_plan_starts_its_period_once(shop):
    client, billing, stripe = shop
    token = subscribed(client, stripe)
    for _ in range(2):
        send(client, stripe.event("customer.subscription.updated", {"id": token}))
    stripe_billing.sync_events(billing)

    now = balance(client)
    assert now["monthly_minutes"] == 100
    assert (now["subscription"]["provider"], now["subscription"]["product_id"]) == ("stripe", "sub_pro")
    assert now["subscription"]["auto_renewing"] is True


def test_a_renewal_starts_a_period_only_when_paid(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe)
    first = next(iter(stripe.invoices.values()))
    paid_until = int(time.time()) - 60
    first["lines"]["data"][0]["period"]["end"] = paid_until
    # Stripe has moved the period on, and the renewal's payment failed.
    stripe.subscriptions[token].update(status="past_due", current_period_end=int(time.time()) + 30 * DAY)
    send(client, stripe.event("invoice.payment_failed", {"parent": first["parent"]}))

    waiting = balance(client)["subscription"]
    assert waiting["state"] == "IN_GRACE_PERIOD"
    assert abs(waiting["period_ends_at"] - (paid_until + 3 * DAY)) < 5
    assert balance(client)["monthly_minutes"] == 100

    first["lines"]["data"][0]["period"]["end"] = int(time.time()) - 4 * DAY
    send(client, stripe.event("customer.subscription.updated", {"id": token}))
    assert balance(client)["subscription"] is None

    stripe.subscriptions[token]["status"] = "active"
    stripe.invoice(token, "sub_pro", "subscription_cycle")
    send(client, stripe.event("invoice.paid", {"parent": first["parent"]}))
    assert balance(client)["subscription"]["state"] == "ACTIVE"
    assert balance(client)["monthly_minutes"] == 100


def test_an_upgrade_starts_the_new_plan_and_ignores_the_credit(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe)
    stripe.invoice(token, "sub_unlimited", "subscription_update", credit_for="sub_pro")
    send(client, stripe.event("customer.subscription.updated", {"id": token}))

    assert balance(client)["unlimited"] is True
    assert balance(client)["subscription"]["product_id"] == "sub_unlimited"


def test_a_credit_alone_changes_no_plan(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe, "sub_unlimited")
    invoice = stripe.invoice(token, "sub_pro", "subscription_update")
    stripe.invoices[invoice]["lines"]["data"][0]["amount"] = -100
    send(client, stripe.event("customer.subscription.updated", {"id": token}))

    assert balance(client)["subscription"]["product_id"] == "sub_unlimited"


def test_a_downgrade_waits_for_the_renewal(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe, "sub_unlimited")
    stripe.subscriptions[token]["schedule"] = "sched_1"
    stripe.schedules["sched_1"] = {"phases": [
        {"start_date": 1, "items": [{"price": "price_sub_unlimited"}]},
        {"start_date": int(time.time()) + DAY, "items": [{"price": "price_sub_pro"}]},
    ]}
    send(client, stripe.event("customer.subscription.updated", {"id": token}))

    plan = balance(client)["subscription"]
    assert (plan["product_id"], plan["next_product_id"]) == ("sub_unlimited", "sub_pro")


def test_cancelling_keeps_the_paid_period(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe)
    stripe.subscriptions[token]["cancel_at_period_end"] = True
    send(client, stripe.event("customer.subscription.updated", {"id": token}))
    plan = balance(client)["subscription"]
    assert (plan["state"], plan["auto_renewing"]) == ("CANCELED", False)

    stripe.subscriptions[token].update(status="canceled", ended_at=int(time.time()) - 5)
    send(client, stripe.event("customer.subscription.deleted", {"id": token}))
    assert balance(client)["subscription"] is None


def test_only_one_plan_at_a_time(shop):
    client, billing, stripe = shop
    other = checkout(client, "sub_unlimited")
    subscribed(client, stripe)
    # The checkout of the other plan was closed.
    assert stripe.sessions[other["session_id"]]["status"] == "expired"
    assert checkout(client, "sub_unlimited", status=409)["detail"]["error_code"] == "subscription_exists"

    billing.record_subscription(user_id(client), stripe_billing.SubscriptionInfo(
        "google-token", "sub_pro", "ACTIVE", int(time.time()) + DAY, True, "GPA.1"
    ))
    assert checkout(client, "sub_pro", status=409)["detail"]["error_code"] == "subscription_elsewhere"


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_two_plans_paid_at_once_renew_only_the_newest(shop, order):
    client, _, stripe = shop
    made = [checkout(client, "sub_pro"), checkout(client, "sub_unlimited")]
    for each in made:
        stripe.pay(each["session_id"])
    for index in order:
        status(client, made[index]["session_id"])

    tokens = [stripe.sessions[each["session_id"]]["subscription"] for each in made]
    assert [stripe.subscriptions[token]["cancel_at_period_end"] for token in tokens] == [True, False]


def test_a_plan_whose_price_was_archived_still_renews(shop, monkeypatch):
    client, billing, stripe = shop
    token = subscribed(client, stripe)
    monkeypatch.setattr(stripe_billing, "synced_catalog", None)
    stripe.prices.clear()
    invoice = stripe.invoice(token, "sub_pro", "subscription_cycle")
    assert send(client, stripe.event("invoice.paid", {"parent": stripe.invoices[invoice]["parent"]})).status_code == 200

    periods = billing.read("SELECT order_id FROM subscription_periods")
    assert invoice in {row["order_id"] for row in periods}


def test_a_paid_plan_that_cannot_be_named_is_tried_again(shop, monkeypatch):
    client, billing, stripe = shop
    made = checkout(client, "sub_pro")
    event = stripe.pay(made["session_id"])
    monkeypatch.setattr(stripe_billing, "synced_catalog", None)
    with billing._connect() as connection:
        connection.execute("DELETE FROM stripe_products")
    assert send(client, event).status_code == 503
    status(client, made["session_id"], 503)

    assert stripe_billing.sync_catalog(billing)
    assert send(client, event).status_code == 200
    assert balance(client)["monthly_minutes"] == 100


def test_the_plan_stays_while_a_renewals_invoice_is_made(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe, "sub_unlimited")
    ended = int(time.time()) - 600
    next(iter(stripe.invoices.values()))["lines"]["data"][0]["period"]["end"] = ended
    stripe.subscriptions[token]["items"]["data"][0]["current_period_start"] = ended
    send(client, stripe.event("customer.subscription.updated", {"id": token}))
    assert balance(client)["unlimited"] is True

    # Not for ever.
    long_ago = int(time.time()) - stripe_billing.RENEWAL_TIME - 60
    next(iter(stripe.invoices.values()))["lines"]["data"][0]["period"]["end"] = long_ago
    stripe.subscriptions[token]["items"]["data"][0]["current_period_start"] = long_ago
    send(client, stripe.event("customer.subscription.updated", {"id": token}))
    assert balance(client)["subscription"] is None


def test_a_plan_with_a_waiting_downgrade_can_be_kept_and_cancelled(shop):
    client, _, stripe = shop
    assert client.post("/api/billing/stripe/cancel", headers=USER).status_code == 409
    token = subscribed(client, stripe, "sub_unlimited")
    waiting = {"status": "active", "phases": [
        {"start_date": int(time.time()) + DAY, "items": [{"price": "price_sub_pro"}]}]}
    for path, cancelled in (("keep", False), ("cancel", True), ("cancel", True), ("keep", False)):
        stripe.schedules["sched_1"] = dict(waiting)
        stripe.subscriptions[token]["schedule"] = "sched_1"
        answer = client.post(f"/api/billing/stripe/{path}", headers=USER)
        assert answer.status_code == 200, answer.text
        plan = answer.json()["balance"]["subscription"]
        assert plan["next_product_id"] is None and plan["auto_renewing"] is not cancelled
        assert stripe.subscriptions[token]["cancel_at_period_end"] is cancelled


def test_a_refunded_plan_ends_and_is_cancelled(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe)
    invoice = next(iter(stripe.invoices.values()))
    stripe.intents[invoice["payment"]]["latest_charge"]["amount_refunded"] = 1899
    send(client, stripe.event("charge.refunded", {"payment_intent": invoice["payment"]}))

    assert stripe.subscriptions[token]["status"] == "canceled"
    assert balance(client)["subscription"] is None
    assert balance(client)["minutes"] == 0
    # The user can buy one again.
    checkout(client, "sub_pro")


def test_an_older_invoices_refund_keeps_the_plan(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe)
    first = next(iter(stripe.invoices.values()))
    stripe.invoice(token, "sub_pro", "subscription_cycle")
    send(client, stripe.event("invoice.paid", {"parent": first["parent"]}))
    stripe.intents[first["payment"]]["latest_charge"]["amount_refunded"] = 1899
    send(client, stripe.event("charge.refunded", {"payment_intent": first["payment"]}))

    assert stripe.subscriptions[token]["status"] == "active"
    assert balance(client)["subscription"]["product_id"] == "sub_pro"


def test_a_won_dispute_of_a_plan_gives_its_minutes_back_once(shop):
    client, _, stripe = shop
    subscribed(client, stripe)
    invoice = next(iter(stripe.invoices.values()))
    stripe.intents[invoice["payment"]]["latest_charge"]["disputed"] = True
    stripe.disputes[invoice["payment"]] = [{"status": "under_review"}]
    send(client, stripe.event("charge.dispute.created", {"payment_intent": invoice["payment"]}))
    stripe.disputes[invoice["payment"]] = [{"status": "won"}]
    for _ in range(2):
        send(client, stripe.event("charge.dispute.closed", {"payment_intent": invoice["payment"]}))

    assert balance(client)["paid_minutes"] == 100


def test_polling_ends_a_plan_whose_events_never_came(shop):
    client, billing, stripe = shop
    token = subscribed(client, stripe)
    with billing._connect() as connection:
        connection.execute("UPDATE subscriptions SET expires_at = ?, checked_at = 0", (int(time.time()) + 30,))
    stripe.subscriptions[token].update(status="canceled", ended_at=int(time.time()) - 5)

    # Never asked of Google.
    assert billing.subscriptions_to_check() == []
    assert stripe_billing.refresh_subscriptions(billing) == 1
    assert balance(client)["subscription"] is None


# --- The portal ------------------------------------------------------------------

def portal(client, product=None, code=200):
    answer = client.post("/api/billing/stripe/portal", headers=USER, json={"product_id": product} if product else {})
    assert answer.status_code == code, answer.text
    return answer.json()


def test_the_portal_keeps_one_configuration_up_to_date(shop, monkeypatch):
    client, _, stripe = shop
    assert portal(client, code=409)["detail"]["error_code"] == "no_stripe_customer"
    subscribed(client, stripe)

    for _ in range(2):
        assert portal(client)["url"].startswith("https://billing.stripe.com/")
    assert len(stripe.portal) == 1
    update = stripe.portal[0]["features"]["subscription_update"]
    assert update["billing_cycle_anchor"] == "now" and update["proration_behavior"] == "always_invoice"
    # Stripe refuses restrictions on subscription updates in the portal (parameter_unknown).
    assert "restrictions" not in update
    # Another process finds it.
    monkeypatch.setattr(stripe_billing, "portal_configuration", None)
    portal(client)
    assert len(stripe.portal) == 1


def test_a_change_of_plan_is_confirmed_at_stripe(shop):
    client, _, stripe = shop
    token = subscribed(client, stripe)
    assert portal(client, "sub_pro", 409)["detail"]["error_code"] == "subscription_exists"
    portal(client, "starter", 400)
    portal(client, "sub_unlimited")

    flow = [params for _, path, params in stripe.calls if path == "/v1/billing_portal/sessions"][-1]["flow_data"]
    confirm = flow["subscription_update_confirm"]
    assert confirm["subscription"] == token and confirm["items"][0]["price"] == "price_sub_unlimited"


# --- Deleted accounts ------------------------------------------------------------

def test_deleting_an_account_cancels_at_stripe_until_it_is_done(shop):
    client, billing, stripe = shop
    token = subscribed(client, stripe)
    other = checkout(client)
    assert client.delete("/api/account", headers=USER).status_code == 204
    stripe.down = True
    with pytest.raises(stripe_billing.StripeError):
        stripe_billing.cancel_deleted_accounts(billing)
    stripe.down = False

    assert stripe_billing.cancel_deleted_accounts(billing) == 1
    assert stripe.subscriptions[token]["status"] == "canceled"
    assert stripe.sessions[other["session_id"]]["status"] == "expired"
    assert stripe_billing.cancel_deleted_accounts(billing) == 0


def test_what_is_paid_after_the_account_was_deleted_makes_no_account(shop):
    client, billing, stripe = shop
    pack, plan = checkout(client), checkout(client, "sub_pro")
    who = user_id(client)
    billing.delete_user(who)
    for event in [stripe.pay(pack["session_id"]), stripe.pay(plan["session_id"])]:
        assert send(client, event).status_code == 200

    assert not billing.user_exists(who)
    assert stripe.subscriptions[stripe.sessions[plan["session_id"]]["subscription"]]["status"] == "canceled"


def test_the_same_person_gets_a_new_customer(shop):
    client, billing, _ = shop
    checkout(client)
    first = billing.stripe_customer(user_id(client))
    billing.delete_user(user_id(client))
    checkout(client)

    assert billing.stripe_customer(user_id(client)) not in (None, first)
    assert billing.stripe_customer_owner(first) == DELETED_USER_ID


def test_a_customer_lost_with_a_restored_backup_is_found_again(shop):
    client, billing, stripe = shop
    token = subscribed(client, stripe)
    pack = checkout(client)
    stripe.pay(pack["session_id"])
    with billing._connect() as connection:
        for table in ("stripe_customers", "stripe_events", "subscriptions", "subscription_periods", "users"):
            connection.execute(f"DELETE FROM {table}")
    billing.set_state(stripe_billing.EVENTS_SYNCED_UNTIL, str(int(time.time()) - DAY))
    stripe_billing.sync_events(billing)

    assert balance(client)["subscription"]["product_id"] == "sub_pro"
    assert balance(client)["paid_minutes"] == 25
    assert billing.stripe_customer(user_id(client)) == stripe.subscriptions[token]["customer"]


def test_every_customer_of_a_deleted_account_is_cancelled(shop):
    client, billing, stripe = shop
    token = subscribed(client, stripe)
    billing.save_stripe_customer(user_id(client), "cus_second")
    billing.delete_user(user_id(client))

    assert stripe_billing.cancel_deleted_accounts(billing) == 2
    assert stripe.subscriptions[token]["status"] == "canceled"


def test_a_checkout_made_while_the_account_is_deleted_is_closed(shop, monkeypatch):
    client, billing, stripe = shop
    checkout(client)
    real = FakeStripe.answer

    def deleting(self, method, path, params):
        answer = real(self, method, path, params)
        if method == "POST" and path == "checkout/sessions":
            billing.delete_user(params["client_reference_id"])
        return answer

    monkeypatch.setattr(FakeStripe, "answer", deleting)
    checkout(client, "big", status=409)
    assert {session["status"] for session in stripe.sessions.values()} == {"expired"}


def test_one_customer_stripe_fails_for_does_not_hold_back_the_others(shop, monkeypatch):
    client, billing, stripe = shop
    token = subscribed(client, stripe)
    billing.save_stripe_customer(user_id(client), "cus_000_broken")
    billing.delete_user(user_id(client))
    real = FakeStripe.answer

    def failing(self, method, path, params):
        if params.get("customer") == "cus_000_broken":
            raise stripe_billing.StripeError("Stripe answered HTTP 500", 500)
        return real(self, method, path, params)

    monkeypatch.setattr(FakeStripe, "answer", failing)
    assert stripe_billing.cancel_deleted_accounts(billing) == 1
    assert stripe.subscriptions[token]["status"] == "canceled"
    assert billing.stripe_customers_to_cancel() == ["cus_000_broken"]


# --- Webhooks and events -----------------------------------------------------------

def test_webhooks_not_signed_by_stripe_are_refused(shop):
    client, _, stripe = shop
    event = stripe.pay(checkout(client)["session_id"])

    assert send(client, event, secret="whsec_other").status_code == 400
    assert send(client, event, stamp=int(time.time()) - 301).status_code == 400
    assert send(client, event, stamp=int(time.time()) + 310).status_code == 400
    for header in ({}, {"stripe-signature": ""}, {"stripe-signature": "t=x,v1=y"}, {"stripe-signature": "v1=" + "0" * 64}):
        assert client.post("/api/billing/stripe/webhook", content=b"{}", headers=header).status_code == 400
    assert send(client, ["not an event"]).status_code == 400
    big = client.post("/api/billing/stripe/webhook", content=b"x" * (MAX_WEBHOOK_BYTES + 1))
    assert big.status_code == 413
    assert balance(client)["paid_minutes"] == 0


def test_a_webhook_gives_nothing_stripe_does_not_confirm(shop):
    client, _, stripe = shop
    made = checkout(client)
    event = stripe.event("checkout.session.completed", {
        "id": made["session_id"], "status": "complete", "payment_status": "paid",
    })

    assert send(client, event).status_code == 200
    assert balance(client)["paid_minutes"] == 0


def test_live_events_are_ignored_with_a_test_key(shop):
    client, _, stripe = shop
    event = stripe.pay(checkout(client)["session_id"])
    event["livemode"] = True

    assert send(client, event).status_code == 200
    assert balance(client)["paid_minutes"] == 0


def test_a_webhook_that_cannot_be_handled_yet_is_sent_again(shop):
    client, _, stripe = shop
    event = stripe.pay(checkout(client)["session_id"])
    stripe.down = True
    assert send(client, event).status_code == 503
    stripe.down = False

    assert send(client, event).status_code == 200
    assert balance(client)["paid_minutes"] == 25


def test_too_many_webhooks_at_once_wait(shop):
    client, _, stripe = shop
    event = stripe.pay(checkout(client)["session_id"])
    taken = 0
    try:
        while webhooks.acquire(blocking=False):
            taken += 1
        assert send(client, event).status_code == 503
    finally:
        for _ in range(taken):
            webhooks.release()
    assert send(client, event).status_code == 200


def test_webhooks_and_the_return_page_need_no_server_password(shop):
    client, _, stripe = shop
    from app.config import settings

    event = stripe.pay(checkout(client)["session_id"])
    settings.secrets.server_password = "a-long-enough-password"
    assert send(client, event).status_code == 200
    page = client.get("/api/billing/stripe/return")
    assert page.status_code == 200 and "pianoweave://billing/return" in page.text
    assert "unsafe-inline" not in page.headers["content-security-policy"].split("script-src")[1]
    assert client.get("/api/billing/balance", headers=USER).status_code == 401
    settings.billing.providers = ["google_play"]
    assert client.get("/api/billing/stripe/return").status_code == 401


def test_one_failing_event_does_not_hold_back_the_others(shop, monkeypatch):
    client, billing, stripe = shop
    first, second = checkout(client), checkout(client, "big")
    broken = stripe.pay(first["session_id"])
    stripe.pay(second["session_id"])
    real = stripe_billing.settle_session

    def settle(billing, session, email=None):
        if session["id"] == first["session_id"]:
            raise RuntimeError("bug")
        return real(billing, session, email)

    monkeypatch.setattr(stripe_billing, "settle_session", settle)
    assert stripe_billing.sync_events(billing) == 1
    assert balance(client)["paid_minutes"] == 100
    assert int(billing.get_state(stripe_billing.EVENTS_SYNCED_UNTIL)) <= broken["created"]

    monkeypatch.setattr(stripe_billing, "settle_session", real)
    assert stripe_billing.sync_events(billing) == 1
    assert balance(client)["paid_minutes"] == 125


def test_a_busy_time_is_read_in_smaller_slices(shop, monkeypatch):
    client, billing, stripe = shop
    monkeypatch.setattr(stripe_billing, "EVENT_PAGES", 1)
    made = [checkout(client) for _ in range(3)]
    now = int(time.time())
    for index, each in enumerate(made):
        stripe.pay(each["session_id"])["created"] = now - 3000 * (index + 1)
    stripe.events.sort(key=lambda event: event["created"])
    real = stripe_billing.pages
    monkeypatch.setattr(stripe_billing, "pages", lambda path, params, most=100: real(path, {"limit": 1, **params}, most))
    billing.set_state(stripe_billing.EVENTS_SYNCED_UNTIL, str(now - 20000))

    assert stripe_billing.sync_events(billing) == 3
    assert balance(client)["paid_minutes"] == 75
    assert int(billing.get_state(stripe_billing.EVENTS_SYNCED_UNTIL)) >= now


def test_a_refund_before_a_crash_is_still_taken_back(shop, monkeypatch):
    client, billing, stripe = shop
    event = stripe.pay(checkout(client)["session_id"])
    payment = next(iter(stripe.intents))
    stripe.intents[payment]["latest_charge"]["amount_refunded"] = 1899
    stripe_billing.handle_event(billing, stripe.event("charge.refunded", {"payment_intent": payment}))
    real = stripe_billing.reconcile_payment

    def crash(*_):
        raise RuntimeError("power cut")

    monkeypatch.setattr(stripe_billing, "reconcile_payment", crash)
    with pytest.raises(RuntimeError):
        stripe_billing.handle_event(billing, event)
    assert balance(client)["paid_minutes"] == 25
    monkeypatch.setattr(stripe_billing, "reconcile_payment", real)
    stripe_billing.handle_event(billing, event)

    assert balance(client)["paid_minutes"] == 0


def test_a_payment_that_failed_later_frees_the_app(shop):
    client, _, stripe = shop
    made = checkout(client)
    stripe.pay(made["session_id"])
    session = stripe.sessions[made["session_id"]]
    session["payment_status"] = "unpaid"
    stripe.intents[session["payment_intent"]]["status"] = "requires_payment_method"

    assert status(client, made["session_id"])["status"] == "expired"


def test_a_request_whose_price_changed_closes_its_old_checkout(shop, monkeypatch):
    client, _, stripe = shop
    request_id = uuid4()
    made, other = checkout(client, request_id=request_id), checkout(client)
    real = FakeStripe.__call__

    def changed(self, method, path, params=None, idempotency_key=None, config=None):
        if method == "POST" and path == "/v1/checkout/sessions":
            raise stripe_billing.StripeError("Stripe answered HTTP 400", 400, "idempotency_error")
        return real(self, method, path, params, idempotency_key, config)

    monkeypatch.setattr(FakeStripe, "__call__", changed)
    assert checkout(client, request_id=request_id, status=409)["detail"]["error_code"] == "request_expired"
    assert stripe.sessions[made["session_id"]]["status"] == "expired"
    assert stripe.sessions[other["session_id"]]["status"] == "open"


def test_a_server_error_of_stripe_asks_for_a_new_request(shop, monkeypatch):
    client, _, _ = shop
    checkout(client)
    real = FakeStripe.answer

    def failing(self, method, path, params):
        if method == "POST" and path == "checkout/sessions":
            raise stripe_billing.StripeError("Stripe answered HTTP 500", 500)
        return real(self, method, path, params)

    monkeypatch.setattr(FakeStripe, "answer", failing)
    assert checkout(client, status=409)["detail"]["error_code"] == "request_expired"


RATES = {"eur": Decimal(1), "pln": Decimal("4.2"), "usd": Decimal("1.08"), "jpy": Decimal("160"), "huf": Decimal("355")}


@pytest.mark.parametrize(("amount", "target", "expected"), [
    (1899, "eur", 449), (6149, "eur", 1499), (15399, "eur", 3699), (1899, "usd", 489), (1899, "jpy", 719), (1899, "huf", 159900),
])
def test_local_amounts_are_round(amount, target, expected):
    assert stripe_prices.local_amount(amount, "pln", target, RATES) == expected


def test_local_prices_are_made_once_and_again_after_a_drift(shop, monkeypatch):
    client, billing, stripe = shop
    rates = dict(RATES)
    monkeypatch.setattr(stripe_prices, "read_rates", lambda: rates)

    assert stripe_prices.refresh_prices(billing) == 4
    offer = client.get("/api/billing/server-info").json()["stripe"]["offers"][0]
    assert offer["prices"] == {"pln": 1899, "eur": 449, "usd": 489, "jpy": 719}
    made = [params for method, path, params in stripe.calls if method == "POST" and path == "/v1/prices"]
    assert made[0]["transfer_lookup_key"] is True and made[0]["currency_options"]["eur"]["tax_behavior"] == "inclusive"
    assert stripe_prices.refresh_prices(billing) == 0

    # Read again when old; a small move changes nothing, a large one makes new prices.
    billing.set_state(stripe_prices.RATES_KEY, "")
    rates["eur"] = Decimal("1.02")
    assert stripe_prices.refresh_prices(billing) == 0
    billing.set_state(stripe_prices.RATES_KEY, "")
    rates["usd"] = Decimal("1.3")
    assert stripe_prices.refresh_prices(billing) == 4


def test_a_currency_stripe_refuses_is_left_out(shop, monkeypatch):
    _, billing, stripe = shop
    monkeypatch.setattr(stripe_prices, "read_rates", lambda: RATES)
    real = FakeStripe.answer

    def refusing(self, method, path, params):
        if method == "POST" and path == "prices" and "jpy" in params["currency_options"]:
            raise stripe_billing.StripeError("Stripe answered HTTP 400", 400, "invalid", "currency_options[jpy][unit_amount]")
        return real(self, method, path, params)

    monkeypatch.setattr(FakeStripe, "answer", refusing)
    assert stripe_prices.refresh_prices(billing) == 4
    assert "jpy" not in stripe_billing.catalog().packs["starter"].options
    assert "eur" in stripe_billing.catalog().packs["starter"].options
    # Remembered: the next run makes no new prices for it.
    assert stripe_prices.refresh_prices(billing) == 0


def test_without_rates_the_last_ones_are_used(shop, monkeypatch):
    _, billing, _ = shop
    monkeypatch.setattr(stripe_prices, "read_rates", lambda: RATES)
    stripe_prices.rates(billing)
    saved = json.loads(billing.get_state(stripe_prices.RATES_KEY))
    billing.set_state(stripe_prices.RATES_KEY, json.dumps({**saved, "at": 0}))

    def down():
        raise OSError("offline")

    monkeypatch.setattr(stripe_prices, "read_rates", down)
    assert stripe_prices.rates(billing)["eur"] == 1


def test_checkout_charges_the_currency_the_app_showed(shop, monkeypatch):
    client, billing, stripe = shop
    monkeypatch.setattr(stripe_prices, "read_rates", lambda: RATES)
    stripe_prices.refresh_prices(billing)
    answer = client.post("/api/billing/stripe/checkout", headers=USER,
                         json={"product_id": "starter", "request_id": str(uuid4()), "currency": "eur"})
    assert answer.status_code == 200
    made = [params for method, path, params in stripe.calls if path == "/v1/checkout/sessions" and method == "POST"]
    assert made[-1]["currency"] == "eur" and made[-1]["line_items"][0]["price"] == stripe.prices["starter"]["id"]

    refused = client.post("/api/billing/stripe/checkout", headers=USER,
                          json={"product_id": "starter", "request_id": str(uuid4()), "currency": "brl"})
    assert refused.json()["detail"]["error_code"] == "request_expired"


def test_a_crash_between_giving_and_remembering_gives_once(shop, monkeypatch):
    client, billing, stripe = shop
    event = stripe.pay(checkout(client)["session_id"])
    real = billing.record_stripe_event

    def crash(event_id):
        raise RuntimeError("power cut")

    monkeypatch.setattr(billing, "record_stripe_event", crash)
    with pytest.raises(RuntimeError):
        stripe_billing.handle_event(billing, event)
    monkeypatch.setattr(billing, "record_stripe_event", real)
    stripe_billing.handle_event(billing, event)

    assert balance(client)["paid_minutes"] == 25


# --- Requests ------------------------------------------------------------------------

class Answer:
    def __init__(self, status_code, body):
        self.status_code, self.body = status_code, body

    def json(self):
        if self.body is None:
            raise ValueError
        return self.body


@pytest.fixture
def wire(api_context, monkeypatch):
    _, settings, _ = api_context
    settings.secrets.stripe_api_key = "rk_test_secretkey"
    answers, sent = [], []

    def fake(method, url, **arguments):
        sent.append((method, url, arguments))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(stripe_billing.requests, "request", fake)
    monkeypatch.setattr(stripe_billing.time, "sleep", lambda seconds: None)
    return answers, sent


def test_requests_are_nested_pinned_and_never_redirected(wire):
    answers, sent = wire
    answers.append(Answer(200, {"id": "x"}))
    stripe_billing.request("POST", "/v1/x", {"a": {"b": [{"c": True}]}, "none": None}, "key")

    method, url, arguments = sent[0]
    assert url == "https://api.stripe.com/v1/x" and arguments["allow_redirects"] is False
    assert arguments["data"] == [("a[b][0][c]", "true")]
    assert arguments["headers"]["Stripe-Version"] == stripe_billing.API_VERSION
    assert arguments["headers"]["Idempotency-Key"] == "key"


def test_requests_are_repeated_only_when_it_is_safe(wire):
    answers, sent = wire
    import requests

    answers += [requests.ConnectionError(), Answer(500, None), Answer(200, {})]
    stripe_billing.request("GET", "/v1/x")
    assert len(sent) == 3
    answers += [requests.ReadTimeout()]
    with pytest.raises(stripe_billing.StripeError):
        stripe_billing.request("POST", "/v1/x")
    assert len(sent) == 4


def test_errors_name_neither_the_key_nor_people(wire):
    answers, _ = wire
    answers.append(Answer(401, {"error": {"type": "invalid_request_error",
                                          "message": "Invalid API Key rk_test_secretkey of a@b.c"}}))
    with pytest.raises(stripe_billing.StripeError) as error:
        stripe_billing.request("GET", "/v1/x", {"email": "a@b.c"})

    assert str(error.value) == "Stripe answered HTTP 401 (invalid_request_error)"


# --- check --online ------------------------------------------------------------------

def test_check_names_missing_prices_and_access(shop, monkeypatch):
    from app.config import settings

    _, _, stripe = shop

    def lists(method, path, params=None, config=None, **_):
        if method == "POST":
            raise stripe_billing.StripeError("Stripe answered HTTP 404", 404, "resource_missing")
        return stripe(method, path, params) if path == "/v1/prices" else {"data": []}

    monkeypatch.setattr(stripe_billing, "request", lists)
    assert check_stripe(settings, lists).status == "ok"
    del stripe.prices["big"]
    result = check_stripe(settings, lists)
    assert result.status == "warn" and "big" in result.detail

    def refused(method, path, params=None, config=None, **_):
        if path == "/v1/events":
            raise stripe_billing.StripeError("Stripe answered HTTP 403", 403)
        return {"data": []}

    result = check_stripe(settings, refused)
    assert result.status == "fail" and "events" in result.detail


def test_check_names_a_missing_write_permission(shop, monkeypatch):
    """Probes write to IDs no object has: 404 means the key may write, 403 that it may not."""
    from app.config import settings

    _, _, stripe = shop
    writes = []

    def answer(refuse):
        def request(method, path, params=None, config=None, **_):
            if method != "POST":
                return stripe(method, path, params) if path == "/v1/prices" else {"data": []}
            writes.append((path, params))
            if path.startswith(refuse):
                raise stripe_billing.StripeError("Stripe answered HTTP 403", 403, "more_permissions_required")
            raise stripe_billing.StripeError("Stripe answered HTTP 404", 404, "resource_missing")
        return request

    monkeypatch.setattr(stripe_billing, "request", answer("/nothing"))
    assert check_stripe(settings, answer("/nothing")).status == "ok"
    # Every probe changes nothing: an empty update of an object that does not exist.
    assert writes and all(params == {} and "writeaccesscheck" in path for path, params in writes)

    result = check_stripe(settings, answer("/v1/prices/"))
    assert result.status == "fail" and "may not write Prices" in result.detail
    assert "Write access to Prices" in result.hint

    def outage(method, path, params=None, config=None, **_):
        if method == "POST":
            raise stripe_billing.StripeError("Stripe could not be reached (ConnectionError)")
        return answer("/nothing")(method, path, params)

    result = check_stripe(settings, outage)
    assert result.status == "fail" and "could not be reached" in result.detail


def test_a_test_mode_session_is_recorded_as_a_test(shop):
    client, billing, stripe = shop
    made = checkout(client)
    stripe.pay(made["session_id"])
    stripe.sessions[made["session_id"]]["livemode"] = False

    assert status(client, made["session_id"])["credited_minutes"] == 25
    assert billing.read("SELECT origin FROM purchases")[0]["origin"] == "test"
    assert stripe_billing._origin({"livemode": True}) == "sold" and stripe_billing._origin({}) == "sold"
