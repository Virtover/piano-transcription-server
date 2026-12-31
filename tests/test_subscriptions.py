"""Subscriptions, welcome minutes, and minutes for every account.

The billing tests run on SQLite, and also on a real PostgreSQL when
PIANO_TEST_POSTGRES_URL names an empty database the tests may wipe, such as
`postgresql://postgres:test@localhost:55432/postgres`."""

import os
import time
import types

import pytest
from pydantic import ValidationError

from app.billing import (
    DELETED_USER_ID,
    InsufficientMinutes,
    SubscriptionInfo,
    SubscriptionOwned,
    account_tag,
)
from app.config import BillingSettings, SubscriptionPlan

DAY = 24 * 60 * 60
POSTGRES_URL = os.environ.get("PIANO_TEST_POSTGRES_URL")


def plans():
    return {
        "sub_pro": SubscriptionPlan(name="Pro", minutes=100, base_plan="pro-monthly"),
        "sub_unlimited": SubscriptionPlan(name="Unlimited", minutes="unlimited", base_plan="unlimited-monthly"),
    }


@pytest.fixture(params=["sqlite"] + (["postgres"] if POSTGRES_URL else []))
def subs(request, api_context, monkeypatch):
    """Billing with free minutes, one product, and two subscription plans,
    on each database there is."""
    client, settings, billing = api_context
    settings.billing.providers = ["google_play"]
    settings.billing.products = {"starter": 10}
    settings.billing.subscriptions = plans()
    settings.billing.free_minutes = 10
    settings.billing.free_minutes_period = "30d"
    settings.billing.unlimited_heavy_use_minutes = 60
    if request.param == "postgres":
        import psycopg

        from app.api.routes import billing as billing_routes
        from app.api.routes import transcriptions as transcription_routes
        from app.billing import Billing
        from app.worker import tasks

        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute("DROP SCHEMA public CASCADE")
            connection.execute("CREATE SCHEMA public")
            # As in a new database: every role may use it.
            connection.execute("GRANT USAGE ON SCHEMA public TO PUBLIC")
        settings.database.url = POSTGRES_URL
        billing = Billing()
        for module in (billing_routes, transcription_routes, tasks):
            monkeypatch.setattr(module, "billing", billing)
    return client, settings, billing


def sub(token="token-1", product="sub_pro", state="ACTIVE", days=30, order="GPA.1", **extra):
    return SubscriptionInfo(
        token=token,
        product_id=product,
        state=state,
        expires_at=int(time.time()) + int(days * DAY),
        auto_renewing=extra.pop("auto_renewing", True),
        latest_order_id=order,
        **extra,
    )


def write(billing, query, parameters=()):
    with billing._connect() as connection:
        connection.execute(query, parameters)


def balances(billing, user_id="user"):
    return billing.balances(user_id)


def assert_ledger_adds_up(billing, user_id="user"):
    """Each pool of the ledger adds up to its balance."""
    user = billing.read("SELECT minutes, monthly_minutes FROM users WHERE user_id = ?", (user_id,))[0]
    pools = {
        row["pool"]: int(row["total"])
        for row in billing.read(
            "SELECT pool, SUM(minutes) AS total FROM minute_ledger WHERE user_id = ? GROUP BY pool", (user_id,)
        )
    }
    assert (pools.get("paid", 0), pools.get("monthly", 0)) == (user["minutes"], user["monthly_minutes"])


def end_subscription_period(billing, user_id="user"):
    """Make the user's running subscription period one that has ended."""
    now = int(time.time())
    write(
        billing,
        "UPDATE subscription_periods SET starts_at = starts_at - ?, ends_at = ? WHERE user_id = ? AND ends_at > ?",
        (40 * DAY, now - 1, user_id, now),
    )
    write(billing, "UPDATE users SET free_grant_at = free_grant_at - ? WHERE user_id = ?", (40 * DAY, user_id))
    # Google was asked after the end: no renewal came.
    write(billing, "UPDATE subscriptions SET checked_at = ? WHERE user_id = ?", (now, user_id))


# --- Settings ------------------------------------------------------------------------------------

def test_plans_need_distinct_names_and_minutes():
    with pytest.raises(ValidationError, match="same name"):
        BillingSettings(_env_file=None, subscriptions={"a": {"name": "Pro", "minutes": 100}, "b": {"name": " pro ", "minutes": 200}})
    with pytest.raises(ValidationError, match="both give 100 minutes"):
        BillingSettings(_env_file=None, subscriptions={"a": {"name": "Pro", "minutes": 100}, "b": {"name": "Max", "minutes": 100}})
    with pytest.raises(ValidationError, match="both give unlimited minutes"):
        BillingSettings(_env_file=None,
            subscriptions={"a": {"name": "Pro", "minutes": "unlimited"}, "b": {"name": "Max", "minutes": "unlimited"}}
        )
    with pytest.raises(ValidationError, match="in both BILLING_PRODUCTS and BILLING_SUBSCRIPTIONS"):
        BillingSettings(_env_file=None, products={"a": 10}, subscriptions={"a": {"name": "Pro", "minutes": 100}})
    with pytest.raises(ValidationError):
        BillingSettings(_env_file=None, subscriptions={"a": {"name": "Pro"}})
    with pytest.raises(ValidationError):
        BillingSettings(_env_file=None, subscriptions={"a": {"name": "Pro", "minutes": 0}})
    with pytest.raises(ValidationError):
        BillingSettings(_env_file=None, subscriptions={"a": {"name": "  ", "minutes": 5}})
    with pytest.raises(ValidationError):
        BillingSettings(_env_file=None, subscriptions={"a": {"name": "Pro", "minutes": 5, "price": 3}})


def test_levels_follow_minutes_with_unlimited_highest():
    settings = BillingSettings(_env_file=None, subscriptions={
        "max": {"name": "Max", "minutes": "unlimited"},
        "big": {"name": "Big", "minutes": 300},
        "small": {"name": "Small", "minutes": 50},
    })
    assert settings.subscription_levels() == {"small": 1, "big": 2, "max": 3}
    assert settings.subscriptions["max"].unlimited


def test_subscriptions_are_read_from_the_environment(monkeypatch):
    from app import config

    monkeypatch.setenv(
        "BILLING_SUBSCRIPTIONS",
        '{"sub_pro":{"name":"Pro","minutes":100,"base_plan":"pro-monthly"},'
        '"sub_unlimited":{"name":"Unlimited","minutes":"unlimited"}}',
    )
    monkeypatch.setenv("WELCOME_MINUTES", "15")
    loaded = config.load_settings(env_file=None, secrets_dir=None)
    assert loaded.billing.subscriptions["sub_pro"].minutes == 100
    assert loaded.billing.subscriptions["sub_unlimited"].minutes is None
    assert loaded.billing.welcome_minutes == 15


# --- Periods ----------------------------------------------------------------------------------------

def test_a_subscription_replaces_the_free_minutes(subs):
    _, _, billing = subs
    billing.renew_monthly_minutes("user")
    assert balances(billing)["monthly_minutes"] == 10

    result = billing.record_subscription("user", sub())

    assert result == {"status": "started", "minutes": 100, "user_id": "user"}
    assert balances(billing) == {"minutes": 100, "monthly_minutes": 100, "paid_minutes": 0}
    status = billing.subscription_status("user")
    assert status["subscription"]["name"] == "Pro"
    assert status["subscription"]["level"] == 1
    assert status["subscription"]["auto_renewing"] is True
    assert status["unlimited"] is False
    assert_ledger_adds_up(billing)


def test_an_order_gives_its_minutes_once(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub())
    billing.reserve("user", "job-1", 30)
    billing.settle_success("job-1")

    again = billing.record_subscription("user", sub())

    assert again["status"] == "recorded"
    assert balances(billing)["monthly_minutes"] == 70
    assert_ledger_adds_up(billing)


def test_free_renewal_waits_while_a_subscription_period_runs(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub())
    # The free schedule would renew now, but the subscription's period runs.
    write(billing, "UPDATE users SET free_grant_at = free_grant_at - ?", (40 * DAY,))

    assert billing.renew_monthly_minutes("user") == 0
    assert balances(billing)["monthly_minutes"] == 100


def test_a_renewal_starts_a_new_period_and_unused_minutes_expire(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(order="GPA.1"))
    billing.reserve("user", "job-1", 40)
    billing.settle_success("job-1")

    renewed = billing.record_subscription("user", sub(order="GPA.1..0", days=60))

    assert renewed["minutes"] == 100
    assert balances(billing)["monthly_minutes"] == 100
    unused = billing.read("SELECT unused_minutes FROM subscription_periods WHERE order_id = 'GPA.1'")[0]
    assert unused["unused_minutes"] == 60
    assert_ledger_adds_up(billing)


def test_a_running_job_keeps_its_minutes_across_a_renewal(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(order="GPA.1"))
    billing.reserve("user", "job-1", 30)

    billing.record_subscription("user", sub(order="GPA.1..0", days=60))
    # 30 still held by the job, beside the new period's 100.
    assert balances(billing) == {"minutes": 100, "monthly_minutes": 100, "paid_minutes": 0}
    billing.settle_success("job-1")

    assert balances(billing)["monthly_minutes"] == 100
    assert_ledger_adds_up(billing)


def test_an_unrenewed_subscription_falls_back_to_free_minutes(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub())
    end_subscription_period(billing)

    assert billing.renew_monthly_minutes("user") == 10

    assert balances(billing)["monthly_minutes"] == 10
    assert billing.subscription_status("user")["subscription"] is None
    assert billing.read("SELECT unused_minutes FROM subscription_periods")[0]["unused_minutes"] == 100
    # The next free period follows the schedule from the subscription's end.
    assert billing.renew_monthly_minutes("user") == 0
    assert_ledger_adds_up(billing)


def test_a_cancelled_subscription_keeps_its_period_until_it_ends(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub())

    billing.record_subscription("user", sub(state="CANCELED", auto_renewing=False))

    status = billing.subscription_status("user")["subscription"]
    assert status["auto_renewing"] is False
    assert status["state"] == "CANCELED"
    assert balances(billing)["monthly_minutes"] == 100


def test_a_grace_period_keeps_the_plan_but_gives_nothing_until_paid(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(days=1))

    # Google tried to renew; the payment failed. latestSuccessfulOrderId
    # stays the paid one, and the expiry moves to the grace period's end.
    grace = billing.record_subscription("user", sub(state="IN_GRACE_PERIOD", days=3))

    assert grace["status"] == "recorded"
    period = billing.read("SELECT ends_at FROM subscription_periods")[0]
    assert period["ends_at"] >= int(time.time()) + 2 * DAY
    assert balances(billing)["monthly_minutes"] == 100

    # Paid at last: a new order.
    assert billing.record_subscription("user", sub(order="GPA.1..0", days=30))["minutes"] == 100


@pytest.mark.parametrize("state", ["ON_HOLD", "PAUSED", "EXPIRED", "PENDING"])
def test_a_subscription_without_payment_gives_nothing(subs, state):
    _, _, billing = subs
    billing.renew_monthly_minutes("user")

    result = billing.record_subscription("user", sub(state=state, days=-1 if state != "PENDING" else 30))

    assert result["minutes"] == 0
    assert billing.subscription_status("user")["subscription"] is None
    assert balances(billing)["monthly_minutes"] == 10


def test_an_account_hold_ends_the_running_period(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub())

    billing.record_subscription("user", sub(state="ON_HOLD", days=-0.01))

    assert billing.subscription_status("user")["subscription"] is None
    # Its minutes expire with the period, and free ones come instead.
    billing.renew_monthly_minutes("user")
    assert balances(billing)["monthly_minutes"] == 10
    assert_ledger_adds_up(billing)


def test_an_upgrade_replaces_the_old_subscription(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(token="old", order="GPA.1"))

    upgraded = billing.record_subscription(
        "user", sub(token="new", product="sub_unlimited", order="GPA.2", linked_token="old")
    )

    assert upgraded["status"] == "started"
    status = billing.subscription_status("user")
    assert status["unlimited"] is True
    assert status["subscription"]["level"] == 2
    assert status["unlimited_heavy_use"] is False
    old = billing.read("SELECT replaced_by FROM subscriptions WHERE purchase_token = 'old'")[0]
    assert old["replaced_by"] is not None
    # A late renewal report of the replaced one changes nothing.
    assert billing.record_subscription("user", sub(token="old", order="GPA.1..0"))["status"] == "recorded"
    assert billing.subscription_status("user")["unlimited"] is True
    assert_ledger_adds_up(billing)


def test_a_subscription_belongs_to_one_account(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub())

    with pytest.raises(SubscriptionOwned):
        billing.record_subscription("other", sub())
    with pytest.raises(SubscriptionOwned):
        billing.record_subscription("other", sub(token="token-2", account_tag=account_tag("user")))
    assert billing.subscription_status("other")["subscription"] is None


def test_an_unconfigured_product_gives_nothing(subs):
    _, _, billing = subs
    assert billing.record_subscription("user", sub(product="sub_retired"))["minutes"] == 0
    assert billing.subscription_status("user")["subscription"] is None


def test_a_deleted_account_gets_its_subscription_back_when_made_again(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(account_tag=account_tag("user")))
    billing.delete_user("user")
    assert billing.read("SELECT user_id FROM subscriptions")[0]["user_id"] == DELETED_USER_ID

    result = billing.record_subscription("user", sub(account_tag=account_tag("user")))

    # Its order was given once, to the deleted account; the plan comes back.
    assert result["status"] == "recorded"
    assert billing.subscription_status("user")["subscription"]["name"] == "Pro"
    # Another person cannot take it.
    with pytest.raises(SubscriptionOwned):
        billing.record_subscription("thief", sub(account_tag=account_tag("user")))


def test_subscriptions_to_check_back_off_after_expiry(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(token="far", days=40))
    billing.record_subscription("user", sub(token="soon", order="GPA.2", days=0.001))
    now = int(time.time())

    assert billing.subscriptions_to_check(now + 120) == ["soon"]
    billing.mark_subscription_checked("soon")
    assert billing.subscriptions_to_check(now + 30) == []
    # Long expired: read again at most every six hours, and for 90 days.
    assert billing.subscriptions_to_check(now + 30 * DAY) == ["soon"]
    assert billing.subscriptions_to_check(now + 140 * DAY) == []
    billing.end_subscription("soon")
    assert billing.subscriptions_to_check(now + 30 * DAY) == []


# --- Unlimited ---------------------------------------------------------------------------------

def test_unlimited_jobs_are_never_charged_nor_refused(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(product="sub_unlimited"))

    billing.reserve("user", "job-1", 40)
    billing.settle_success("job-1")
    assert billing.unlimited_heavy_use("user") is False
    # Past the heavy-use threshold, still accepted and free.
    billing.reserve("user", "job-2", 30)
    billing.settle_success("job-2")
    billing.reserve("user", "job-3", 500)

    assert balances(billing) == {"minutes": 0, "monthly_minutes": 0, "paid_minutes": 0}
    assert billing.unlimited_heavy_use("user") is True
    assert billing.subscription_status("user")["unlimited_heavy_use"] is True


def test_released_and_cancelled_unlimited_jobs_count_as_far_as_they_ran(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(product="sub_unlimited"))
    billing.reserve("user", "job-1", 50)
    billing.release("job-1")
    billing.reserve("user", "job-2", 50)
    billing.settle_cancellation("job-2", 10)

    used = billing.read("SELECT SUM(minutes) AS used FROM unlimited_usage")[0]["used"]
    assert used == 10
    assert billing.unlimited_heavy_use("user") is False
    # A released job can be queued again; one in use cannot.
    billing.reserve("user", "job-1", 50)
    with pytest.raises(ValueError):
        billing.reserve("user", "job-1", 5)


def test_heavy_use_counts_the_last_24_hours(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(product="sub_unlimited"))
    billing.reserve("user", "job-1", 60)
    assert billing.unlimited_heavy_use("user") is True
    write(billing, "UPDATE unlimited_usage SET at = at - ?", (DAY + 1,))

    assert billing.unlimited_heavy_use("user") is False


def test_after_unlimited_ends_jobs_are_charged_again(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(product="sub_unlimited"))
    end_subscription_period(billing)

    with pytest.raises(InsufficientMinutes):
        billing.reserve("user", "job-1", 30)
    billing.reserve("user", "job-2", 10)
    assert balances(billing)["minutes"] == 0


def test_only_unlimited_plans_have_heavy_use(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub())
    billing.reserve("user", "job-1", 90)
    assert billing.unlimited_heavy_use("user") is False
    assert billing.unlimited_heavy_use("nobody") is False


def test_a_refunded_past_order_takes_back_what_was_used(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(order="GPA.1"))
    billing.reserve("user", "job-1", 25)
    billing.settle_success("job-1")
    billing.record_subscription("user", sub(order="GPA.1..0", days=60))

    assert billing.void_purchase("token-1", "GPA.1") == ("user", 25)

    # The running period is not touched; its order was paid.
    assert balances(billing) == {"minutes": 75, "monthly_minutes": 100, "paid_minutes": -25}
    assert billing.subscription_status("user")["subscription"] is not None
    assert_ledger_adds_up(billing)


def test_a_refunded_unlimited_order_charges_its_jobs(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(product="sub_unlimited", order="GPA.U"))
    billing.reserve("user", "job-1", 30)
    billing.settle_success("job-1")
    billing.reserve("user", "job-2", 20)
    billing.release("job-2")

    assert billing.void_purchase("token-1", "GPA.U") == ("user", 30)

    assert balances(billing)["paid_minutes"] == -30
    assert billing.subscription_status("user")["unlimited"] is False
    with pytest.raises(InsufficientMinutes):
        billing.reserve("user", "job-3", 5)
    assert_ledger_adds_up(billing)


def test_a_refund_without_an_order_id_voids_the_latest_order(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(order="GPA.1"))
    assert billing.void_purchase("token-1") == ("user", 100)
    assert billing.void_purchase("unknown-token") is None


def test_a_refunded_product_is_still_voided_as_before(subs):
    _, _, billing = subs
    billing.credit_purchase("user", "starter", "product-token", "GPA.P")
    assert billing.void_purchase("product-token", "GPA.P") == ("user", 10)


# --- Crashes --------------------------------------------------------------------------------------

def test_a_crash_while_starting_a_period_changes_nothing(subs, monkeypatch):
    from app import billing as billing_module

    _, _, billing = subs
    billing.renew_monthly_minutes("user")

    def crash(*args, **kwargs):
        raise RuntimeError("power cut")

    monkeypatch.setattr(billing_module, "_log_minutes", crash)
    with pytest.raises(RuntimeError):
        billing.record_subscription("user", sub())
    monkeypatch.undo()

    assert balances(billing)["monthly_minutes"] == 10
    assert billing.read("SELECT COUNT(*) AS n FROM subscription_periods")[0]["n"] == 0
    # Reported again after the restart: given once.
    assert billing.record_subscription("user", sub())["minutes"] == 100
    assert billing.record_subscription("user", sub())["minutes"] == 0
    assert_ledger_adds_up(billing)


def test_a_crash_while_voiding_changes_nothing(subs, monkeypatch):
    from app import billing as billing_module

    _, _, billing = subs
    billing.record_subscription("user", sub(order="GPA.1"))

    def crash(*args, **kwargs):
        raise RuntimeError("power cut")

    monkeypatch.setattr(billing_module, "_log_minutes", crash)
    with pytest.raises(RuntimeError):
        billing.void_purchase("token-1", "GPA.1")
    monkeypatch.undo()

    assert balances(billing)["monthly_minutes"] == 100
    assert billing.void_purchase("token-1", "GPA.1") == ("user", 100)


# --- Welcome minutes ------------------------------------------------------------------------------

def test_welcome_minutes_are_given_once_per_person(subs):
    _, settings, billing = subs
    billing.renew_monthly_minutes("existing")
    settings.billing.welcome_minutes = 25

    billing.renew_monthly_minutes("user")
    billing.renew_monthly_minutes("user")

    assert balances(billing) == {"minutes": 35, "monthly_minutes": 10, "paid_minutes": 25}
    # Accounts made before are not given them.
    assert balances(billing, "existing")["paid_minutes"] == 0
    billing.delete_user("user")
    billing.renew_monthly_minutes("user")
    assert balances(billing)["paid_minutes"] == 0
    kinds = [row["kind"] for row in billing.read("SELECT kind FROM minute_ledger WHERE kind = 'welcome'")]
    assert kinds == ["welcome"]


def test_welcome_minutes_alone_create_the_account(subs):
    _, settings, billing = subs
    settings.billing.free_minutes = None
    settings.billing.welcome_minutes = 5

    billing.renew_monthly_minutes("user")

    assert balances(billing) == {"minutes": 5, "monthly_minutes": 0, "paid_minutes": 5}
    assert_ledger_adds_up(billing)


def test_welcome_minutes_come_with_a_first_purchase_too(subs):
    _, settings, billing = subs
    settings.billing.free_minutes = None
    settings.billing.welcome_minutes = 5

    billing.credit_purchase("user", "starter", "token", "GPA.1")

    assert balances(billing)["paid_minutes"] == 15


# --- Minutes for every account ----------------------------------------------------------------------

def test_credit_all_gives_every_account_once(subs):
    _, _, billing = subs
    for user in ("a", "b", "c"):
        billing.renew_monthly_minutes(user)
    billing.credit_purchase("d", "starter", "token", "GPA.1")
    billing.delete_user("d")

    first = billing.credit_all(7, "outage", "admin", "grant-1")
    again = billing.credit_all(7, "outage", "admin", "grant-1")

    assert first == {"grant_id": "grant-1", "repeated": False, "minutes": 7, "accounts": 3, "total": 21}
    assert again == {"grant_id": "grant-1", "repeated": True, "minutes": 7, "accounts": 3, "total": 21}
    for user in ("a", "b", "c"):
        assert balances(billing, user)["paid_minutes"] == 7
        assert_ledger_adds_up(billing, user)
    assert billing.read("SELECT COUNT(*) AS n FROM users WHERE user_id = ?", (DELETED_USER_ID,))[0]["n"] == 0
    audit = billing.read("SELECT actor, action, target, detail, reason FROM admin_actions")
    assert [dict(row) for row in audit] == [{
        "actor": "admin", "action": "users.credit_all", "target": "grant:grant-1",
        "detail": "+7 minutes to 3 accounts", "reason": "outage",
    }]
    with pytest.raises(ValueError):
        billing.credit_all(0, "nothing", "admin", "grant-2")


def test_a_crash_during_credit_all_gives_nobody_anything(subs, monkeypatch):
    from app import billing as billing_module

    _, _, billing = subs
    billing.renew_monthly_minutes("a")
    billing.renew_monthly_minutes("b")

    def crash(*args, **kwargs):
        raise RuntimeError("power cut")

    monkeypatch.setattr(billing_module, "_log_admin_action", crash)
    with pytest.raises(RuntimeError):
        billing.credit_all(5, "outage", "admin", "grant-1")
    monkeypatch.undo()

    assert balances(billing, "a")["paid_minutes"] == 0
    assert billing.read("SELECT COUNT(*) AS n FROM minute_ledger WHERE kind = 'admin'")[0]["n"] == 0
    assert billing.credit_all(5, "outage", "admin", "grant-1")["accounts"] == 2


# --- Google Play --------------------------------------------------------------------------------------

class FakeRequest:
    def __init__(self, result):
        self.result = result

    def execute(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def google_error(status):
    from googleapiclient.errors import HttpError

    return HttpError(types.SimpleNamespace(status=status, reason="error"), b"{}")


def rfc3339(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%S.123Z", time.gmtime(seconds))


def google_subscription(product="sub_pro", state="ACTIVE", days=30, order="GPA.1", tag=None, linked=None,
                        acknowledged=False):
    response = {
        "subscriptionState": f"SUBSCRIPTION_STATE_{state}",
        "latestOrderId": order,
        "acknowledgementState": "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED" if acknowledged
        else "ACKNOWLEDGEMENT_STATE_PENDING",
        "lineItems": [{
            "productId": product,
            "expiryTime": rfc3339(time.time() + days * DAY),
            "autoRenewingPlan": {"autoRenewEnabled": True},
            "offerDetails": {"basePlanId": "pro-monthly"},
            "latestSuccessfulOrderId": order,
        }],
    }
    if tag:
        response["externalAccountIdentifiers"] = {"obfuscatedExternalAccountId": tag}
    if linked:
        response["linkedPurchaseToken"] = linked
    return response


class FakeGooglePlay:
    """The Android Publisher API's subscription calls: subscriptions by
    token, the acknowledgements made, catalogue, and voided purchases."""

    def __init__(self):
        self.subscriptions = {}
        self.acknowledged = []
        self.acknowledge_error = None
        self.catalogue = []
        self.voided = []
        self.voided_arguments = []

    def purchases(self):
        return self

    def subscriptionsv2(self):
        return types.SimpleNamespace(get=lambda packageName, token: FakeRequest(
            self.subscriptions.get(token, google_error(410))
        ))

    def subscriptions_(self, packageName, subscriptionId, token, body):
        if self.acknowledge_error:
            return FakeRequest(self.acknowledge_error)
        self.acknowledged.append((subscriptionId, token))
        return FakeRequest({})

    def voidedpurchases(self):
        def listing(**arguments):
            self.voided_arguments.append(arguments)
            return FakeRequest({"voidedPurchases": self.voided})
        return types.SimpleNamespace(list=listing)

    def monetization(self):
        return types.SimpleNamespace(subscriptions=lambda: types.SimpleNamespace(
            list=lambda **arguments: FakeRequest({"subscriptions": self.catalogue})
        ))


@pytest.fixture
def google(subs, monkeypatch):
    from app import google_play

    client, settings, billing = subs
    settings.google_play.package_name = "com.example.piano"
    fake = FakeGooglePlay()
    # purchases().subscriptions() is a different resource from subscriptionsv2.
    fake.subscriptions_resource = types.SimpleNamespace(acknowledge=fake.subscriptions_)
    monkeypatch.setattr(google_play, "android_publisher", lambda config=None: fake)
    monkeypatch.setattr(google_play, "is_configured", lambda: True)
    monkeypatch.setattr(google_play, "synced_subscriptions", {
        "sub_pro": {"pro-monthly"}, "sub_unlimited": {"unlimited-monthly"},
    })
    original = FakeGooglePlay.purchases
    monkeypatch.setattr(FakeGooglePlay, "purchases", lambda self: types.SimpleNamespace(
        subscriptionsv2=self.subscriptionsv2,
        subscriptions=lambda: self.subscriptions_resource,
        voidedpurchases=self.voidedpurchases,
    ))
    assert original
    return client, settings, billing, fake


AUTH = {"Authorization": "Bearer person"}


def user_id_of(client):
    return client.get("/api/billing/balance", headers=AUTH).json()["user_id"]


def verify(client, token="token-1", product="sub_pro"):
    return client.post(
        "/api/billing/google-play/subscriptions/verify",
        json={"product_id": product, "purchase_token": token},
        headers=AUTH,
    )


def test_server_info_lists_the_plans_by_level(google):
    client, settings, _, _ = google
    settings.billing.welcome_minutes = 20

    info = client.get("/api/billing/server-info").json()

    assert info["subscriptions"] == [
        {"product_id": "sub_pro", "base_plan": "pro-monthly", "name": "Pro", "minutes_per_period": 100,
         "unlimited": False, "level": 1, "max_video_length_minutes": None},
        {"product_id": "sub_unlimited", "base_plan": "unlimited-monthly", "name": "Unlimited",
         "minutes_per_period": None, "unlimited": True, "level": 2, "max_video_length_minutes": None},
    ]
    assert info["welcome_minutes"] == 20
    assert "unlimited_daily_minutes" not in info


def test_server_info_offers_only_plans_active_in_google_play(google, monkeypatch):
    from app import google_play

    client, _, _, _ = google
    monkeypatch.setattr(google_play, "synced_subscriptions", {"sub_pro": {"other-plan"}, "sub_unlimited": set()})
    assert client.get("/api/billing/server-info").json()["subscriptions"] == []
    monkeypatch.setattr(google_play, "synced_subscriptions", None)
    assert client.get("/api/billing/server-info").json()["subscriptions"] == []


def test_catalogue_sync_reads_active_base_plans(google):
    from app import google_play

    _, _, _, fake = google
    fake.catalogue = [
        {"productId": "sub_pro", "basePlans": [{"basePlanId": "pro-monthly", "state": "ACTIVE"},
                                               {"basePlanId": "pro-yearly", "state": "INACTIVE"}]},
        {"productId": "sub_unlimited", "basePlans": [{"basePlanId": "unlimited-monthly", "state": "ACTIVE"}]},
    ]
    google_play.sync_subscriptions(fake)
    assert google_play.synced_subscriptions == {"sub_pro": {"pro-monthly"}, "sub_unlimited": {"unlimited-monthly"}}
    assert google_play.offered_subscriptions() == ["sub_pro", "sub_unlimited"]


def test_verifying_a_subscription_starts_and_acknowledges_it(google):
    client, _, _, fake = google
    user_id = user_id_of(client)
    fake.subscriptions["token-1"] = google_subscription(tag=account_tag(user_id))

    response = verify(client)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "started"
    assert body["granted_minutes"] == 100
    assert body["acknowledged"] is True
    assert body["balance"]["monthly_minutes"] == 100
    assert body["balance"]["subscription"]["name"] == "Pro"
    assert body["balance"]["subscription"]["minutes_per_period"] == 100
    assert fake.acknowledged == [("sub_pro", "token-1")]

    # Restoring it on another device gives nothing again.
    fake.subscriptions["token-1"] = google_subscription(tag=account_tag(user_id), acknowledged=True)
    again = verify(client).json()
    assert again["status"] == "recorded"
    assert again["granted_minutes"] == 0
    assert fake.acknowledged == [("sub_pro", "token-1")]


def test_a_failed_acknowledgement_is_reported_and_retried_by_the_refresh(google):
    from app import google_play

    client, _, billing, fake = google
    # Far from its renewal: only the missing acknowledgement brings it back.
    fake.subscriptions["token-1"] = google_subscription(days=30)
    fake.acknowledge_error = google_error(500)

    body = verify(client).json()

    assert body["status"] == "started"
    assert body["acknowledged"] is False
    assert billing.subscriptions_to_check(int(time.time()) + 30) == []
    fake.acknowledge_error = None
    google_play.refresh_subscriptions(billing, fake, now=int(time.time()) + 120)
    assert fake.acknowledged == [("sub_pro", "token-1")]
    # Acknowledged: not read again until its period ends.
    assert billing.subscriptions_to_check(int(time.time()) + 300) == []


def test_verification_refusals(google):
    client, _, _, fake = google

    assert verify(client, product="sub_retired").status_code == 400
    assert verify(client, token="missing").status_code == 400
    fake.subscriptions["broken"] = google_error(500)
    assert verify(client, token="broken").status_code == 502
    fake.subscriptions["other"] = google_subscription(tag=account_tag("someone else"))
    response = verify(client, token="other")
    assert response.status_code == 409
    assert response.json()["detail"]["error_code"] == "subscription_owned"
    no_auth = client.post(
        "/api/billing/google-play/subscriptions/verify", json={"product_id": "sub_pro", "purchase_token": "t"}
    )
    assert no_auth.status_code == 401


def test_verification_is_rate_limited_per_account(google):
    from app.api.routes import billing as billing_routes

    client, _, _, fake = google
    fake.subscriptions["token-1"] = google_subscription()
    for _ in range(billing_routes.VERIFY_LIMIT):
        assert verify(client).status_code == 200

    refused = verify(client)

    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) > 0


def test_verification_needs_google_play_billing(google):
    client, settings, _, _ = google
    settings.billing.providers = []
    assert verify(client).status_code in (401, 409)


def test_the_refresh_starts_renewals_and_ends_lapsed_subscriptions(google):
    from app import google_play

    client, _, billing, fake = google
    fake.subscriptions["token-1"] = google_subscription(days=0.001)
    verify(client)
    user_id = user_id_of(client)
    billing.reserve(user_id, "job-1", 60)
    billing.settle_success("job-1")

    fake.subscriptions["token-1"] = google_subscription(days=30, order="GPA.1..0", acknowledged=True)
    assert google_play.refresh_subscriptions(billing, fake, now=int(time.time()) + 120) == 1
    assert billing.balances(user_id)["monthly_minutes"] == 100

    # Google no longer knows the token.
    del fake.subscriptions["token-1"]
    write(billing, "UPDATE subscriptions SET expires_at = ?, checked_at = 0", (int(time.time()) - 60,))
    google_play.refresh_subscriptions(billing, fake)
    assert billing.read("SELECT state FROM subscriptions")[0]["state"] == "EXPIRED"


def test_a_network_failure_stops_the_refresh_to_try_again(google):
    from app import google_play

    client, _, billing, fake = google
    fake.subscriptions["token-1"] = google_subscription(days=0.001)
    verify(client)
    fake.subscriptions["token-1"] = OSError("network is unreachable")

    with pytest.raises(OSError):
        google_play.refresh_subscriptions(billing, fake, now=int(time.time()) + 120)


def test_voided_subscription_orders_are_read_and_taken_back(google):
    from app import google_play

    client, _, billing, fake = google
    fake.subscriptions["token-1"] = google_subscription()
    verify(client)
    user_id = user_id_of(client)
    fake.voided = [{"purchaseToken": "token-1", "orderId": "GPA.1", "voidedReason": 1}]

    assert google_play.sync_voided_purchases(billing, fake) == 1

    assert fake.voided_arguments[0]["type"] == 1
    assert billing.balances(user_id)["monthly_minutes"] == 0
    assert google_play.sync_voided_purchases(billing, fake) == 0


def test_rfc3339_times_with_any_fraction(google):
    from app import google_play

    assert google_play._timestamp("2026-01-01T00:00:00Z") == 1767225600
    assert google_play._timestamp("2026-01-01T00:00:00.1Z") == 1767225600
    assert google_play._timestamp("2026-01-01T00:00:00.123456789Z") == 1767225600
    assert google_play._timestamp(None) == 0


def test_balance_shows_an_unlimited_plan(google):
    client, _, _, fake = google
    fake.subscriptions["token-1"] = google_subscription(product="sub_unlimited")
    verify(client, product="sub_unlimited")

    balance = client.get("/api/billing/balance", headers=AUTH).json()

    assert balance["unlimited"] is True
    assert balance["unlimited_heavy_use"] is False
    assert "unlimited_minutes_left" not in balance
    assert balance["subscription"]["minutes_per_period"] is None
    assert balance["subscription"]["level"] == 2


def test_heavy_use_of_unlimited_runs_one_job_at_a_time_and_never_outsourced(google, monkeypatch):
    from app.outsource import routing

    client, settings, billing, fake = google
    settings.billing.unlimited_heavy_use_minutes = 3
    settings.limits.max_active_jobs_per_user = 5
    fake.subscriptions["token-1"] = google_subscription(product="sub_unlimited")
    assert verify(client, product="sub_unlimited").json()["status"] == "started"
    user_id = user_id_of(client)
    chosen = []
    original = routing.choose_backend

    def choose(redis, job_id, ensemble=False, outsource=True):
        chosen.append(outsource)
        return original(redis, job_id, ensemble, outsource=outsource)

    monkeypatch.setattr(routing, "choose_backend", choose)
    # The test video costs 2 minutes: two jobs reach the threshold of 3.
    for video in ("abc", "abd"):
        response = client.post(
            "/api/transcriptions", json={"source_url": f"https://www.youtube.com/watch?v={video}"}, headers=AUTH
        )
        assert response.status_code == 202, response.text
    # The job that reaches the threshold is the first kept off RunPod.
    assert chosen == [True, False]
    assert billing.unlimited_heavy_use(user_id) is True

    # Heavy use: the two still in progress hold the one place it has now.
    third = client.post("/api/transcriptions", json={"source_url": "https://www.youtube.com/watch?v=abe"}, headers=AUTH)
    assert third.status_code == 429
    assert "one at a time" in third.json()["detail"]
    assert client.get("/api/billing/balance", headers=AUTH).json()["unlimited_heavy_use"] is True

    # Once nothing runs, it is accepted, free, and kept off RunPod.
    from app import job_limits

    from app.api.routes import transcriptions as transcription_routes

    transcription_routes.redis.delete(job_limits.user_jobs_key(user_id))
    fourth = client.post("/api/transcriptions", json={"source_url": "https://www.youtube.com/watch?v=abf"}, headers=AUTH)
    assert fourth.status_code == 202, fourth.text
    assert chosen[-1] is False
    assert billing.balances(user_id)["monthly_minutes"] == 0


def test_admin_user_view_shows_the_subscription(subs):
    from app.admin import users

    _, _, billing = subs
    billing.record_subscription("user", sub())

    account = users.account("user")

    assert account["subscription"]["name"] == "Pro"
    assert account["subscriptions"][0]["product_id"] == "sub_pro"
    assert "purchase_token" not in account["subscriptions"][0]


def test_the_admin_web_page_may_read_every_column_but_the_tokens(subs):
    """A column added to these tables is granted to the page's roles too."""
    from app.billing import TOKEN_TABLES

    _, _, billing = subs
    for table, shown in TOKEN_TABLES.items():
        with billing._connect() as connection:
            if billing._postgres:
                rows = connection.execute(
                    "SELECT column_name AS name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = ?", (table,)
                ).fetchall()
            else:
                rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
        assert {row["name"] for row in rows} - {"purchase_token"} == set(shown), table


@pytest.mark.skipif(not POSTGRES_URL, reason="needs PIANO_TEST_POSTGRES_URL")
def test_the_admin_web_role_gives_minutes_to_all_and_never_reads_tokens(subs, monkeypatch, tmp_path):
    """The admin web page's read-write role may give every account minutes
    and cancel an unlimited job, and cannot read purchase tokens."""
    from pathlib import Path
    from urllib.parse import urlsplit, urlunsplit

    import psycopg

    from app.admin import users
    from app.billing import Billing
    from app.worker import tasks

    _, settings, billing = subs
    if not billing._postgres:
        pytest.skip("PostgreSQL only")
    secrets = Path(settings.secrets_dir) / "admin-web"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / "postgres-read-write").write_text("rw-secret", encoding="utf-8")
    owner = Billing()
    owner._create_schema()
    owner.record_subscription("user", sub(product="sub_unlimited"))
    owner.reserve("user", "job-1", 30)

    parts = urlsplit(POSTGRES_URL)
    role_url = urlunsplit((parts.scheme, f"admin-read-write:rw-secret@{parts.hostname}:{parts.port}",
                           parts.path, "", ""))
    settings.database.url = role_url
    page = Billing(create_schema=False)

    assert page.credit_all(3, "outage", "web:admin", "grant1")["accounts"] == 1
    assert page.undo_credit_all("grant1", "mistake", "web:admin")["taken"] == 3
    page.release("job-1")
    # The page shows a subscriber's account: every column it reads is granted.
    assert page.subscription_status("user")["unlimited"] is True
    assert owner.subscription_status("user")["unlimited_heavy_use"] is False
    owner.credit_purchase("user", "starter", "token-1", "GPA.1")
    monkeypatch.setattr(tasks, "billing", page)
    assert users.account("user")["purchases"][0]["origin"] == "sold"
    with psycopg.connect(role_url) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT purchase_token FROM subscriptions")
    with psycopg.connect(role_url) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("DELETE FROM unlimited_usage")
    with psycopg.connect(role_url) as connection:
        assert connection.execute("SELECT product_id FROM subscriptions").fetchall() == [("sub_unlimited",)]


@pytest.mark.skipif(not POSTGRES_URL, reason="needs PIANO_TEST_POSTGRES_URL")
def test_the_admin_web_role_may_make_every_change_the_page_offers(subs, monkeypatch):
    """Each change of the admin web page to the billing database, as its
    read-write role: a table missing from ADMIN_WEB_WRITES fails here."""
    from pathlib import Path
    from urllib.parse import urlsplit, urlunsplit

    import psycopg

    from app.admin import users
    from app.billing import Billing
    from app.worker import tasks

    _, settings, billing = subs
    if not billing._postgres:
        pytest.skip("PostgreSQL only")
    secrets = Path(settings.secrets_dir) / "admin-web"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / "postgres-read-write").write_text("rw-secret", encoding="utf-8")
    (secrets / "postgres-read-only").write_text("ro-secret", encoding="utf-8")
    owner = Billing()
    owner._create_schema()
    owner.credit_purchase("user", "starter", "token-1", "GPA.1")

    parts = urlsplit(POSTGRES_URL)

    def role_url(login):
        return urlunsplit((parts.scheme, f"{login}@{parts.hostname}:{parts.port}", parts.path, "", ""))

    settings.database.url = role_url("admin-read-write:rw-secret")
    page = Billing(create_schema=False)
    monkeypatch.setattr(tasks, "billing", page)

    # A title: given, replaced, and ended.
    who = "someone@example.com"
    users.set_grant(who, "Friend", "Thanks", False, "web:admin", "test")
    users.set_grant(who, "Unlimited", None, True, "web:admin", "test")
    assert (page.account_grant(who)["title"], page.account_grant(who)["unlimited"]) == ("Unlimited", 1)
    assert [row["title"] for row in users.find("user")] == [None]
    users.set_grant(who, None, None, False, "web:admin", "test", off=True)
    assert page.account_grant(who) is None

    page.adjust_minutes("user", 5, "test", "web:admin")
    assert page.set_developer("user", True, "web:admin", "test") is True
    notice = {"id": "notice", "content": "{}", "starts_at": int(time.time()) - 10, "ends_at": None}
    assert page.save_announcement(notice, "web:admin", "{}", "test", False, 10) is False
    assert page.save_announcement(notice, "web:admin", "{}", "test", True, 10) is True
    assert page.end_announcement("notice", "web:admin", "test") is True
    ad, images = {"id": "ad", "content": "{}"}, [("image", "image/png", b"data")]
    assert page.save_developer_ad(ad, images, "web:admin", "{}", "test", False, 10, 10) is False
    assert page.save_developer_ad(ad, images, "web:admin", "{}", "test", True, 10, 10) is True
    assert page.end_developer_ad("ad", "web:admin", "test") is True

    # Read-only mode may not give or end one.
    for change in ("INSERT INTO account_grants (email, unlimited, granted_at, granted_by) VALUES ('a@b.c', 1, 1, 'x')",
                   "UPDATE account_grants SET unlimited = 1", "DELETE FROM account_grants"):
        with psycopg.connect(role_url("admin-read-only:ro-secret")) as connection:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(change)


def test_undoing_a_grant_never_makes_a_balance_negative(subs):
    _, settings, billing = subs
    settings.billing.free_minutes = None
    for user in ("keeps", "spent", "partly", "running"):
        billing.credit_purchase(user, "starter", f"token-{user}", f"GPA.{user}")
    billing.credit_all(20, "outage", "admin", "grant1")
    # spent used everything; partly used 25 of its 30; running holds 28.
    billing.reserve("spent", "job-spent", 30)
    billing.settle_success("job-spent")
    billing.reserve("partly", "job-partly", 25)
    billing.settle_success("job-partly")
    billing.reserve("running", "job-running", 28)

    plan = billing.undo_credit_all_plan("grant1")
    assert (plan["accounts"], plan["granted"], plan["taken"], plan["kept"]) == (4, 80, 27, 53)

    result = billing.undo_credit_all("grant1", "given by mistake", "admin")

    assert result["taken"] == 27 and result["repeated"] is False
    assert {user: billing.balances(user)["paid_minutes"] for user in ("keeps", "spent", "partly", "running")} == {
        "keeps": 10, "spent": 0, "partly": 0, "running": 0,
    }
    billing.settle_success("job-running")
    assert billing.balances("running")["paid_minutes"] == 0
    for user in ("keeps", "spent", "partly", "running"):
        assert_ledger_adds_up(billing, user)
    # Once only.
    assert billing.undo_credit_all("grant1", "again", "admin")["repeated"] is True
    assert billing.balances("keeps")["paid_minutes"] == 10
    [grant] = billing.credit_all_grants()
    assert grant["grant_id"] == "grant1" and grant["undone_at"] is not None and grant["minutes"] == 20
    with pytest.raises(ValueError):
        billing.undo_credit_all_plan("unknown")


def test_admin_undo_of_a_grant(subs):
    from app.admin import users
    from app.admin.common import AdminError

    _, _, billing = subs
    billing.renew_monthly_minutes("a")
    given = users.credit_all(5, "admin", "outage", "g1")

    plan = users.credit_all_undo_plan(given["grant_id"])
    assert plan["taken"] == 5 and "take" not in plan
    with pytest.raises(AdminError, match="reason"):
        users.undo_credit_all("g1", "admin", None)
    assert users.undo_credit_all("g1", "admin", "mistake")["taken"] == 5
    with pytest.raises(AdminError, match="already undone"):
        users.credit_all_undo_plan("g1")
    with pytest.raises(AdminError, match="No grant"):
        users.credit_all_undo_plan("nope")


# --- Deferred changes of plan -------------------------------------------------------------

def test_a_deferred_downgrade_carries_the_period_on_and_gives_nothing_twice(subs):
    _, settings, billing = subs
    settings.billing.subscriptions = {**plans(), "sub_max": SubscriptionPlan(name="Max", minutes=300)}
    billing.record_subscription("user", sub(token="old", product="sub_max", order="GPA.1"))
    billing.reserve("user", "job-1", 100)
    billing.settle_success("job-1")

    # Google gives the change a new token at once, with an unpaid order
    # that carries Max on until the renewal into Pro.
    carried = billing.record_subscription("user", sub(
        token="new", product="sub_max", order="GPA.2", linked_token="old", deferred_product_id="sub_pro",
    ))

    assert carried["status"] == "recorded" and carried["minutes"] == 0
    assert balances(billing)["monthly_minutes"] == 200
    status = billing.subscription_status("user")["subscription"]
    assert (status["name"], status["next_product_id"], status["next_name"]) == ("Max", "sub_pro", "Pro")
    # Reported again, still nothing.
    billing.record_subscription("user", sub(
        token="new", product="sub_max", order="GPA.2", linked_token="old", deferred_product_id="sub_pro",
    ))
    assert balances(billing)["monthly_minutes"] == 200
    assert billing.renew_monthly_minutes("user") == 0

    # The renewal is paid as Pro: its period starts, Max's minutes expire.
    renewed = billing.record_subscription("user", sub(token="new", product="sub_pro", order="GPA.2..0",
                                                      linked_token="old"))
    assert renewed["minutes"] == 100
    status = billing.subscription_status("user")["subscription"]
    assert (status["name"], status["next_product_id"]) == ("Pro", None)
    assert balances(billing)["monthly_minutes"] == 100
    assert_ledger_adds_up(billing)


def test_refunding_an_order_takes_back_its_carried_period_too(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(token="old", product="sub_unlimited", order="GPA.1"))
    billing.reserve("user", "job-1", 20)
    billing.settle_success("job-1")
    billing.record_subscription("user", sub(
        token="new", product="sub_unlimited", order="GPA.2", linked_token="old", deferred_product_id="sub_pro",
    ))
    billing.reserve("user", "job-2", 15)
    billing.settle_success("job-2")
    assert billing.subscription_status("user")["unlimited"] is True

    # The unpaid carrying order has nothing to give back.
    assert billing.void_purchase("new", "GPA.2") is None
    assert billing.subscription_status("user")["unlimited"] is False
    # The paid one charges every job of the plan it paid for.
    assert billing.void_purchase("old", "GPA.1") == ("user", 35)
    assert balances(billing)["paid_minutes"] == -35
    assert_ledger_adds_up(billing)


def test_google_reports_the_deferred_plan(google):
    from app import google_play

    response = google_subscription(product="sub_unlimited")
    response["lineItems"].insert(0, {"productId": "sub_pro", "offerDetails": {"basePlanId": "pro-monthly"}})
    response["lineItems"][1]["deferredItemReplacement"] = {"productId": "sub_pro"}

    info = google_play.parse_subscription("token", response)

    assert (info.product_id, info.deferred_product_id) == ("sub_unlimited", "sub_pro")



# --- Longer videos for a plan -------------------------------------------------------------------

def test_a_plans_longer_video_limit_applies_to_its_subscribers_only(google, monkeypatch):
    from app.api.routes import billing as billing_routes
    from app.api.routes import transcriptions as transcription_routes

    client, settings, billing, fake = google

    def check_video(source_url, user_id=None, sender=None):
        # The site's answer, then the real length check.
        return billing_routes.CheckedVideo(
            billing_routes.ensure_allowed_length(130.0, user_id), {"title": "Long", "duration": 130}, time.time()
        )

    monkeypatch.setattr(transcription_routes, "check_video", check_video)
    monkeypatch.setattr(billing_routes, "check_video", check_video)
    settings.limits.max_video_length_minutes = 2  # the test video is 130 s
    settings.billing.subscriptions = {
        **plans(),
        "sub_unlimited": SubscriptionPlan(name="Unlimited", minutes="unlimited", base_plan="unlimited-monthly",
                                          max_video_length_minutes=5),
    }
    link = {"source_url": "https://www.youtube.com/watch?v=long"}

    refused = client.post("/api/transcriptions", json=link, headers=AUTH)
    assert refused.status_code == 413
    assert refused.json()["detail"]["error_code"] == "video_too_long"
    assert refused.json()["detail"]["max_video_length_minutes"] == 2
    assert client.get("/api/billing/balance", headers=AUTH).json()["max_video_length_minutes"] == 2
    offers = {offer["product_id"]: offer for offer in client.get("/api/billing/server-info").json()["subscriptions"]}
    assert (offers["sub_pro"]["max_video_length_minutes"], offers["sub_unlimited"]["max_video_length_minutes"]) == (None, 5)

    fake.subscriptions["token-1"] = google_subscription(product="sub_unlimited")
    verify(client, product="sub_unlimited")

    balance = client.get("/api/billing/balance", headers=AUTH).json()
    assert balance["max_video_length_minutes"] == 5
    assert balance["subscription"]["max_video_length_minutes"] == 5
    assert client.get("/api/billing/cost", params=link, headers=AUTH).status_code == 200
    assert client.post("/api/transcriptions", json=link, headers=AUTH).status_code == 202
    # An uploaded file's length is checked the same way.
    assert client.get("/api/billing/cost", params={"duration_seconds": 290}, headers=AUTH).status_code == 200
    assert client.get("/api/billing/cost", params={"duration_seconds": 310}, headers=AUTH).status_code == 413

    # When the plan ends, the general limit is back.
    end_subscription_period(billing, user_id_of(client))
    assert client.get("/api/billing/balance", headers=AUTH).json()["max_video_length_minutes"] == 2


def test_a_plan_limit_not_above_the_general_one_is_ignored_with_a_warning(google, caplog):
    from app import config

    client, settings, _, _ = google
    settings.limits.max_video_length_minutes = 120
    settings.billing.subscriptions = {
        "sub_pro": SubscriptionPlan(name="Pro", minutes=100, base_plan="pro-monthly", max_video_length_minutes=60),
        "sub_unlimited": SubscriptionPlan(name="Unlimited", minutes="unlimited", base_plan="unlimited-monthly",
                                          max_video_length_minutes=180),
    }

    warnings = config.configuration_warnings(settings, {})
    assert any("sub_pro's max_video_length_minutes (60) is not above MAX_VIDEO_LENGTH_MINUTES (120)" in warning
               for warning in warnings)
    assert not any("sub_unlimited" in warning for warning in warnings)
    offers = {offer["product_id"]: offer for offer in client.get("/api/billing/server-info").json()["subscriptions"]}
    assert offers["sub_pro"]["max_video_length_minutes"] is None
    # Logged at the API's start too.
    caplog.clear()
    config.log_configuration_warnings()
    assert "sub_pro's max_video_length_minutes" in caplog.text

    settings.limits.max_video_length_minutes = None
    assert any("sub_unlimited" in warning and "unlimited" in warning
               for warning in config.configuration_warnings(settings, {}))


def test_plans_read_their_video_limit_from_the_environment(monkeypatch):
    from app import config

    monkeypatch.setenv(
        "BILLING_SUBSCRIPTIONS",
        '{"sub_unlimited":{"name":"Unlimited","minutes":"unlimited","max_video_length_minutes":120}}',
    )
    loaded = config.load_settings(env_file=None, secrets_dir=None)
    assert loaded.billing.subscriptions["sub_unlimited"].max_video_length_minutes == 120
    with pytest.raises(ValidationError):
        BillingSettings(_env_file=None, subscriptions={"a": {"name": "A", "minutes": 5, "max_video_length_minutes": 0}})



# --- Found by review ---------------------------------------------------------------------------------

def test_a_refund_after_a_deferred_change_takes_back_only_what_was_used(subs):
    _, settings, billing = subs
    settings.billing.subscriptions = {**plans(), "sub_max": SubscriptionPlan(name="Max", minutes=300)}
    billing.record_subscription("user", sub(token="old", product="sub_max", order="GPA.1"))
    billing.reserve("user", "job-1", 50)
    billing.settle_success("job-1")
    billing.record_subscription("user", sub(token="new", product="sub_max", order="GPA.2", linked_token="old",
                                            deferred_product_id="sub_pro"))
    # The renewal into Pro expires the 250 left.
    billing.record_subscription("user", sub(token="new", product="sub_pro", order="GPA.2..0", linked_token="old"))

    assert billing.void_purchase("old", "GPA.1") == ("user", 50)
    assert balances(billing)["paid_minutes"] == -50
    assert_ledger_adds_up(billing)


def test_a_late_report_of_a_replaced_token_does_not_bring_its_period_back(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(token="old", order="GPA.1"))
    billing.record_subscription("user", sub(token="new", product="sub_unlimited", order="GPA.2", linked_token="old"))
    # A refresh read the old token before the upgrade, and writes after it.
    billing.record_subscription("user", sub(token="old", order="GPA.1"))
    ended = billing.read("SELECT ends_at FROM subscription_periods WHERE order_id = 'GPA.1'")[0]["ends_at"]
    assert ended <= int(time.time())
    # With the new plan refunded, the old one does not come back.
    billing.void_purchase("new", "GPA.2")
    assert billing.subscription_status("user")["subscription"] is None


def test_a_pending_payment_is_read_again_until_paid(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(state="PENDING", acknowledged=False))
    write(billing, "UPDATE subscriptions SET checked_at = checked_at - 120")

    assert billing.subscriptions_to_check() == ["token-1"]
    billing.record_subscription("user", sub(state="ACTIVE", acknowledged=True))
    assert billing.subscriptions_to_check() == []


def test_minutes_wait_for_googles_answer_just_after_the_period_ends(subs):
    _, _, billing = subs
    billing.record_subscription("user", sub(days=1))
    billing.reserve("user", "job-1", 30)
    billing.settle_success("job-1")
    # The period ended a minute ago; Google has not been read since.
    write(billing, "UPDATE subscription_periods SET ends_at = ?", (int(time.time()) - 60,))
    write(billing, "UPDATE subscriptions SET checked_at = ?", (int(time.time()) - 600,))

    assert billing.renew_monthly_minutes("user") == 0
    assert balances(billing)["monthly_minutes"] == 70
    # A grace period: the plan and its minutes stay.
    billing.record_subscription("user", sub(state="IN_GRACE_PERIOD", days=2))
    assert billing.subscription_status("user")["subscription"] is not None
    assert balances(billing)["monthly_minutes"] == 70
    assert_ledger_adds_up(billing)


def test_purchase_tokens_are_redacted_from_reports():
    from app.error_report import redact

    text = ("HttpError 400 when requesting https://androidpublisher.googleapis.com/androidpublisher/v3/applications/"
            "com.example/purchases/subscriptionsv2/tokens/abcDEF.AO-J1Ox_secret-token:acknowledge?alt=json returned")
    redacted = redact(text, [])
    assert "abcDEF" not in redacted and "secret-token" not in redacted
    assert "/tokens/" in redacted and ":acknowledge" in redacted


def test_a_test_subscription_is_told_from_sales_through_its_void(subs):
    _, _, billing = subs
    billing.record_subscription("tester", sub(token="t-token", order="GPA.T", origin="test"), "t@example.com")
    billing.record_subscription("buyer", sub(token="b-token", order="GPA.B"), "b@example.com")

    assert billing.void_subscription_order("t-token", "GPA.T")

    rows = {
        (row["user_id"], row["kind"], row["origin"])
        for row in billing.read("SELECT user_id, kind, origin FROM minute_ledger WHERE kind IN ('subscription', 'voided')")
    }
    assert ("tester", "subscription", "test") in rows and ("tester", "voided", "test") in rows
    assert ("buyer", "subscription", "sold") in rows
    assert not any(row[0] == "tester" and row[2] == "sold" for row in rows)


def test_marking_a_subscription_as_a_test_changes_no_balance(subs):
    _, _, billing = subs
    billing.record_subscription("buyer", sub(token="b-token", order="GPA.B"), "b@example.com")
    balance = billing.get_balance("buyer")

    assert billing.mark_subscription_origin("b-token", "test") is True
    assert billing.mark_subscription_origin("b-token", "test") is False

    assert billing.get_balance("buyer") == balance
    assert [row["origin"] for row in billing.read("SELECT origin FROM subscription_periods")] == ["test"]
    assert {row["origin"] for row in billing.read("SELECT origin FROM minute_ledger WHERE kind = 'subscription'")} == {"test"}


def test_the_report_counts_plans_apart_from_packs_and_tests(subs):
    from app.admin import report

    _, _, billing = subs
    billing.credit_purchase("packer", "starter", "p-token", "GPA.P")
    billing.record_subscription("buyer", sub(token="b-token", order="GPA.B"), "b@example.com")
    billing.record_subscription("tester", sub(token="t-token", order="GPA.T", origin="test"), "t@example.com")
    billing.record_subscription("other", sub(token="o-token", order="GPA.O"), "o@example.com")
    billing.void_subscription_order("o-token", "GPA.O")
    billing.void_subscription_order("t-token", "GPA.T")

    total = report.minutes(billing, 0, "%Y-%m-%d")["total"]

    # Packs: 10 sold, none voided. Plans: two real ones, one voided. Tests net to 0.
    assert total["purchase"] == 10 and total["voided"] == 0 and total["test"] == 0
    assert total["plans"] > 0 and total["plans"] == sum(
        row["minutes"] for row in billing.read("SELECT minutes FROM minute_ledger WHERE user_id = 'buyer' AND kind = 'subscription'")
    )
