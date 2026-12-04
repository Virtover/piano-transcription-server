"""Local prices at Stripe, made from the main price and the European Central
Bank's reference rates: each STRIPE_CURRENCIES currency gets an amount of
two significant figures less one minor unit, as 4.49 EUR for 18.99 PLN,
taxes included like the main price. Stripe then charges a buyer exactly the
amount the app showed, in that currency.

A price at Stripe never changes: when the rates move a local amount more
than STRIPE_PRICE_DRIFT percent away, or a currency is missing, a new price
takes over the lookup key. Subscriptions keep the price they were bought at."""

import hashlib
import json
import logging
import math
import re
import xml.etree.ElementTree as ElementTree
from decimal import Decimal

import requests

from app import stripe_billing
from app.billing import Billing
from app.config import settings


logger = logging.getLogger(__name__)

ECB_RATES = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
ECB_NAMESPACE = "{http://www.ecb.int/vocabulary/2002-08-01/eurofxref}"
MAX_RATES_BYTES = 64 * 1024
RATES_KEY = "stripe_reference_rates"
# Currencies Stripe refused prices in, never asked for again.
REFUSED_KEY = "stripe_refused_currencies"
# The rates are published once a working day.
REFRESH = 6 * 60 * 60
# Stripe's currencies counted in whole units, and in thousandths.
ZERO_DECIMAL = {"bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg", "rwf", "vnd", "vuv", "xaf", "xof",
                "xpf"}
THREE_DECIMAL = {"bhd", "jod", "kwd", "omr", "tnd"}
# Counted in hundredths at Stripe, but priced in whole units.
WHOLE_UNITS = {"huf", "isk", "twd", "ugx"}
GENERATED_BY = "piano-transcription-server"


def minor_digits(currency: str) -> int:
    return 0 if currency in ZERO_DECIMAL else 3 if currency in THREE_DECIMAL else 2


def read_rates() -> dict[str, Decimal]:
    """Units of each currency per euro, the euro included."""
    response = requests.get(ECB_RATES, timeout=(5, 15), stream=True, allow_redirects=False)
    response.raise_for_status()
    body = response.raw.read(MAX_RATES_BYTES + 1, decode_content=True)
    if len(body) > MAX_RATES_BYTES:
        raise ValueError("The reference rates are too large")
    rates = {"eur": Decimal(1)}
    for item in ElementTree.fromstring(body).iter(f"{ECB_NAMESPACE}Cube"):
        if "currency" in item.attrib and "rate" in item.attrib:
            rate = Decimal(item.attrib["rate"])
            if rate > 0:
                rates[item.attrib["currency"].lower()] = rate
    if len(rates) < 10:
        raise ValueError("The reference rates are incomplete")
    return rates


def rates(billing: Billing) -> dict[str, Decimal]:
    """The latest reference rates, read again when they are old. While they
    cannot be read, the last ones are used."""
    saved = billing.get_state(RATES_KEY)
    kept = json.loads(saved) if saved else None
    if kept and stripe_billing.time.time() - kept["at"] < REFRESH:
        return {key: Decimal(value) for key, value in kept["rates"].items()}
    try:
        fresh = read_rates()
    except Exception as error:  # noqa: BLE001
        if kept:
            logger.warning("Could not read the reference rates (%s); the last ones are used", type(error).__name__)
            return {key: Decimal(value) for key, value in kept["rates"].items()}
        raise
    billing.set_state(RATES_KEY, json.dumps({
        "at": int(stripe_billing.time.time()), "rates": {key: str(value) for key, value in fresh.items()},
    }))
    return fresh


def local_amount(amount: int, currency: str, target: str, rates: dict[str, Decimal]) -> int | None:
    """amount of currency, in target's minor units: two significant figures,
    less one minor unit. None where a rate is missing."""
    if currency not in rates or target not in rates:
        return None
    value = Decimal(amount) / (10 ** minor_digits(currency)) / rates[currency] * rates[target]
    if value <= 0:
        return None
    step = Decimal(10) ** (math.floor(math.log10(value)) - 1)
    rounded = (value / step).quantize(Decimal(1)) * step
    less = 10 ** minor_digits(target) if target in WHOLE_UNITS else 1
    return int(rounded * (10 ** minor_digits(target))) - less


def wanted_options(
    price: "stripe_billing.Price", rates: dict[str, Decimal], refused: frozenset = frozenset(),
) -> dict[str, int]:
    options = {}
    for target in settings.stripe.currencies:
        if target == price.currency or target in refused:
            continue
        amount = local_amount(price.amount, price.currency, target, rates)
        if amount is not None and amount > 0:
            options[target] = amount
    return options


def drifted(current: dict[str, int], wanted: dict[str, int]) -> bool:
    limit = settings.stripe.price_drift / 100
    return any(
        target not in current or abs(current[target] - amount) > amount * limit
        for target, amount in wanted.items()
    )


def refresh_prices(billing: Billing) -> int:
    """Give each sold price local amounts, by a new price where they moved.
    Returns how many prices were made."""
    if not settings.stripe.currencies:
        return 0
    stripe_billing.sync_catalog(billing)
    catalog = stripe_billing.catalog()
    if not catalog.packs and not catalog.plans:
        return 0
    found = rates(billing)
    refused = set(json.loads(billing.get_state(REFUSED_KEY) or "[]"))
    made = 0
    for price in (*catalog.packs.values(), *catalog.plans.values()):
        wanted = wanted_options(price, found, frozenset(refused))
        if not wanted or not drifted(price.options, wanted):
            continue
        before = set(refused)
        new_price(price, wanted, refused)
        if refused != before:
            billing.set_state(REFUSED_KEY, json.dumps(sorted(refused)))
        made += 1
    if made:
        stripe_billing.sync_catalog(billing)
    return made


def new_price(price: "stripe_billing.Price", options: dict[str, int], refused_set: set | None = None) -> None:
    """A copy of the price with these local amounts, which takes its lookup key."""
    parameters = {
        "product": price.stripe_product,
        "currency": price.currency,
        "unit_amount": price.amount,
        "tax_behavior": price.tax_behavior,
        "lookup_key": price.product_id,
        "transfer_lookup_key": True,
        "currency_options": {
            target: {"unit_amount": amount, "tax_behavior": price.tax_behavior} for target, amount in options.items()
        },
        "metadata": {"made_by": GENERATED_BY, "from": price.id},
    }
    if price.interval:
        parameters["recurring"] = {"interval": price.interval, "interval_count": price.interval_count}
    while True:
        digest = hashlib.sha256(json.dumps(parameters, sort_keys=True).encode()).hexdigest()[:24]
        try:
            stripe_billing.request("POST", "/v1/prices", parameters, idempotency_key=f"price-{price.id}-{digest}")
            break
        except stripe_billing.StripeError as error:
            # A currency Stripe does not sell in costs only that currency.
            refused = re.fullmatch(r"currency_options\[([a-z]{3})\].*", error.param or "")
            if refused is None or refused.group(1) not in parameters["currency_options"]:
                raise
            logger.warning("Stripe refuses prices in %s; leaving it out", refused.group(1).upper())
            del parameters["currency_options"][refused.group(1)]
            if refused_set is not None:
                refused_set.add(refused.group(1))
            if not parameters["currency_options"]:
                return
    logger.info("Stripe: new local prices for %s (%s)", price.product_id,
                ", ".join(sorted(parameters["currency_options"])))
