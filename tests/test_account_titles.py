"""Account titles: what an administrator gives an account (python -m app.admin
user ... grant): a title the apps show on its balance, the reason shown with
it, and unlimited transcriptions, whose jobs are never charged and may be as
long as any plan allows. Titles work on servers without billing too."""
import pytest

from app.admin import users
from app.admin.__main__ import main
from app.admin.common import AdminError
from app.api.routes import billing as billing_routes
from app.config import SubscriptionPlan


def bearer(user):
    return {"Authorization": f"Bearer {user}"}


def submit(client, user, url="https://example.com/video"):
    return client.post("/api/transcriptions", headers=bearer(user), json={"source_url": url})


@pytest.fixture
def billed(api_context):
    client, settings, billing = api_context
    settings.billing.providers = ["google_play"]
    settings.billing.free_minutes = 3
    settings.billing.free_minutes_period = "30d"
    for user in ("friend", "regular"):
        assert client.get("/api/billing/balance", headers=bearer(user)).status_code == 200
    return client, settings, billing


def test_unlimited_transcriptions_are_never_charged(billed):
    client, _, billing = billed
    users.set_grant("friend@example.com", "Unlimited", "Thank you for testing", True, "test", "tester")

    for _ in range(3):  # each job costs 2 of the 3 minutes
        assert submit(client, "friend").status_code == 202
    assert submit(client, "regular").status_code == 202
    assert submit(client, "regular").status_code == 402

    balance = client.get("/api/billing/balance", headers=bearer("friend")).json()
    assert (balance["title"], balance["title_reason"], balance["granted_unlimited"]) == (
        "Unlimited", "Thank you for testing", True)
    assert balance["minutes"] == 3 and balance["developer"] is False
    assert client.get("/api/billing/balance", headers=bearer("regular")).json()["title"] is None


def test_a_title_alone_changes_no_charge(billed):
    client, _, _ = billed
    users.set_grant("friend", "Founder", None, False, "test", "thanks")

    assert submit(client, "friend").status_code == 202
    assert submit(client, "friend").status_code == 402
    balance = client.get("/api/billing/balance", headers=bearer("friend")).json()
    assert (balance["title"], balance["granted_unlimited"]) == ("Founder", False)


def test_the_users_list_shows_titles(billed, capsys):
    _, _, billing = billed
    billing.renew_monthly_minutes("mixed", "Mixed@Example.com")
    users.set_grant("friend", "Founder", None, False, "test", "thanks")
    users.set_grant("mixed", None, None, True, "test", "tester")

    found = {row["user_id"]: (row["title"], row["unlimited"]) for row in users.find("example")}
    assert found == {"friend": ("Founder", 0), "mixed": (None, 1), "regular": (None, 0)}
    assert main(["users", "find", "example"]) == 0
    output = capsys.readouterr().out
    assert "Title" in output and "Founder" in output and "unlimited" in output

    users.set_grant("friend", None, None, False, "test", "done", off=True)
    assert [row["title"] for row in users.find("friend")] == [None]


def test_a_grant_waits_for_an_account_not_made_yet(billed):
    client, _, billing = billed
    users.set_grant("Later@Example.com", "VIP", None, True, "test", "early supporter")

    assert client.get("/api/billing/balance", headers=bearer("later")).json()["granted_unlimited"] is True
    assert billing.never_charged("later")


def test_ending_a_grant_charges_again_and_is_audited(billed):
    client, _, billing = billed
    users.set_grant("friend", "Unlimited", None, True, "test", "tester")
    users.set_grant("friend", None, None, False, "test", "done", off=True)

    assert not billing.never_charged("friend")
    assert submit(client, "friend").status_code == 202
    assert submit(client, "friend").status_code == 402
    actions = [(row["action"], row["detail"]) for row in billing.read("SELECT action, detail FROM admin_actions ORDER BY id")]
    assert actions[-1] == ("user.grant", "off") and actions[-2][0] == "user.grant"


def test_deleting_the_account_ends_its_grant(billed):
    client, _, billing = billed
    users.set_grant("friend", "Unlimited", None, True, "test", "tester")
    assert client.delete("/api/account", headers=bearer("friend")).status_code == 204
    assert billing.account_grant("friend@example.com") is None


@pytest.mark.parametrize("title, shown, unlimited, message", [
    ("x" * 25, None, True, "at most 24"),
    ("Bad\x07", None, True, "control characters"),
    (None, "y" * 281, True, "at most 280"),
    (None, None, False, "Give a title"),
])
def test_a_grant_is_checked_before_it_is_stored(billed, title, shown, unlimited, message):
    _, _, billing = billed
    with pytest.raises(AdminError, match=message):
        users.set_grant("friend", title, shown, unlimited, "test", "reason")
    assert billing.account_grant("friend@example.com") is None


def test_a_grant_needs_an_account_or_an_email_and_a_reason(billed):
    with pytest.raises(AdminError, match="nor an email"):
        users.set_grant("nobody", "VIP", None, True, "test", "reason")
    with pytest.raises(AdminError, match="reason"):
        users.set_grant("friend", "VIP", None, True, "test", None)


def test_unlimited_and_developers_get_the_longest_video_any_plan_allows(billed):
    client, settings, billing = billed
    settings.limits.max_video_length_minutes = 2  # the test video is 130 s
    settings.billing.subscriptions = {
        "sub_pro": SubscriptionPlan(name="Pro", minutes=100, base_plan="pro-monthly", max_video_length_minutes=3),
        "sub_max": SubscriptionPlan(name="Max", minutes="unlimited", base_plan="max-monthly", max_video_length_minutes=5),
    }
    assert client.get("/api/billing/balance", headers=bearer("regular")).json()["max_video_length_minutes"] == 2

    users.set_grant("friend", "Unlimited", None, True, "test", "tester")
    billing.set_developer("regular", True, "test")
    for user in ("friend", "regular"):
        assert client.get("/api/billing/balance", headers=bearer(user)).json()["max_video_length_minutes"] == 5

    # A title alone gives no longer videos.
    users.set_grant("friend", "Founder", None, False, "test", "title only")
    assert client.get("/api/billing/balance", headers=bearer("friend")).json()["max_video_length_minutes"] == 2


def test_the_title_on_a_server_without_billing(api_context):
    client, settings, billing = api_context
    assert not settings.billing.enabled
    billing.set_account_grant("friend@example.com", "DEV", "Built this", True, "test", "dev")

    assert client.get("/api/account/title", headers=bearer("friend")).json() == {
        "title": "DEV", "title_reason": "Built this", "granted_unlimited": True}
    assert client.get("/api/account/title", headers=bearer("other")).json()["title"] is None
    assert client.get("/api/account/title").json()["title"] is None
    assert client.get("/api/account/title", headers=bearer("invalid")).status_code == 401


def test_the_title_unknown_is_not_the_title_none(api_context, monkeypatch):
    client, _, billing = api_context

    def broken(email):
        raise OSError("database down")

    monkeypatch.setattr(billing, "account_grant", broken)
    monkeypatch.setattr(billing_routes.billing, "account_grant", broken)
    response = client.get("/api/account/title", headers=bearer("friend"))
    assert response.status_code == 503


def test_the_title_without_sign_in_set_up(api_context):
    client, settings, _ = api_context
    settings.auth.client_ids = []
    assert client.get("/api/account/title", headers=bearer("friend")).json()["title"] is None


def test_the_admin_command_gives_and_ends_a_title(billed, capsys):
    _, _, billing = billed
    code = main(["user", "friend@example.com", "grant", "--title", "Unlimited", "--shown-reason", "Thanks!",
                 "--unlimited", "--reason", "tester", "--yes"])
    out = capsys.readouterr().out
    assert code in (0, None) and "Unlimited" in out and "grant off" in out
    assert billing.account_grant("friend@example.com")["unlimited"] == 1

    main(["user", "friend@example.com"])
    assert "TITLE: Unlimited (Thanks!)" in capsys.readouterr().out

    main(["user", "friend@example.com", "grant", "off", "--reason", "done", "--yes"])
    assert billing.account_grant("friend@example.com") is None


def test_the_support_message_is_the_servers_own_or_none(api_context):
    client, settings, _ = api_context
    assert client.get("/api/billing/server-info").json()["support_message"] is None
    settings.billing.support_message = "  Kept free by kind people. Thank you!  "
    assert client.get("/api/billing/server-info").json()["support_message"] == "Kept free by kind people. Thank you!"
    settings.billing.support_message = "   "
    assert client.get("/api/billing/server-info").json()["support_message"] is None


@pytest.mark.parametrize("error", ["sqlite", "postgres"])
def test_a_database_that_cannot_be_reached_is_unavailable_not_a_crash(billed, monkeypatch, error):
    import sqlite3

    import psycopg

    client, _, billing = billed

    def unreachable(*args, **kwargs):
        if error == "sqlite":
            raise sqlite3.OperationalError("unable to open database file")
        raise psycopg.OperationalError("[Errno -3] Temporary failure in name resolution")

    monkeypatch.setattr(billing, "_connect", unreachable)
    monkeypatch.setattr(billing_routes.billing, "_connect", unreachable)
    response = client.get("/api/billing/balance", headers=bearer("friend"))
    assert response.status_code == 503
    assert response.json()["detail"]["error_code"] == "database_unavailable"
    assert response.headers["Retry-After"] == "5"
