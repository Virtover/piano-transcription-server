"""Developer ads: the made-up full-screen ads a developer's app shows at
random moments, besides its own. Written by `app/admin/ads.py` (the admin
web page), read by `GET /api/developer/ads`. Never shown to anyone but a
developer's account.

An ad is texts, a font, two colours, and its banner: built-in drawings of
the app, chosen or random, or images uploaded with it, several of which the
app shows in turn. Images are kept in the billing database by the SHA-256 of
their bytes, so the same image is stored once and an app caches it forever.
"""

import hashlib
import json
import re
import unicodedata

from app.announcements import id_from_title as _id_from_title


class InvalidAd(ValueError):
    pass


ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
IMAGE_ID_PATTERN = re.compile(r"[0-9a-f]{64}")
COLOR_PATTERN = re.compile(r"#[0-9a-fA-F]{6}")
# What the app can draw them in: its two bundled fonts and Android's families.
FONTS = ("random", "display", "letter", "sans", "serif", "mono", "cursive")
# The app's built-in drawings (IdleAds.kt's AdArtKind, by name), or random.
ARTS = (
    "random", "lonely_piano", "whole_rest", "server_log", "gpu_album", "statue",
    "metronome", "spin_class", "newspaper", "coffee", "prize",
)
# The app's own ads (IdleAds.kt's idleAds), each known by its drawing, with its product.
APP_ADS = {
    "lonely_piano": "Lonely Piano Rescue",
    "whole_rest": "Silence Edition™",
    "server_log": "Server Logs Premium",
    "gpu_album": "GPU Fan Noise, Vol. 1",
    "statue": "Statue Pro",
    "metronome": "Metronome Plus",
    "spin_class": "Maxwell Spin Class",
    "newspaper": "The Daily Keys",
    "coffee": "Developer Fuel",
    "prize": "Piano Weave: 2137 tokens",
}
# How long apps are asked to show an ad now; they ask every few seconds while open.
SHOW_SECONDS = 120
LENGTHS = {"product": 40, "headline": 80, "body": 300, "cta": 24}
MAX_IMAGES = 6
IMAGE_BYTES = 1024 * 1024
# What the app decodes; recognised by their first bytes, never by a name.
IMAGE_TYPES = {"image/png": (b"\x89PNG\r\n\x1a\n",), "image/jpeg": (b"\xff\xd8\xff",), "image/gif": (b"GIF87a", b"GIF89a")}
MAX_ACTIVE = 30
MAX_STORED = 200
# Images are only ever added (each by its hash, never changed): this bounds them.
MAX_IMAGES_STORED = 300
CONTENT_FIELDS = ("product", "headline", "body", "cta", "font", "colors", "art", "images")


def id_from_product(product: str) -> str:
    base = _id_from_title(product)
    return "ad" if base == "announcement" else base


def check_id(value) -> str:
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise InvalidAd("An ad's ID is lowercase letters, digits, and hyphens, at most 64")
    return value


def check_image_id(value) -> str:
    if not isinstance(value, str) or not IMAGE_ID_PATTERN.fullmatch(value):
        raise InvalidAd(f"{value!r} is not an image's ID")
    return value


def image_type(data: bytes) -> str:
    """The image's media type from its first bytes, or InvalidAd."""
    for media_type, signatures in IMAGE_TYPES.items():
        if any(data.startswith(signature) for signature in signatures):
            return media_type
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise InvalidAd("Images must be PNG, JPEG, WebP, or GIF")


def image_id(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_image(data: bytes) -> tuple[str, str]:
    """(ID, media type) of an uploaded image, or InvalidAd."""
    if not data:
        raise InvalidAd("An image is empty")
    if len(data) > IMAGE_BYTES:
        raise InvalidAd(f"Each image may be at most {IMAGE_BYTES // 1024} KiB")
    return image_id(data), image_type(data)


def _text(item: dict, name: str) -> str:
    value = item.get(name)
    if not isinstance(value, str) or not value.strip():
        raise InvalidAd(f"{name} is required")
    value = unicodedata.normalize("NFC", value.replace("\r\n", "\n")).strip()
    if len(value) > LENGTHS[name]:
        raise InvalidAd(f"{name} may be at most {LENGTHS[name]} characters")
    # Plain text on one line, but the body may have line breaks. As in
    # announcements, no control or invisible formatting character, such as a
    # right-to-left override, that could hide or reorder what is shown.
    for character in value:
        if name == "body" and character == "\n":
            continue
        if unicodedata.category(character) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"):
            raise InvalidAd(f"{name} has a control or invisible character (U+{ord(character):04X})")
    return value


def check(item: dict) -> dict:
    """A checked ad, with only its known fields, or InvalidAd. Images are
    their IDs; whether they are stored is the caller's to check."""
    if not isinstance(item, dict):
        raise InvalidAd("An ad is an object")
    checked = {"id": check_id(item.get("id"))}
    for name in LENGTHS:
        checked[name] = _text(item, name)
    font = item.get("font") or "random"
    if font not in FONTS:
        raise InvalidAd(f"font is one of {', '.join(FONTS)}")
    art = item.get("art") or "random"
    if art not in ARTS:
        raise InvalidAd(f"art is one of {', '.join(ARTS)}")
    colors = item.get("colors")
    if colors is not None:
        if not isinstance(colors, list) or len(colors) != 2 or not all(
            isinstance(color, str) and COLOR_PATTERN.fullmatch(color) for color in colors
        ):
            raise InvalidAd("colors is two colours such as #3a6ff7, or left out for random ones")
        colors = [color.lower() for color in colors]
    images = item.get("images") or []
    if not isinstance(images, list) or len(images) > MAX_IMAGES:
        raise InvalidAd(f"An ad has at most {MAX_IMAGES} images")
    images = [check_image_id(image) for image in images]
    if len(set(images)) != len(images):
        raise InvalidAd("The same image is given twice")
    checked.update({"font": font, "art": art, "colors": colors, "images": images})
    return checked


def to_row(item: dict) -> dict:
    return {"id": item["id"], "content": json.dumps({name: item[name] for name in CONTENT_FIELDS}, ensure_ascii=False)}


def from_row(row: dict) -> dict | None:
    """The ad in a row, or None if it no longer passes the checks."""
    try:
        item = check({**json.loads(row["content"]), "id": row["id"]})
    except (InvalidAd, ValueError, TypeError):
        return None
    return {**item, "ended_at": row.get("ended_at"), "updated_at": row.get("updated_at")}
