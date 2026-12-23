"""Selling minutes and plans through Stripe: hosted Checkout, the customer
portal, webhooks, and a periodic sync that makes up for webhooks missed.

Nothing is given for what a client or a webhook says. Both are only hints to
read the object from Stripe, and what Stripe says is paid is given once, in
one database transaction (app/billing.py). So a repeat, a crash, or an outage
at any point gives neither twice nor, once Stripe can be read again, never."""

import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import urlsplit

import requests

from app.billing import DELETED_USER_ID, Billing, SubscriptionInfo, SubscriptionOwned, account_tag
from app.config import settings


logger = logging.getLogger(__name__)

API_BASE = "https://api.stripe.com"
# Pinned, so that Stripe's answers keep their shape.
API_VERSION = "2026-11-18.endive"
TIMEOUT = (5, 20)
# Tries of a request that changes nothing twice: a GET, or a POST with a key.
ATTEMPTS = 3
FIRST_WAIT = 0.5
PROVIDER = "stripe"
CHECKOUT_HOST = "checkout.stripe.com"
PORTAL_HOST = "billing.stripe.com"
SESSION_ID = re.compile(r"cs_(test|live)_[A-Za-z0-9]{10,200}")
# How many price lookup keys one request may name.
LOOKUP_KEYS = 10


class StripeError(Exception):
    """A request Stripe refused, or that did not reach it (status None)."""

    def __init__(self, summary: str, status: int | None = None, code: str | None = None, param: str | None = None):
        super().__init__(summary)
        self.status = status
        self.code = code
        self.param = param

    @property
    def network(self) -> bool:
        return self.status is None or self.status == 429 or self.status >= 500


class UnknownPlan(StripeError):
    """A paid invoice of a plan this server cannot name yet. It is tried
    again, never taken as nothing bought."""


class TooManyPages(StripeError):
    pass


class NotConfigured(Exception):
    pass


class SignatureError(Exception):
    pass


class Refused(Exception):
    """What the user asked for cannot be done now; code is the API's error_code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def api_key(config=None) -> str | None:
    secret = (config or settings).secrets.stripe_api_key
    return secret.get_secret_value().strip() if secret else None


def is_configured() -> bool:
    return bool(settings.billing.stripe and api_key() and settings.secrets.stripe_webhook_secret
                and settings.stripe.return_url)


def live_key(key: str) -> bool:
    return "_live_" in key[:12]


def _flatten(value: Any, name: str = "") -> Iterator[tuple[str, str]]:
    """Nested parameters as Stripe takes them in a form: a[b][0][c]."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, f"{name}[{key}]" if name else str(key))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _flatten(item, f"{name}[{index}]")
    elif isinstance(value, bool):
        yield name, "true" if value else "false"
    elif value is not None:
        yield name, str(value)


def request(
    method: str, path: str, params: dict | None = None, idempotency_key: str | None = None, config=None,
) -> dict:
    """One Stripe request. Its errors hold neither the key nor parameters,
    which name people: only Stripe's status and code."""
    key = api_key(config)
    if not key:
        raise NotConfigured("Stripe has no API key")
    headers = {"Authorization": f"Bearer {key}", "Stripe-Version": API_VERSION}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    fields = list(_flatten(params or {}))
    repeatable = method in ("GET", "DELETE") or idempotency_key is not None
    wait = FIRST_WAIT
    for attempt in range(1, ATTEMPTS + 1):
        error = None
        try:
            response = requests.request(
                method, API_BASE + path, headers=headers, timeout=TIMEOUT, allow_redirects=False,
                params=fields if method in ("GET", "DELETE") else None,
                data=fields if method == "POST" else None,
            )
        except requests.RequestException as problem:
            error = StripeError(f"Stripe could not be reached ({type(problem).__name__})")
        else:
            try:
                body = response.json()
            except ValueError:
                body = None
            if response.status_code == 200 and isinstance(body, dict):
                return body
            details = (body or {}).get("error") if isinstance(body, dict) else None
            details = details if isinstance(details, dict) else {}
            code = details.get("code") or details.get("type")
            error = StripeError(
                f"Stripe answered HTTP {response.status_code}" + (f" ({code})" if code else ""),
                response.status_code, code, details.get("param"),
            )
        if not (repeatable and error.network) or attempt == ATTEMPTS:
            raise error
        time.sleep(wait)
        wait *= 2
    raise AssertionError("unreachable")


def pages(path: str, params: dict, most: int = 100) -> Iterator[dict]:
    """The items of a list, newest first as Stripe gives them, over at most
    `most` pages."""
    params = {"limit": 100, **params}
    for _ in range(most):
        page = request("GET", path, params)
        items = page.get("data") or []
        yield from items
        if not page.get("has_more") or not items:
            return
        params["starting_after"] = items[-1]["id"]
    raise TooManyPages(f"{path} has more than {most} pages", 400)


def checked_url(url: Any, host: str) -> str:
    """A page of Stripe's, and nothing else, is what the apps are sent to."""
    parts = urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.scheme != "https" or parts.hostname != host or parts.username or parts.port:
        raise StripeError("Stripe gave an unexpected page address", 502)
    return url


# --- Catalog ---------------------------------------------------------------------

@dataclass(frozen=True)
class Price:
    id: str
    product_id: str
    amount: int
    currency: str
    interval: str | None = None
    interval_count: int = 1
    # The same price in other currencies, in their minor units.
    options: dict = field(default_factory=dict)
    stripe_product: str = ""
    tax_behavior: str = "inclusive"

    def amounts(self) -> dict[str, int]:
        """Every currency it is sold in, its own first."""
        return {self.currency: self.amount, **self.options}


@dataclass(frozen=True)
class Catalog:
    """The configured products and plans that have a price at Stripe."""

    packs: dict[str, Price]
    plans: dict[str, Price]
    # Stripe's product IDs, which keep their product when its price changes.
    by_stripe_product: dict[str, str]

    def product_of_price(self, price_id: str | None) -> str | None:
        for price in (*self.packs.values(), *self.plans.values()):
            if price.id == price_id:
                return price.product_id
        return None


EMPTY = Catalog({}, {}, {})
synced_catalog: Catalog | None = None
portal_configuration: str | None = None


def catalog() -> Catalog:
    return synced_catalog or EMPTY


def read_catalog(config=None) -> Catalog:
    """The prices whose lookup key is a configured product's ID."""
    config = config or settings
    wanted = [*config.billing.products, *config.billing.subscriptions]
    packs, plans, by_product = {}, {}, {}
    for start in range(0, len(wanted), LOOKUP_KEYS):
        answer = request("GET", "/v1/prices", {
            "lookup_keys": wanted[start:start + LOOKUP_KEYS], "active": True, "limit": 100,
            "expand": ["data.currency_options"],
        }, config=config)
        for item in answer.get("data") or []:
            product_id = item.get("lookup_key")
            recurring = item.get("recurring")
            amount = item.get("unit_amount")
            if not isinstance(amount, int) or amount <= 0 or not item.get("active"):
                continue
            options = {
                currency: option["unit_amount"]
                for currency, option in (item.get("currency_options") or {}).items()
                if currency != item["currency"] and isinstance(option.get("unit_amount"), int)
                and option["unit_amount"] > 0
            }
            stripe_product = item["product"] if isinstance(item["product"], str) else item["product"]["id"]
            price = Price(item["id"], product_id, amount, item["currency"],
                          recurring["interval"] if recurring else None,
                          recurring.get("interval_count", 1) if recurring else 1,
                          options, stripe_product, item.get("tax_behavior") or "inclusive")
            if product_id in config.billing.products and not recurring:
                packs[product_id] = price
            elif product_id in config.billing.subscriptions and recurring:
                plans[product_id] = price
            else:
                continue
            by_product[item["product"] if isinstance(item["product"], str) else item["product"]["id"]] = product_id
    return Catalog(packs, plans, by_product)


def sync_catalog(billing: Billing) -> bool:
    """Read the prices. False when they could not be read; those read
    before, if any, stay offered."""
    global synced_catalog
    if not is_configured():
        return True
    try:
        read = read_catalog()
        billing.save_stripe_products(read.by_stripe_product)
    except Exception as error:  # noqa: BLE001
        logger.warning("Could not read the Stripe prices: %s", error)
        return False
    if read != synced_catalog:
        for product_id in (*settings.billing.products, *settings.billing.subscriptions):
            if product_id not in read.packs and product_id not in read.plans:
                logger.warning("%s has no active Stripe price with that lookup key and will not be offered", product_id)
    synced_catalog = read
    return True


# --- Customer portal -------------------------------------------------------------

PORTAL_TAG = "piano-transcription-server"


def portal_features() -> dict:
    """Upgrades at once, for a new full period; downgrades at the renewal, so
    that nothing is given twice; cancelling at the period's end."""
    plans = catalog().plans
    products = [
        {"product": stripe_product, "prices": [plans[product_id].id]}
        for stripe_product, product_id in sorted(catalog().by_stripe_product.items())
        if product_id in plans
    ]
    update: dict = {"enabled": len(products) > 1}
    if update["enabled"]:
        update |= {
            "default_allowed_updates": ["price"],
            "products": products,
            "proration_behavior": "always_invoice",
            # Without it an upgrade shortly before the renewal would give a
            # whole period's minutes for a fraction of its price.
            "billing_cycle_anchor": "now",
            "schedule_at_period_end": {
                "conditions": [{"type": "decreasing_item_amount"}, {"type": "shortening_interval"}]
            },
        }
    return {
        "invoice_history": {"enabled": True},
        "payment_method_update": {"enabled": True},
        "subscription_cancel": {"enabled": True, "mode": "at_period_end"},
        "subscription_update": update,
    }


def ensure_portal() -> str:
    """The portal configuration of this server, made or brought up to date."""
    global portal_configuration
    features = portal_features()
    digest = hashlib.sha256(json.dumps(features, sort_keys=True).encode()).hexdigest()[:32]
    if portal_configuration and portal_configuration.endswith(":" + digest):
        return portal_configuration.split(":")[0]
    metadata = {"made_by": PORTAL_TAG, "digest": digest}
    found = next(
        (item for item in pages("/v1/billing_portal/configurations", {"active": True}, 5)
         if (item.get("metadata") or {}).get("made_by") == PORTAL_TAG),
        None,
    )
    if found is None:
        found = request("POST", "/v1/billing_portal/configurations", {"features": features, "metadata": metadata})
    elif found["metadata"].get("digest") != digest:
        found = request("POST", f"/v1/billing_portal/configurations/{found['id']}",
                        {"features": features, "metadata": metadata})
    portal_configuration = f"{found['id']}:{digest}"
    return found["id"]


def portal_url(billing: Billing, user_id: str, product_id: str | None = None) -> str:
    """Stripe's page to manage what the user has, or to confirm a change of
    their plan, which shows its price first."""
    customer = billing.stripe_customer(user_id)
    if customer is None:
        raise Refused("no_stripe_customer", "Nothing was bought with this account here")
    token = billing.running_subscription(user_id, PROVIDER)
    subscription = request("GET", f"/v1/subscriptions/{token}") if token else None
    if subscription:
        # Of several customers, the one whose plan runs.
        customer = _id(subscription.get("customer")) or customer
    parameters: dict = {
        "customer": customer, "configuration": ensure_portal(), "return_url": settings.stripe.return_url,
    }
    if product_id is not None:
        price = catalog().plans[product_id]
        if subscription is None:
            raise Refused("no_subscription", "There is no running plan to change")
        items = subscription["items"]["data"]
        if len(items) != 1:
            raise Refused("change_unavailable", "This plan cannot be changed now")
        if _price_id(items[0]) == price.id:
            raise Refused("subscription_exists", "This plan is running already")
        parameters["flow_data"] = {
            "type": "subscription_update_confirm",
            "subscription_update_confirm": {
                "subscription": token, "items": [{"id": items[0]["id"], "price": price.id, "quantity": 1}],
            },
            "after_completion": {"type": "redirect", "redirect": {"return_url": settings.stripe.return_url}},
        }
    try:
        session = request("POST", "/v1/billing_portal/sessions", parameters)
    except StripeError as error:
        if error.status == 400 and product_id is not None:
            logger.warning("Stripe refused a change of plan (%s)", error)
            raise Refused("change_unavailable", "This plan cannot be changed now") from error
        raise
    return checked_url(session.get("url"), PORTAL_HOST)


def change_renewal(billing: Billing, user_id: str, email: str, cancel: bool) -> None:
    """Cancel the running plan at its period's end, or keep it as it is. Both
    drop a change waiting for the renewal, with which Stripe's own page lets
    the plan be neither cancelled nor changed. Safe to repeat."""
    token = billing.running_subscription(user_id, PROVIDER)
    if token is None:
        raise Refused("no_subscription", "There is no running plan")
    subscription = request("GET", f"/v1/subscriptions/{token}")
    if subscription.get("status") in ENDED:
        sync_subscription(billing, token, email)
        raise Refused("no_subscription", "There is no running plan")
    _release_schedule(subscription)
    if bool(subscription.get("cancel_at_period_end")) != cancel:
        request("POST", f"/v1/subscriptions/{token}", {"cancel_at_period_end": cancel})
    sync_subscription(billing, token, email)


def _release_schedule(subscription: dict) -> None:
    schedule = _id(subscription.get("schedule"))
    if not schedule:
        return
    try:
        request("POST", f"/v1/subscription_schedules/{schedule}/release")
    except StripeError as error:
        # Released meanwhile is fine.
        if error.network or request("GET", f"/v1/subscription_schedules/{schedule}").get("status") in (
            "active", "not_started",
        ):
            raise


# --- Checkout --------------------------------------------------------------------

def _customer(billing: Billing, user_id: str, email: str) -> str:
    customer = billing.stripe_customer(user_id)
    if customer is None:
        made = request("POST", "/v1/customers", {"email": email, "metadata": {"user_id": user_id}},
                       idempotency_key=f"customer-{uuid.uuid4()}")
        customer = billing.save_stripe_customer(user_id, made["id"], email)
    return customer


def create_checkout(
    billing: Billing, user_id: str, email: str, product_id: str, request_id: str, currency: str | None = None,
) -> dict:
    """A Checkout session for one product, at Stripe's price, in currency,
    one the price has; by default its own. The same request_id gives the
    same session again."""
    plan = catalog().plans.get(product_id)
    price = plan or catalog().packs[product_id]
    currency = currency or price.currency
    if currency not in price.amounts():
        # The app showed a price this server no longer has.
        raise Refused("request_expired", "This price is no longer offered; start it again")
    if plan is not None:
        if billing.subscriptions_renewing_elsewhere(user_id, PROVIDER):
            raise Refused("subscription_elsewhere", "A plan bought through another store is running")
        if billing.running_subscription(user_id, PROVIDER) is not None:
            raise Refused("subscription_exists", "A plan is running already; change it instead")
    key = hashlib.sha256(f"{user_id}:{product_id}:{currency}:{request_id}".encode()).hexdigest()
    for attempt in (1, 2):
        customer = _customer(billing, user_id, email)
        try:
            if plan is not None:
                _expire_open_checkouts(customer, request_key=key)
            session = request("POST", "/v1/checkout/sessions", _checkout_parameters(
                user_id, customer, product_id, price, plan is not None, key, currency
            ), idempotency_key=f"checkout-{key}-{customer}")
        except StripeError as error:
            if attempt == 1 and error.code == "resource_missing" and error.param == "customer":
                # Deleted at Stripe by hand.
                billing.forget_stripe_customer(customer)
                continue
            if error.code == "idempotency_error":
                # Its price or the settings changed since; what was made for
                # it must not be paid beside the next one.
                _expire_open_checkouts(customer, only=key)
                raise Refused("request_expired", "This checkout is no longer current; start it again") from error
            if error.status is not None and error.status >= 500:
                # Stripe answers a repeat with the same failure for a day.
                raise Refused("request_expired", "Stripe could not start this checkout; start it again") from error
            raise
        if billing.stripe_customer_owner(customer) != user_id:
            # The account was deleted meanwhile: nothing may be paid for it.
            _expire_open_checkouts(customer)
            raise Refused("request_expired", "This account was deleted")
        return {"session_id": session["id"], "url": checked_url(session.get("url"), CHECKOUT_HOST)}
    raise AssertionError("unreachable")


def _checkout_parameters(
    user_id: str, customer: str, product_id: str, price: Price, plan: bool, key: str, currency: str,
) -> dict:
    metadata = {"user_id": user_id, "product_id": product_id, "request": key}
    if not plan:
        # Those the buyer was shown, whatever the settings say when it is paid.
        metadata["minutes"] = settings.billing.products[product_id]
    parameters: dict = {
        "mode": "subscription" if plan else "payment",
        "customer": customer,
        "client_reference_id": user_id,
        "line_items": [{"price": price.id, "quantity": 1}],
        # The amount the app showed, from the price's own currency options.
        "currency": currency,
        "metadata": metadata,
        "success_url": settings.stripe.return_url,
        "cancel_url": settings.stripe.return_url,
    }
    if plan:
        parameters["subscription_data"] = {"metadata": {"user_id": user_id, "product_id": product_id}}
    if settings.stripe.managed_payments:
        parameters["managed_payments"] = {"enabled": True}
    return parameters


def _expire_open_checkouts(customer: str, request_key: str | None = None, only: str | None = None) -> None:
    """Close the customer's open checkouts, so that two cannot both be paid:
    all, with request_key those of plans made for other requests, or with
    only, those made for that request."""
    for session in pages("/v1/checkout/sessions", {"customer": customer, "status": "open"}, 2):
        metadata = session.get("metadata") or {}
        if request_key is not None and (session.get("mode") != "subscription" or metadata.get("request") == request_key):
            continue
        if only is not None and metadata.get("request") != only:
            continue
        try:
            request("POST", f"/v1/checkout/sessions/{session['id']}/expire")
        except StripeError as error:
            # Paid or expired meanwhile.
            if error.network:
                raise


def checkout_status(billing: Billing, user_id: str, email: str, session_id: str) -> tuple[str, int] | None:
    """The state of the user's session, and the minutes given now; None for
    an unknown session or another user's."""
    if not SESSION_ID.fullmatch(session_id):
        return None
    try:
        session = request("GET", f"/v1/checkout/sessions/{session_id}")
    except StripeError as error:
        if error.status == 404:
            return None
        raise
    if session.get("client_reference_id") != user_id:
        return None
    return settle_session(billing, session, email)


def _origin(obj: dict) -> str:
    """TEST for what Stripe's test mode made (livemode false), else SOLD."""
    return "test" if obj.get("livemode") is False else "sold"


def settle_session(billing: Billing, session: dict, email: str | None = None) -> tuple[str, int]:
    """Give what a paid session bought, once. email only for its signed-in
    user; without it a deleted account is not made again."""
    user_id = session.get("client_reference_id")
    metadata = session.get("metadata") or {}
    product_id = metadata.get("product_id")
    if session.get("status") != "complete":
        return ("expired" if session.get("status") == "expired" else "open"), 0
    if not user_id or not product_id or metadata.get("user_id") != user_id:
        # Not made by this server, as a payment link's.
        return "paid", 0
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        payment = _id(session.get("payment_intent"))
        if payment and request("GET", f"/v1/payment_intents/{payment}").get("status") in (
            "requires_payment_method", "canceled",
        ):
            # A payment that takes time, and failed.
            return "expired", 0
        return "processing", 0
    if session.get("mode") == "subscription":
        token = _id(session.get("subscription"))
        return "paid", sync_subscription(billing, token, email) if token else 0
    order_id = _id(session.get("payment_intent")) or session["id"]
    minutes = int(metadata.get("minutes") or 0)
    if minutes <= 0:
        logger.error("A paid Stripe checkout of %s names no minutes", product_id)
        return "paid", 0
    customer = _id(session.get("customer"))
    owner = billing.stripe_customer_owner(customer) if customer else None
    if owner == DELETED_USER_ID and email is None:
        logger.error("A Stripe purchase of %s was paid after its account was deleted: refund it", product_id)
        return "paid", 0
    if owner is None and customer:
        # Lost with a backup restored from before it was made.
        billing.save_stripe_customer(user_id, customer, email)
    credited = billing.credit_purchase(user_id, product_id, session["id"], order_id, email, PROVIDER, minutes,
                                      origin=_origin(session))
    if credited:
        logger.info("Stripe purchase %s of user %s: %d minutes", product_id, user_id, credited)
    # Its refund may have come before it, or a crash after it was credited.
    if order_id.startswith("pi_"):
        reconcile_payment(billing, order_id)
    return "paid", credited


# --- Subscriptions ---------------------------------------------------------------

# How long a plan stays while the invoice of a renewal is being made: Stripe
# keeps it open for about an hour before it charges it.
RENEWAL_TIME = 6 * 60 * 60
BILLED_REASONS = {"subscription_create", "subscription_cycle", "subscription_update"}
ENDED = {"canceled", "unpaid", "incomplete_expired", "paused"}


def _id(value: Any) -> str | None:
    return value.get("id") if isinstance(value, dict) else value


def _price_id(item: dict) -> str | None:
    return _id(item.get("price"))


def paid_invoices(token: str) -> list[dict]:
    """The subscription's latest paid invoices, newest first."""
    answer = request("GET", "/v1/invoices", {"subscription": token, "status": "paid", "limit": 10})
    return sorted(answer.get("data") or [], key=lambda invoice: -int(invoice.get("created") or 0))


def plan_line(invoice: dict) -> dict | None:
    """The line with which an invoice pays for a plan: never a credit for
    the plan changed from."""
    if invoice.get("billing_reason") not in BILLED_REASONS:
        return None
    lines = [line for line in (invoice.get("lines") or {}).get("data") or [] if int(line.get("amount") or 0) > 0]
    return max(lines, key=lambda line: int((line.get("period") or {}).get("end") or 0), default=None)


def latest_plan_invoice(invoices: list[dict]) -> tuple[dict, dict] | None:
    """The latest paid invoice of a plan, and its line."""
    for invoice in invoices:
        line = plan_line(invoice)
        if line is not None:
            return invoice, line
    return None


def product_of_line(billing: Billing, line: dict) -> str:
    """The plan a line pays for, also when its price was archived or is not
    the one sold now."""
    details = (line.get("pricing") or {}).get("price_details") or {}
    stripe_product, price = _id(details.get("product")), _id(details.get("price"))
    known = catalog().by_stripe_product.get(stripe_product) or catalog().product_of_price(price)
    if known is None and stripe_product:
        known = billing.stripe_product(stripe_product)
    if known is None and price:
        known = request("GET", f"/v1/prices/{price}").get("lookup_key")
    if known not in settings.billing.subscriptions:
        raise UnknownPlan("A paid Stripe invoice is of no plan in BILLING_SUBSCRIPTIONS", 409)
    return known


def paid_period(billing: Billing, invoices: list[dict]) -> tuple[str, str, int] | None:
    """(Invoice, product, end of period) of the latest invoice that paid for
    a plan. Never the subscription's own period, which Stripe moves on
    before the renewal is paid."""
    latest = latest_plan_invoice(invoices)
    if latest is None:
        return None
    invoice, line = latest
    return invoice["id"], product_of_line(billing, line), int((line.get("period") or {}).get("end") or 0)


def next_product(subscription: dict, now: int) -> str | None:
    """The plan a change waiting for the renewal turns it into."""
    schedule = _id(subscription.get("schedule"))
    if not schedule:
        return None
    for phase in request("GET", f"/v1/subscription_schedules/{schedule}").get("phases") or []:
        if int(phase.get("start_date") or 0) > now and phase.get("items"):
            return catalog().product_of_price(_price_id(phase["items"][0]))
    return None


def parse_subscription(
    billing: Billing, subscription: dict, invoices: list[dict], now: int | None = None,
) -> SubscriptionInfo:
    now = int(time.time()) if now is None else now
    status = subscription.get("status")
    paid = paid_period(billing, invoices)
    invoice, product, ends_at = paid or (None, None, 0)
    items = (subscription.get("items") or {}).get("data") or [{}]
    if product is None:
        product = (catalog().product_of_price(_price_id(items[0]))
                   or (subscription.get("metadata") or {}).get("product_id") or "")
    ending = bool(subscription.get("cancel_at_period_end") or subscription.get("cancel_at"))
    if status in ENDED:
        state = "EXPIRED"
        ended = subscription.get("ended_at")
        ends_at = min(ends_at, int(ended)) if ended else ends_at
    elif status == "past_due":
        ends_at += int(settings.stripe.payment_grace)
        state = "IN_GRACE_PERIOD" if ends_at > now else "ON_HOLD"
    elif status in ("active", "trialing"):
        state = "CANCELED" if ending else "ACTIVE"
        if paid and not ending and int(items[0].get("current_period_start") or 0) >= ends_at:
            # Renewed, and its invoice not charged yet.
            ends_at += RENEWAL_TIME
    else:
        state = "PENDING"
    return SubscriptionInfo(
        token=subscription["id"],
        product_id=product,
        state=state,
        expires_at=ends_at,
        auto_renewing=status in ("active", "trialing", "past_due") and not ending,
        latest_order_id=invoice,
        deferred_product_id=next_product(subscription, now) if status in ("active", "past_due") else None,
        provider=PROVIDER,
        origin=_origin(subscription),
    )


def sync_subscription(billing: Billing, token: str, email: str | None = None) -> int:
    """Read a subscription from Stripe and record it for its customer's
    account. Returns the minutes of a period started now."""
    subscription = request("GET", f"/v1/subscriptions/{token}")
    customer = _id(subscription.get("customer"))
    named = (subscription.get("metadata") or {}).get("user_id")
    user_id = billing.stripe_customer_owner(customer)
    if user_id == DELETED_USER_ID:
        if subscription.get("status") not in ENDED:
            logger.error("Cancelling a Stripe subscription whose account was deleted: refund it if it was paid since")
            cancel_subscription(token)
        return 0
    if user_id is None:
        if not named:
            logger.warning("A Stripe subscription was not made by this server")
            return 0
        # Lost with a backup restored from before it was made.
        user_id = named
        billing.save_stripe_customer(user_id, customer, email)
    info = parse_subscription(billing, subscription, paid_invoices(token))
    if not info.product_id:
        logger.error("A Stripe subscription has no configured plan")
        return 0
    try:
        result = billing.record_subscription(user_id, info, email)
    except SubscriptionOwned:
        logger.error("A Stripe subscription belongs to another account than its customer")
        return 0
    if result["status"] == "started":
        logger.info("Stripe subscription %s started for user %s: %d minutes",
                    info.product_id, user_id, result["minutes"])
        _stop_other_renewals(customer)
    return result["minutes"]


def _stop_other_renewals(customer: str) -> None:
    """Two plans paid at once, despite the checks: only the newest renews,
    whichever is handled first."""
    renewing = sorted(
        (item for item in pages("/v1/subscriptions", {"customer": customer}, 2)
         if item.get("status") in ("active", "trialing", "past_due") and not item.get("cancel_at_period_end")),
        key=lambda item: (int(item.get("created") or 0), item["id"]),
    )
    for other in renewing[:-1]:
        logger.error("A user has two Stripe subscriptions; the older ends with its period. Refund one by hand")
        _release_schedule(other)
        request("POST", f"/v1/subscriptions/{other['id']}", {"cancel_at_period_end": True})


def cancel_subscription(token: str) -> None:
    """End a subscription now, without a refund."""
    try:
        request("DELETE", f"/v1/subscriptions/{token}")
    except StripeError as error:
        if error.status != 404 and error.code != "resource_missing":
            # Ended already is fine.
            if request("GET", f"/v1/subscriptions/{token}").get("status") not in ENDED:
                raise


def refresh_subscriptions(billing: Billing, now: int | None = None) -> int:
    """Read again the subscriptions whose period ends soon or has ended."""
    tokens = billing.subscriptions_to_check(now, provider=PROVIDER)
    for token in tokens:
        try:
            sync_subscription(billing, token)
        except StripeError as error:
            if error.network:
                raise
            if error.status == 404:
                billing.end_subscription(token)
                continue
            logger.warning("Could not read a Stripe subscription (%s)", error)
            billing.mark_subscription_checked(token)
    return len(tokens)


def cancel_deleted_accounts(billing: Billing) -> int:
    """End what deleted accounts still pay for, until it is done."""
    done = 0
    for customer in billing.stripe_customers_to_cancel():
        try:
            _expire_open_checkouts(customer)
            for subscription in list(pages("/v1/subscriptions", {"customer": customer}, 2)):
                cancel_subscription(subscription["id"])
        except StripeError as error:
            if error.status is None or error.status == 429:
                raise
            if error.code != "resource_missing":
                logger.error("Could not cancel a deleted account's Stripe subscriptions (%s)", error)
                billing.postpone_stripe_cancellation(customer)
                continue
        billing.mark_stripe_customer_cancelled(customer)
        done += 1
    return done


# --- Refunds and disputes --------------------------------------------------------

# Disputes that hold no money: won, only an inquiry, or stopped by a refund,
# which counts itself.
HARMLESS_DISPUTES = {"won", "warning_needs_response", "warning_under_review", "warning_closed", "prevented"}


def reconcile_payment(billing: Billing, payment: str) -> None:
    """Make what is taken back for a payment match its refunds and disputes
    now, whichever event is handled first."""
    intent = request("GET", f"/v1/payment_intents/{payment}", {"expand": ["latest_charge"]})
    charge = intent.get("latest_charge")
    if not isinstance(charge, dict) or not charge.get("amount"):
        return
    share = int(charge.get("amount_refunded") or 0) / int(charge["amount"])
    if charge.get("disputed"):
        disputes = request("GET", "/v1/disputes", {"payment_intent": payment, "limit": 10}).get("data") or []
        if any(dispute.get("status") not in HARMLESS_DISPUTES for dispute in disputes):
            share = 1.0
    if billing.purchase_known(PROVIDER, payment):
        taken = billing.take_back(PROVIDER, payment, share)
        if taken:
            logger.warning("Stripe payment %s: took back %d minutes from user %s", payment, taken[1], taken[0])
        return
    for item in request("GET", "/v1/invoice_payments", {
        "payment": {"type": "payment_intent", "payment_intent": payment}, "limit": 10,
    }).get("data") or []:
        _reconcile_invoice(billing, _id(item.get("invoice")), share)


def _reconcile_invoice(billing: Billing, invoice: str, share: float) -> None:
    details = (request("GET", f"/v1/invoices/{invoice}").get("parent") or {}).get("subscription_details") or {}
    token = _id(details.get("subscription"))
    if not token:
        return
    if share >= 1:
        # The plan ends with its latest order; a later renewal paid for
        # after an older order's refund goes on.
        latest = latest_plan_invoice(paid_invoices(token))
        taken = billing.void_subscription_order(token, invoice)
        if taken:
            logger.warning("Stripe invoice %s: took back %d minutes from user %s", invoice, taken[1], taken[0])
        if latest and latest[0]["id"] == invoice:
            cancel_subscription(token)
    elif share == 0:
        given = billing.restore_subscription_order(token, invoice)
        if given:
            logger.warning("Stripe invoice %s: gave user %s %d minutes back, the dispute was won",
                           invoice, given[0], given[1])
    else:
        logger.warning("Stripe invoice %s was refunded in part; its plan is kept", invoice)


# --- Events ----------------------------------------------------------------------

EVENT_TYPES = (
    "checkout.session.completed", "checkout.session.async_payment_succeeded",
    "customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted",
    "customer.subscription.paused", "customer.subscription.resumed",
    "invoice.paid", "invoice.payment_failed",
    "charge.refunded", "refund.created", "refund.updated", "refund.failed",
    "charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed",
    "charge.dispute.funds_withdrawn", "charge.dispute.funds_reinstated",
)
SIGNATURE_AGE = 300
EVENTS_SYNCED_UNTIL = "stripe_events_synced_until"
# Stripe keeps events for 30 days.
EVENT_HISTORY = 30 * 24 * 60 * 60
EVENT_OVERLAP = 60 * 60
# Events are read in slices of this length, shorter when one is too full.
EVENT_SLICE = 24 * 60 * 60
EVENT_PAGES = 20
# How long events that keep failing hold the sync back.
EVENT_PATIENCE = 3 * 24 * 60 * 60


def verify_signature(payload: bytes, header: str | None, secret: str, now: float | None = None) -> None:
    """Refuse a webhook that Stripe did not sign, or an old one replayed."""
    now = time.time() if now is None else now
    stamp, signatures = None, []
    for part in (header or "")[:2000].split(","):
        name, _, value = part.strip().partition("=")
        if name == "t" and re.fullmatch(r"[0-9]{1,12}", value):
            stamp = int(value)
        elif name == "v1" and value.isascii():
            signatures.append(value)
    if stamp is None or not signatures or abs(now - stamp) > SIGNATURE_AGE:
        raise SignatureError()
    expected = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, signature) for signature in signatures):
        raise SignatureError()


def handle_event(billing: Billing, event: dict) -> None:
    """Read again what an event is about. Safe to repeat, in any order."""
    kind = event.get("type")
    if kind not in EVENT_TYPES:
        return
    if bool(event.get("livemode")) != live_key(api_key() or ""):
        logger.warning("Ignored a Stripe event of the other mode, live or test")
        return
    if billing.stripe_event_handled(event["id"]):
        return
    subject = (event.get("data") or {}).get("object") or {}
    if kind.startswith("checkout.session."):
        settle_session(billing, request("GET", f"/v1/checkout/sessions/{subject['id']}"))
    elif kind.startswith("customer.subscription."):
        sync_subscription(billing, subject["id"])
    elif kind.startswith("invoice."):
        details = (subject.get("parent") or {}).get("subscription_details") or {}
        token = _id(details.get("subscription"))
        if token:
            sync_subscription(billing, token)
    else:
        payment = _id(subject.get("payment_intent"))
        if payment:
            reconcile_payment(billing, payment)
    billing.record_stripe_event(event["id"])


def sync_events(billing: Billing, now: int | None = None) -> int:
    """Handle the events no webhook brought, as while the server was down.
    Returns how many. One that keeps failing is tried again until
    EVENT_PATIENCE has passed, without holding up the others."""
    now = int(time.time()) if now is None else now
    synced_until = billing.get_state(EVENTS_SYNCED_UNTIL)
    oldest = now - EVENT_HISTORY + 3600
    start = oldest if synced_until is None else int(synced_until) - EVENT_OVERLAP
    if start < oldest:
        if synced_until is not None:
            logger.warning("Stripe events were last read more than 30 days ago; older ones can no longer be read")
        start = oldest
    handled, failed_at, length = 0, None, EVENT_SLICE
    while start <= now:
        end = min(start + length, now + 1)
        try:
            events = list(pages("/v1/events", {
                "types": list(EVENT_TYPES), "created": {"gte": start, "lt": end},
            }, EVENT_PAGES))
        except TooManyPages:
            if length == 1:
                raise
            length = max(1, length // 4)
            continue
        done, failed = _handle_events(billing, events)
        handled += done
        failed_at = failed if failed_at is None else failed_at
        # Saved after each slice, so a long outage is caught up with in steps.
        reached = end if failed_at is None else min(end, failed_at)
        billing.set_state(EVENTS_SYNCED_UNTIL, str(max(reached, min(end, now - EVENT_PATIENCE))))
        start = end
        length = min(EVENT_SLICE, length * 2)
    billing.prune_stripe_events(EVENT_HISTORY + 24 * 60 * 60)
    return handled


def _handle_events(billing: Billing, events: list[dict]) -> tuple[int, int | None]:
    """Handle events, the oldest first: how many, and when the first that
    failed was made."""
    handled, failed = 0, None
    for event in reversed(events):
        if billing.stripe_event_handled(event["id"]):
            continue
        try:
            handle_event(billing, event)
            handled += 1
        except StripeError as error:
            if error.network:
                raise
            # What it is about may be gone, as after a sandbox was cleared.
            if error.status == 404:
                billing.record_stripe_event(event["id"])
                continue
            logger.error("Could not handle the Stripe event %s (%s)", event["id"], error)
            failed = int(event["created"]) if failed is None else failed
        except Exception:
            logger.exception("Could not handle the Stripe event %s", event["id"])
            failed = int(event["created"]) if failed is None else failed
    return handled, failed
