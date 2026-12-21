"""Buying through Stripe. The apps name a product; who buys it comes from
sign-in, its price from Stripe, and what was paid only from Stripe."""

import hashlib
import json
import logging
import threading
from typing import Callable, TypeVar
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app import stripe_billing
from app.api.routes import billing as billing_routes
from app.auth import STRIPE_WEBHOOK_PATH, AuthenticatedUser, current_user
from app.config import settings


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/billing/stripe", tags=["billing"])
Answer = TypeVar("Answer")
# Webhooks handled at once in this process. Each reads Stripe while it holds
# a thread every sync route shares; Stripe sends the refused ones again.
WEBHOOKS = 8
webhooks = threading.BoundedSemaphore(WEBHOOKS)
# Stripe's events are a few KB; nothing larger is read into memory.
MAX_WEBHOOK_BYTES = 512 * 1024


class CheckoutRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=200)
    # Made by the app, the same for a retry: it then gets the same checkout.
    request_id: UUID
    # One of the offer's prices' currencies, the one the app showed; by
    # default the price's own.
    currency: str | None = Field(default=None, pattern=r"^[a-z]{3}$")


class CheckoutResponse(BaseModel):
    session_id: str
    url: str


class CheckoutStatusRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=255)


class CheckoutStatusResponse(BaseModel):
    # paid, processing (a payment that takes time), open, or expired.
    status: str
    credited_minutes: int
    balance: billing_routes.BalanceResponse


class PortalRequest(BaseModel):
    # A plan to change to; without it, the page to manage what was bought.
    product_id: str | None = Field(default=None, min_length=1, max_length=200)


class PortalResponse(BaseModel):
    url: str


def buyer(user: AuthenticatedUser | None = Depends(current_user)) -> AuthenticatedUser:
    if not settings.billing.stripe or user is None:
        raise HTTPException(status_code=409, detail="Stripe billing is disabled")
    if not stripe_billing.is_configured():
        raise HTTPException(status_code=503, detail="Stripe billing is not configured")
    billing_routes.limit_verifications(user.user_id)
    return user


def asked(call: Callable[[], Answer]) -> Answer:
    try:
        return call()
    except stripe_billing.Refused as error:
        raise HTTPException(
            status_code=409, detail={"message": str(error), "error_code": error.code}
        ) from error
    except stripe_billing.UnknownPlan as error:
        # Paid, and given once the prices are read again; the app asks again.
        logger.warning("%s", error)
        raise HTTPException(status_code=503, detail="Try again in a minute", headers={"Retry-After": "60"}) from error
    except stripe_billing.StripeError as error:
        if error.network:
            logger.warning("A Stripe request failed: %s", error)
            raise HTTPException(status_code=502, detail="Stripe could not be reached; try again later") from error
        # Stripe refused what this server asked: a fault here, not an outage.
        logger.error("Stripe refused a request: %s (%s)", error, error.param or "-")
        raise HTTPException(status_code=500, detail="The payment service refused this request") from error


@router.post("/checkout")
def checkout(request: CheckoutRequest, user: AuthenticatedUser = Depends(buyer)) -> CheckoutResponse:
    catalog = stripe_billing.catalog()
    if request.product_id not in catalog.packs and request.product_id not in catalog.plans:
        raise HTTPException(status_code=400, detail="Unknown product")
    made = asked(lambda: stripe_billing.create_checkout(
        billing_routes.billing, user.user_id, user.email, request.product_id, str(request.request_id),
        request.currency,
    ))
    return CheckoutResponse(**made)


@router.post("/checkout/status")
def checkout_status(request: CheckoutStatusRequest, user: AuthenticatedUser = Depends(buyer)) -> CheckoutStatusResponse:
    """Ask Stripe whether a checkout was paid, and give what it bought if it
    was not given yet. Safe to repeat."""
    result = asked(lambda: stripe_billing.checkout_status(
        billing_routes.billing, user.user_id, user.email, request.session_id
    ))
    if result is None:
        raise HTTPException(status_code=404, detail="Unknown checkout")
    status, credited = result
    return CheckoutStatusResponse(
        status=status, credited_minutes=credited, balance=billing_routes.balance_of(user.user_id, user.email)
    )


@router.post("/portal")
def portal(request: PortalRequest, user: AuthenticatedUser = Depends(buyer)) -> PortalResponse:
    if request.product_id is not None and request.product_id not in stripe_billing.catalog().plans:
        raise HTTPException(status_code=400, detail="Unknown plan")
    return PortalResponse(url=asked(
        lambda: stripe_billing.portal_url(billing_routes.billing, user.user_id, request.product_id)
    ))


class RenewalResponse(BaseModel):
    balance: billing_routes.BalanceResponse


@router.post("/cancel")
def cancel(user: AuthenticatedUser = Depends(buyer)) -> RenewalResponse:
    """End the running plan with its period, and drop a change waiting for
    the renewal. Safe to repeat."""
    asked(lambda: stripe_billing.change_renewal(billing_routes.billing, user.user_id, user.email, cancel=True))
    return RenewalResponse(balance=billing_routes.balance_of(user.user_id, user.email))


@router.post("/keep")
def keep(user: AuthenticatedUser = Depends(buyer)) -> RenewalResponse:
    """Let the running plan renew as it is, undoing a cancellation or a
    change waiting for the renewal. Safe to repeat."""
    asked(lambda: stripe_billing.change_renewal(billing_routes.billing, user.user_id, user.email, cancel=False))
    return RenewalResponse(balance=billing_routes.balance_of(user.user_id, user.email))


# Where Stripe sends the browser after a checkout. It knows and gives
# nothing: the app asks the server what was paid. The script only opens the
# app; its hash is the only script the page may run.
RETURN_SCRIPT = 'location.href="pianoweave://billing/return";'
RETURN_PAGE = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Piano Weave</title></head>
<body style="font-family:sans-serif;text-align:center;padding:3em 1em">
<p>You can go back to Piano Weave now.</p>
<p><a href="pianoweave://billing/return">Open Piano Weave</a></p>
<script>{RETURN_SCRIPT}</script></body></html>
"""


def _return_policy() -> str:
    import base64

    digest = base64.b64encode(hashlib.sha256(RETURN_SCRIPT.encode()).digest()).decode()
    return f"default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{digest}'; frame-ancestors 'none'"


@router.get("/return", include_in_schema=False)
def checkout_return() -> HTMLResponse:
    return HTMLResponse(RETURN_PAGE, headers={"Content-Security-Policy": _return_policy()})


@router.post("/webhook", include_in_schema=False)
async def webhook(request: Request) -> JSONResponse:
    """Stripe's events. Signed, so they need no sign-in and no server
    password; each is only a reason to read Stripe again."""
    if not stripe_billing.is_configured():
        raise HTTPException(status_code=404, detail="Not Found")
    payload = b""
    async for chunk in request.stream():
        payload += chunk
        if len(payload) > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="Too large")
    try:
        stripe_billing.verify_signature(
            payload, request.headers.get("stripe-signature"),
            settings.secrets.stripe_webhook_secret.get_secret_value().strip(),
        )
        event = json.loads(payload)
        if not isinstance(event, dict) or not isinstance(event.get("id"), str):
            raise ValueError
    except (stripe_billing.SignatureError, ValueError) as error:
        raise HTTPException(status_code=400, detail="Not a Stripe event") from error
    if not webhooks.acquire(blocking=False):
        return JSONResponse({"detail": "Busy"}, status_code=503, headers={"Retry-After": "30"})
    try:
        await run_in_threadpool(stripe_billing.handle_event, billing_routes.billing, event)
    except stripe_billing.StripeError as error:
        # Stripe sends it again, and the periodic sync reads it too.
        logger.warning("Could not handle a Stripe webhook yet: %s", error)
        return JSONResponse({"detail": "Try again"}, status_code=503)
    finally:
        webhooks.release()
    return JSONResponse({"received": True})


assert STRIPE_WEBHOOK_PATH == "/api" + router.prefix + "/webhook"
