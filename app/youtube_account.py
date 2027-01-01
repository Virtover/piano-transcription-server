"""The YouTube account links are read with once YouTube refuses the server
without one (app.video_sites.ask): the cookies of a signed-in browser, in
the secret file youtube_cookies.txt. YouTube takes no password from yt-dlp.

Never the first choice: an account used for many downloads may be suspended."""

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import requests
from redis import Redis

from app.config import settings

logger = logging.getLogger(__name__)

SITE = "youtube.com"
SECRET_FILE = "youtube_cookies.txt"
HEADER = "# Netscape HTTP Cookie File"
HTTP_ONLY = "#HttpOnly_"
# What YouTube sets only in a signed-in browser; yt-dlp signs in with these.
LOGIN_COOKIE = "LOGIN_INFO"
SESSION_COOKIES = {"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"}
# yt-dlp's warning when YouTube has ended the cookies' session.
EXPIRED = re.compile(r"account cookies are no longer valid", re.IGNORECASE)

# Whether the cookies still sign in, for administrators: {"ok", "reason",
# "at", "cookies"}. Under workers:, which the admin web page may read.
STATE_KEY = "workers:youtube_account"
# How often the leading API checks it, so that an ended session is known
# before YouTube refuses the server.
CHECK_INTERVAL = 24 * 60 * 60
REQUEST_TIMEOUT = 15


def youtube_cookies(text: str) -> list[list[str]]:
    """The fields of YouTube's own cookies in a cookies.txt export. Other
    sites' cookies, which an export may hold too, are left out."""
    cookies = []
    for line in text.splitlines():
        fields = line.removeprefix(HTTP_ONLY).split("\t")
        domain = fields[0].lstrip(".").lower()
        if len(fields) == 7 and not line.startswith("# ") and (domain == SITE or domain.endswith("." + SITE)):
            cookies.append(fields)
    return cookies


def problem(text: str) -> str | None:
    """Why this export signs in to no account, or None."""
    names = {fields[5] for fields in youtube_cookies(text)}
    if not names:
        return "holds no cookies of youtube.com in the Netscape cookies.txt format"
    if LOGIN_COOKIE not in names or not names & SESSION_COOKIES:
        return "holds cookies of youtube.com, but not of a signed-in account"
    return None


def cookies_text() -> str | None:
    """The cookies file for yt-dlp, with YouTube's cookies only, or None
    without a usable account."""
    secret = settings.secrets.youtube_cookies
    if secret is None:
        return None
    text = secret.get_secret_value()
    reason = problem(text)
    if reason is not None:
        logger.warning("The YouTube account is not used: the secret file %s %s", SECRET_FILE, reason)
        return None
    return "\n".join([HEADER, *("\t".join(fields) for fields in youtube_cookies(text))]) + "\n"


@contextmanager
def cookie_options(text: str) -> Iterator[list[str]]:
    """yt-dlp's options to use the account. yt-dlp writes its cookies back at
    its end, and secrets are read-only: each run gets a private copy, which
    is deleted after it."""
    handle, name = tempfile.mkstemp(prefix="youtube-", suffix=".txt")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
        yield ["--cookies", name]
    finally:
        Path(name).unlink(missing_ok=True)


def signs_in(text: str, http=requests) -> bool | None:
    """Whether YouTube's start page, read with these cookies, is an
    account's; None when its answer does not say. No video is read."""
    jar = requests.cookies.RequestsCookieJar()
    for domain, _, path, _, _, cookie, value in youtube_cookies(text):
        jar.set(cookie, value, domain=domain, path=path, secure=True)
    page = http.get("https://www.youtube.com/", cookies=jar, timeout=REQUEST_TIMEOUT,
                    headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}, allow_redirects=False).text
    return True if '"LOGGED_IN":true' in page else False if '"LOGGED_IN":false' in page else None


def report(redis: Redis, reason: str | None) -> None:
    """Keep whether the account works: reason says why not, None that it
    does. The first failure of a cookies file is logged as an error, which
    the error reports send; further ones of the same file are not."""
    secret = settings.secrets.youtube_cookies
    if secret is None:
        return
    cookies = hashlib.sha256(secret.get_secret_value().encode()).hexdigest()[:16]
    before = state(redis)
    redis.set(STATE_KEY, json.dumps({"ok": reason is None, "reason": reason, "at": time.time(), "cookies": cookies}))
    if reason is not None and not (before and not before["ok"] and before["cookies"] == cookies):
        logger.error("The YouTube account does not work: %s. Sign in again and replace secrets/%s; until then "
                     "links are read without an account", reason, SECRET_FILE)


def state(redis: Redis) -> dict | None:
    value = redis.get(STATE_KEY)
    return json.loads(value) if value else None


def check(redis: Redis, http=requests) -> None:
    """The leading API's check; an answer that says nothing changes nothing."""
    secret = settings.secrets.youtube_cookies
    if secret is None:
        redis.delete(STATE_KEY)
        return
    reason = problem(secret.get_secret_value())
    if reason is not None:
        report(redis, f"the cookies file {reason}")
        return
    try:
        signed_in = signs_in(secret.get_secret_value(), http)
    except requests.RequestException as error:
        logger.info("The YouTube account could not be checked (%s)", type(error).__name__)
        return
    if signed_in is not None:
        report(redis, None if signed_in else "YouTube no longer accepts its cookies")
