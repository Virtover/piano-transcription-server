"""Developer ads: checked like announcements, stored with their images,
listed and served only to developers' accounts (app.developer_ads)."""
import pytest

from app import developer_ads
from app.admin import ads
from app.admin.__main__ import main as admin_main

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
JPEG = b"\xff\xd8\xff\xe0" + b"\x01" * 40
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x02" * 20


def bearer(user):
    return {"Authorization": f"Bearer {user}"}


def fields(**changes):
    base = {"id": "spin", "product": "Maxwell Spin Class", "headline": "Spin with us", "body": "Line one\nLine two",
            "cta": "Book", "font": "mono", "art": "coffee", "colors": ["#3A6FF7", "#8a4dff"]}
    base.update(changes)
    return base


@pytest.fixture
def developers(api_context):
    client, settings, billing = api_context
    settings.billing.providers = ["google_play"]
    settings.billing.free_minutes = 3
    settings.billing.free_minutes_period = "30d"
    for user in ("dev", "regular"):
        assert client.get("/api/billing/balance", headers=bearer(user)).status_code == 200
    assert billing.set_developer("dev", True, "test")
    return client, settings, billing


def test_an_ad_is_checked():
    item = developer_ads.check(fields())
    assert item["colors"] == ["#3a6ff7", "#8a4dff"] and item["body"] == "Line one\nLine two"
    assert developer_ads.check(fields(font=None, art=None, colors=None))["font"] == "random"

    for change, problem in [
        ({"id": "Bad ID"}, "ID"),
        ({"product": ""}, "product is required"),
        ({"headline": "x" * 81}, "at most 80"),
        ({"cta": "a\nb"}, "control or invisible"),
        ({"font": "comic-sans"}, "font is one of"),
        ({"art": "explosion"}, "art is one of"),
        ({"colors": ["red", "blue"]}, "two colours"),
        ({"images": ["a" * 64] * 2}, "twice"),
        ({"images": [f"{n:064x}" for n in range(7)]}, "at most 6"),
    ]:
        with pytest.raises(developer_ads.InvalidAd, match=problem):
            developer_ads.check(fields(**change))


def test_images_are_known_by_their_first_bytes():
    assert developer_ads.check_image(PNG)[1] == "image/png"
    assert developer_ads.check_image(JPEG)[1] == "image/jpeg"
    assert developer_ads.check_image(WEBP)[1] == "image/webp"
    assert developer_ads.check_image(b"GIF89a" + b"\x00" * 9)[1] == "image/gif"
    for data, problem in [(b"<svg></svg>", "PNG, JPEG"), (b"", "empty"), (PNG + b"\x00" * developer_ads.IMAGE_BYTES, "at most")]:
        with pytest.raises(developer_ads.InvalidAd, match=problem):
            developer_ads.check_image(data)


def test_only_developers_get_the_ads_and_their_images(developers):
    client, _, _ = developers
    item, images = ads.build(fields(), [PNG, JPEG])
    ads.add(item, images, replace=False, actor="chris")

    assert client.get("/api/developer/ads").status_code == 401
    assert client.get("/api/developer/ads", headers=bearer("regular")).status_code == 403
    listed = client.get("/api/developer/ads", headers=bearer("dev")).json()
    assert listed["version"] == 1
    [ad] = listed["ads"]
    assert ad["product"] == "Maxwell Spin Class" and ad["font"] == "mono" and len(ad["images"]) == 2

    url = f"/api/developer/ads/images/{ad['images'][0]}"
    assert client.get(url, headers=bearer("regular")).status_code == 403
    image = client.get(url, headers=bearer("dev"))
    assert image.content == PNG and image.headers["content-type"] == "image/png"
    assert "immutable" in image.headers["cache-control"]
    assert client.get("/api/developer/ads/images/" + "0" * 64, headers=bearer("dev")).status_code == 404
    assert client.get("/api/developer/ads/images/..%2Fsecret", headers=bearer("dev")).status_code == 404


def test_replacing_keeps_chosen_images_and_ending_hides_it(developers):
    client, _, billing = developers
    item, images = ads.build(fields(), [PNG, JPEG])
    ads.add(item, images, replace=False, actor="chris")
    kept = item["images"][1]

    from app.admin.common import AdminError
    with pytest.raises(AdminError, match="exists"):
        ads.add(item, images, replace=False, actor="chris")

    item, images = ads.build(fields(headline="New"), [WEBP], keep_images=[kept])
    assert ads.add_plan(item, images, replace=True)["new_images"][0]["media_type"] == "image/webp"
    assert ads.add(item, images, replace=True, actor="chris")["replaced"] is True
    [ad] = client.get("/api/developer/ads", headers=bearer("dev")).json()["ads"]
    assert ad["headline"] == "New" and ad["images"] == [kept, developer_ads.image_id(WEBP)]

    with pytest.raises(AdminError, match="No stored image"):
        ads.build(fields(), [], keep_images=["f" * 64])

    assert ads.end("spin", "chris")["changed"] is True
    assert client.get("/api/developer/ads", headers=bearer("dev")).json()["ads"] == []
    assert [entry["state"] for entry in ads.listing(ended=True)] == ["ended"]
    actions = [row["action"] for row in billing.read("SELECT action FROM admin_actions ORDER BY id")]
    assert actions[-3:] == ["ads.add", "ads.replace", "ads.end"]


def test_the_command_line_adds_lists_and_ends(developers, capsys):
    assert admin_main(["ads", "add", "--product", "Developer Fuel", "--headline", "Low on you?", "--body", "One cup",
                       "--cta", "Refuel", "--art", "coffee", "--yes", "--by", "chris"]) == 0
    assert admin_main(["ads"]) == 0
    output = capsys.readouterr().out
    assert "developer-fuel [shown]" in output and "drawing: coffee" in output
    assert admin_main(["ads", "end", "developer-fuel", "--yes", "--by", "chris"]) == 0
    assert ads.listing() == []


def test_apps_are_asked_to_show_an_ad_now(developers):
    from app.admin.common import AdminError
    from app.worker import tasks
    client, _, billing = developers
    url = "/api/developer/ads/show"
    assert client.get(url, headers=bearer("regular")).status_code == 403
    assert client.get(url, headers=bearer("dev")).json() == {"show": None}

    # One of the app's own; a random one is chosen here, the same for every app.
    ads.show("app", "coffee", "chris")
    first = client.get(url, headers=bearer("dev")).json()["show"]
    assert (first["source"], first["ad"]) == ("app", "coffee")
    assert 0 < tasks.redis.ttl("controls:developer_ad") <= developer_ads.SHOW_SECONDS
    ads.show("app", "random", "chris")
    second = client.get(url, headers=bearer("dev")).json()["show"]
    assert second["ad"] in developer_ads.APP_ADS and second["id"] != first["id"]

    # A stored one, while it has not ended.
    item, images = ads.build(fields(), [])
    ads.add(item, images, replace=False, actor="chris")
    ads.show("stored", "spin", "chris")
    assert client.get(url, headers=bearer("dev")).json()["show"]["ad"] == "spin"
    assert billing.read("SELECT action FROM admin_actions ORDER BY id DESC LIMIT 1")[0]["action"] == "ads.show"
    ads.end("spin", "chris")
    for source, ad, problem in [("stored", "spin", "has ended"), ("stored", "none", "No ad"),
                                ("app", "explosion", "own ads are"), ("web", "coffee", "source is")]:
        with pytest.raises(AdminError, match=problem):
            ads.show(source, ad, "chris")


def test_every_drawing_has_the_apps_own_ad():
    assert ("random", *developer_ads.APP_ADS) == developer_ads.ARTS


def test_the_command_line_asks_for_an_ad_now(developers, capsys):
    from app import controls
    from app.worker import tasks
    assert admin_main(["ads", "show", "--app", "prize", "--dry-run", "--by", "chris"]) == 0
    assert controls.developer_ad_to_show(tasks.redis) is None
    assert admin_main(["ads", "show", "--app", "prize", "--by", "chris"]) == 0
    assert controls.developer_ad_to_show(tasks.redis)["ad"] == "prize"
    assert "Asked for prize" in capsys.readouterr().out
    assert admin_main(["ads", "show", "--by", "chris"]) != 0


def test_texts_cannot_hide_or_reorder_what_is_shown():
    # A right-to-left override, a zero-width space, a line break in a headline.
    for name, value in [("headline", "Spin‮evil"), ("cta", "Bo​ok"), ("headline", "One\ntwo")]:
        with pytest.raises(developer_ads.InvalidAd, match="control or invisible"):
            developer_ads.check(fields(**{name: value}))
    assert developer_ads.check(fields(body="One\r\ntwo"))["body"] == "One\ntwo"


def test_stored_images_are_bounded(developers, monkeypatch):
    from app.admin.common import AdminError
    monkeypatch.setattr(developer_ads, "MAX_IMAGES_STORED", 1)
    item, images = ads.build(fields(), [PNG])
    ads.add(item, images, replace=False, actor="chris")

    item, images = ads.build(fields(id="other"), [JPEG])
    with pytest.raises(AdminError, match="the most kept"):
        ads.add(item, images, replace=False, actor="chris")
    # One already stored can be used again.
    item, images = ads.build(fields(id="again"), [], keep_images=[developer_ads.image_id(PNG)])
    assert ads.add(item, images, replace=False, actor="chris")["images"] == 1


def test_an_image_is_only_ever_an_image(developers):
    client, _, _ = developers
    item, images = ads.build(fields(), [PNG])
    ads.add(item, images, replace=False, actor="chris")
    image = client.get(f"/api/developer/ads/images/{item['images'][0]}", headers=bearer("dev"))
    assert "sandbox" in image.headers["content-security-policy"] and image.headers["x-content-type-options"] == "nosniff"
