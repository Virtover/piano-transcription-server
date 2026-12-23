"""`billing`: minutes sold, given free, and used per day or month, negative
balances, the voided-purchases sync, and the time jobs ran remotely."""

import time

from app import google_play, stripe_billing
from app.billing import LEDGER_KINDS, LEDGER_SINCE_KEY, ORIGIN_SINCE_KEY, SOLD
from app.admin.common import AdminError, ago, audit, billing_enabled, parse_duration, print_json, table, when
from app.config import settings
from app.worker import tasks

PERIOD_FORMATS = {"day": "%Y-%m-%d", "month": "%Y-%m"}
# Column order. Used and voided minutes are shown as positive numbers;
# changes by hand go both ways and keep their sign.
COLUMNS = (
    ("purchase", "Sold"), ("plans", "Plans"), ("free", "Free"), ("used", "Used"), ("expired", "Expired"), ("voided", "Voided"),
    ("admin", "By hand"), ("test", "Test"),
)
# Test and promo purchases are no sales: what their purchase, subscription,
# and voided entries add up to is counted under "test" and "promo", so that
# "Sold" and "Voided" are those of real purchases only.
# "Plans" are the minutes real subscriptions gave, net of their voids, which
# the ledger tells from packs' by their note, the order of a subscription period.
ORIGIN_KINDS = {"purchase", "subscription", "voided", "plan_voided"}
KEYS = (*(kind for kind in LEDGER_KINDS if kind != "subscription"), "plans", "test", "promo")
SIGNED = {"admin", "test", "promo", "plans"}
NEGATIVE_SHOWN = 10


# --- Data ---------------------------------------------------------------------

def billing_report(since: float = 30 * 86400, per: str = "day", remote_price_per_hour: float | None = None) -> dict:
    """The report for the last `since` seconds, grouped per day or month in
    UTC. Ledger minutes keep their sign: used and voided are negative.
    minutes, negative_balances, and voided_synced_at are None without billing;
    voided_synced_at is also None before the first sync."""
    start = time.time() - since
    period = PERIOD_FORMATS[per]
    billing = tasks.billing
    report = {
        "since": start,
        "per": per,
        "billing": billing_enabled(),
        "minutes": None,
        "negative_balances": None,
        "voided_synced_at": None,
        "stripe_synced_at": None,
        "jobs": job_time(billing, start, period, remote_price_per_hour),
    }
    if billing_enabled():
        report["minutes"] = minutes(billing, start, period)
        report["negative_balances"] = negative_balances(billing)
        if settings.billing.google_play:
            synced_until = billing.get_state(google_play.VOIDED_SYNCED_UNTIL)
            report["voided_synced_at"] = int(synced_until) / 1000 if synced_until else None
        if settings.billing.stripe:
            synced_until = billing.get_state(stripe_billing.EVENTS_SYNCED_UNTIL)
            report["stripe_synced_at"] = int(synced_until) if synced_until else None
    return report


def minutes(billing, start: float, period: str) -> dict:
    expression = (
        "to_char(to_timestamp(at) AT TIME ZONE 'UTC', 'YYYY-MM-DD')"
        if period == "%Y-%m-%d" else
        "to_char(to_timestamp(at) AT TIME ZONE 'UTC', 'YYYY-MM')"
    ) if getattr(billing, "_postgres", False) else "strftime(?, at, 'unixepoch')"
    parameters = (int(start),) if getattr(billing, "_postgres", False) else (period, int(start))
    rows = billing.read(
        f"SELECT {expression} AS period, "
        "CASE WHEN kind = 'voided' AND EXISTS (SELECT 1 FROM subscription_periods p WHERE p.order_id = minute_ledger.note) "
        "THEN 'plan_voided' ELSE kind END AS kind, origin, SUM(minutes) AS minutes "
        "FROM minute_ledger WHERE at >= ? GROUP BY period, 2, origin ORDER BY period",
        parameters,
    )
    periods: dict[str, dict] = {}
    for row in rows:
        values = periods.setdefault(row["period"], {"period": row["period"], **dict.fromkeys(KEYS, 0)})
        if row["origin"] != SOLD and row["kind"] in ORIGIN_KINDS:
            key = row["origin"]
        else:
            key = "plans" if row["kind"] in ("subscription", "plan_voided") else row["kind"]
        values[key] += int(row["minutes"])
    recorded_since = billing.get_state(LEDGER_SINCE_KEY)
    told_since = billing.get_state(ORIGIN_SINCE_KEY)
    return {
        "periods": list(periods.values()),
        "total": {kind: sum(values[kind] for values in periods.values()) for kind in KEYS},
        # When balance changes started being recorded; none before is counted.
        "recorded_since": int(recorded_since) if recorded_since else None,
        # When test and promo purchases started being told from sales; older
        # ones count as sold unless `billing mark-tests` found them.
        "tests_told_since": int(told_since) if told_since else None,
    }


def negative_balances(billing) -> dict:
    rows = billing.read("SELECT user_id, email, minutes FROM users WHERE minutes < 0 ORDER BY minutes")
    return {
        "count": len(rows),
        "owed_minutes": -sum(row["minutes"] for row in rows),
        "users": [dict(row) for row in rows[:NEGATIVE_SHOWN]],
    }


def job_time(billing, start: float, period: str, price_per_hour: float | None) -> dict:
    expression = (
        "to_char(to_timestamp(created_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD')"
        if period == "%Y-%m-%d" else
        "to_char(to_timestamp(created_at) AT TIME ZONE 'UTC', 'YYYY-MM')"
    ) if getattr(billing, "_postgres", False) else "strftime(?, created_at, 'unixepoch')"
    parameters = (int(start),) if getattr(billing, "_postgres", False) else (period, int(start))
    rows = billing.read(
        f"SELECT {expression} AS period, backend, COUNT(*) AS jobs, "
        "SUM(finished_at - started_at) AS seconds FROM job_diagnostics "
        "WHERE created_at >= ? AND status = 'completed' AND started_at IS NOT NULL AND finished_at IS NOT NULL "
        "GROUP BY period, backend ORDER BY period",
        parameters,
    )
    periods = []
    remote_seconds = 0.0
    for row in rows:
        # PostgreSQL sums integers as numeric, which psycopg reads as Decimal.
        seconds = float(row["seconds"] or 0)
        cost = None
        if row["backend"] == "remote":
            remote_seconds += seconds
            if price_per_hour is not None:
                cost = seconds / 3600 * price_per_hour
        periods.append({"period": row["period"], "backend": row["backend"], "jobs": row["jobs"], "seconds": seconds, "remote_cost": cost})
    return {
        "periods": periods,
        "remote_seconds": remote_seconds,
        "remote_price_per_hour": price_per_hour,
        "remote_cost": remote_seconds / 3600 * price_per_hour if price_per_hour is not None else None,
        # How far back job records go.
        "records_kept_seconds": settings.jobs.diagnostics_retention,
    }


# --- Marking old tests ----------------------------------------------------------

PURCHASE_CURSOR = "mark_tests_purchases"
SUBSCRIPTION_CURSOR = "mark_tests_subscriptions"
MARK_LIMIT = 100


def mark_tests(limit: int = MARK_LIMIT, restart: bool = False, dry_run: bool = False, service=None) -> dict:
    """Ask Google Play again about up to `limit` stored product purchases
    and `limit` subscriptions that still count as sold, and count the test
    and promo ones as such, in the purchases and in their ledger entries.
    Changes no balance. A purchase or subscription Google no longer knows
    stays sold. A later run goes on after the last one checked (kept in
    billing_state; restart starts again); repeating a finished one changes
    nothing. `done` is true when both lists are through."""
    from app.billing import PROMO, SOLD, TEST

    if not billing_enabled() or not settings.billing.google_play:
        raise AdminError("Google Play billing is off, so there is nothing to ask Google about")
    billing = tasks.billing
    if restart:
        for key in (PURCHASE_CURSOR, SUBSCRIPTION_CURSOR):
            billing.set_state(key, "")
    service = service or google_play.android_publisher()
    package = settings.google_play.package_name
    result = {"checked": 0, "tests": 0, "promos": 0, "unknown": 0, "failed": 0, "subscription_tests": 0, "done": False}
    purchases = billing.google_purchases_after(billing.get_state(PURCHASE_CURSOR) or "", limit)
    for product_id, token in purchases:
        try:
            response = service.purchases().products().get(
                packageName=package, productId=product_id, token=token
            ).execute()
        except Exception as error:
            if google_play.is_gone(error):
                result["unknown"] += 1
            elif google_play.is_network_error(error):
                raise AdminError("Google Play could not be reached; run the command again to go on") from error
            else:
                result["failed"] += 1
            origin = SOLD
        else:
            origin = google_play.purchase_origin(response)
        result["checked"] += 1
        if origin != SOLD:
            result["tests" if origin == TEST else "promos"] += 1
            if not dry_run:
                billing.mark_purchase_origin(product_id, token, origin)
        if not dry_run:
            billing.set_state(PURCHASE_CURSOR, token)
    subscriptions = billing.google_subscriptions_after(billing.get_state(SUBSCRIPTION_CURSOR) or "", limit)
    for key, token in subscriptions:
        try:
            info = google_play.read_subscription(service, token)
        except Exception as error:
            if google_play.is_gone(error):
                result["unknown"] += 1
            elif google_play.is_network_error(error):
                raise AdminError("Google Play could not be reached; run the command again to go on") from error
            else:
                result["failed"] += 1
        else:
            if info.origin == TEST:
                result["subscription_tests"] += 1
                if not dry_run:
                    billing.mark_subscription_origin(token, TEST)
        result["checked"] += 1
        if not dry_run:
            billing.set_state(SUBSCRIPTION_CURSOR, key)
    result["done"] = len(purchases) < limit and len(subscriptions) < limit
    return result


def run_mark_tests(args) -> None:
    result = mark_tests(args.limit, args.restart, args.dry_run)
    if args.json:
        print_json({"dry_run": args.dry_run, "result": result})
        return
    print(
        f"Asked Google about {result['checked']} purchases and subscriptions: {result['tests']} test and "
        f"{result['promos']} promo purchases and {result['subscription_tests']} test subscriptions found"
        f"{' (dry run: nothing changed)' if args.dry_run else ''}; {result['unknown']} that Google no longer "
        f"knows stay sold, {result['failed']} could not be read."
    )
    print("Done: every stored purchase was checked." if result["done"]
          else "More are left: run the command again to go on.")
    if args.dry_run and not result["done"]:
        print("A dry run keeps no place: its next run asks about the same ones.")
    audit_note = None if args.dry_run else (result["tests"] + result["promos"] + result["subscription_tests"])
    if audit_note:
        audit(args.by, "billing mark-tests", None, f"{audit_note} marked", args.reason)


# --- Command line -------------------------------------------------------------

def shown(kind: str, minutes: int) -> str:
    return f"{minutes:+d}" if kind in SIGNED and minutes else str(abs(minutes))


def users(count: int) -> str:
    return f"{count} user" if count == 1 else f"{count} users"


def run(args) -> None:
    report = billing_report(parse_duration(args.since, "--since"), args.per, args.remote_price_per_hour)
    if args.json:
        print_json(report)
        return
    print(f"Since {when(report['since'])}, per {report['per']} (UTC)\n")
    if not report["billing"]:
        print("Billing is off (BILLING_PROVIDERS=[]): no minutes are sold or used.\n")
    else:
        render_minutes(report)
        render_negative(report["negative_balances"])
        if settings.billing.google_play:
            synced_at = report["voided_synced_at"]
            if synced_at is None:
                print("Voided purchases: never synced; the API syncs them when it starts and then regularly\n")
            else:
                print(f"Voided purchases: last synced {ago(synced_at)} ({when(synced_at)})\n")
        if settings.billing.stripe:
            synced_at = report["stripe_synced_at"]
            print("Stripe events: never synced; the API reads them when it starts and then regularly\n"
                  if synced_at is None else f"Stripe events: read up to {ago(synced_at)} ({when(synced_at)})\n")
    render_jobs(report["jobs"])


def render_minutes(report: dict) -> None:
    data = report["minutes"]
    print("Minutes")
    if not data["periods"]:
        print("  No balance changes in this time.")
    else:
        body = [[values["period"], *[shown(kind, values[kind]) for kind, _ in COLUMNS]] for values in data["periods"]]
        body.append(["Total", *[shown(kind, data["total"][kind]) for kind, _ in COLUMNS]])
        print(table(["Period", *[title for _, title in COLUMNS]], body))
    if data["recorded_since"] and data["recorded_since"] > report["since"]:
        print(f"  Balance changes are recorded from {when(data['recorded_since'])}; earlier ones are not in this report.")
    if data["tests_told_since"] and data["tests_told_since"] > report["since"]:
        print(f"  Test purchases are told from sales since {when(data['tests_told_since'])}; earlier ones count as sold "
              "(`billing mark-tests` asks Google again).")
    if data["total"]["promo"]:
        print(f"  Promo codes and rewards (not sales, not tests): {data['total']['promo']} minutes, in no column above.")
    print()


def render_negative(data: dict) -> None:
    if not data["count"]:
        print("Negative balances: none\n")
        return
    print(f"Negative balances: {users(data['count'])}, owing {data['owed_minutes']} minutes after refunds or chargebacks")
    print(table(["User", "Minutes"], [[row["email"] or row["user_id"], row["minutes"]] for row in data["users"]]))
    if data["count"] > len(data["users"]):
        print(f"  and {data['count'] - len(data['users'])} more")
    print()


def render_jobs(data: dict) -> None:
    price = data["remote_price_per_hour"]
    print("Completed jobs and their run time")
    if not data["periods"]:
        print("  None in this time.")
    else:
        body = []
        for row in data["periods"]:
            line = [row["period"], row["backend"] or "-", row["jobs"], f"{row['seconds'] / 3600:.2f}"]
            if price is not None:
                line.append(f"{row['remote_cost']:.2f}" if row["remote_cost"] is not None else "-")
            body.append(line)
        headers = ["Period", "Backend", "Jobs", "Hours"]
        if price is not None:
            headers.append("Remote cost")
        print(table(headers, body))
        if price is not None:
            print(f"  Estimated remote cost: {data['remote_cost']:.2f} at {price:g} per hour.")
    print(
        "  Run time is from start to finish, including the download, so it overstates the time a remote GPU is billed. "
        f"Job records are kept for {data['records_kept_seconds'] / 86400:g} days (JOB_DIAGNOSTICS_RETENTION)."
    )
