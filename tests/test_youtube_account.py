"""The YouTube account: used only once YouTube refused a request without it."""

import importlib.util
import json
import subprocess
import time
from pathlib import Path

import pytest
from pydantic import SecretStr

from app import online_check, video_check, video_info, video_sites, youtube_account
from app.config import validate_settings
from app.errors import SourceTemporarilyUnavailable, SourceVideoUnavailable
from app.transcription import audio
from tests.test_video_sites import BOT_CHECK, PRIVATE, URL, YOUTUBE

COOKIES = "\n".join([
    "# Netscape HTTP Cookie File",
    "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1900000000\tLOGIN_INFO\tlogin-value",
    ".youtube.com\tTRUE\t/\tTRUE\t1900000000\tSAPISID\tsession-value",
    ".bank.example\tTRUE\t/\tTRUE\t1900000000\tsession\tbank-value",
    ".notyoutube.com\tTRUE\t/\tTRUE\t1900000000\tother\tother-value",
])
CAPTIONS_LIMITED = "WARNING: Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests"


@pytest.fixture
def account(default_settings):
    default_settings.limits.video_site_interval = 0
    default_settings.secrets.youtube_cookies = SecretStr(COOKIES)


@pytest.fixture
def yt_dlp(monkeypatch):
    """Fake yt-dlp for checks and downloads: answers, in order, are stderr
    texts to fail with, or None to succeed. Records (command, cookies)."""
    calls, answers = [], []

    def run(command, cancellation_callback=None, **_):
        if command[0] != "yt-dlp":
            Path(command[-1]).write_bytes(b"RIFF")
            return subprocess.CompletedProcess(command, 0, "", "")
        cookies = Path(command[command.index("--cookies") + 1]) if "--cookies" in command else None
        calls.append((command, cookies, cookies and cookies.read_text()))
        error = answers.pop(0) if answers else None
        if error:
            raise subprocess.CalledProcessError(1, command, stderr=error)
        if "-o" in command:
            (Path(command[command.index("-o") + 1]).parent / "download.webm").write_bytes(b"audio")
        return subprocess.CompletedProcess(command, 0, json.dumps({"title": "Nocturne", "duration": 130}), "")

    monkeypatch.setattr(audio, "run_process", run)
    monkeypatch.setattr(audio, "ensure_safe_source_url", lambda url: url)
    monkeypatch.setattr(audio, "ffmpeg_thread_count", lambda: None)
    monkeypatch.setattr(video_check.subprocess, "run", run)
    return calls, answers


def check():
    return video_check.read_video_info(video_sites.redis, URL)


def test_a_link_youtube_reads_never_uses_the_account(account, yt_dlp, tmp_path):
    calls, _ = yt_dlp
    check()
    audio.download_audio(URL, tmp_path)
    assert [cookies for _, cookies, _ in calls] == [None, None]


def test_a_refused_check_is_made_once_more_with_the_account(account, yt_dlp):
    calls, answers = yt_dlp
    answers.append(BOT_CHECK)

    assert check()["title"] == "Nocturne"

    assert [bool(cookies) for _, cookies, _ in calls] == [False, True]
    _, path, text = calls[1]
    assert "login-value" in text and "session-value" in text
    assert "bank-value" not in text and "other-value" not in text
    assert not path.exists()
    assert not any("login-value" in part for part in calls[1][0])
    assert video_sites.refusal(YOUTUBE) is None
    # The next link starts without the account again.
    check()
    assert calls[2][1] is None


def test_links_are_turned_off_once_the_account_is_refused_too(account, yt_dlp):
    calls, answers = yt_dlp
    answers += [BOT_CHECK, BOT_CHECK]

    with pytest.raises(SourceTemporarilyUnavailable) as error:
        check()

    assert error.value.retry_after == 30 * 60
    assert not calls[1][1].exists()
    assert video_sites.state(YOUTUBE)["refused"]["reason"].startswith("also with the account; ")
    with pytest.raises(SourceTemporarilyUnavailable):
        check()
    assert len(calls) == 2


def test_expired_cookies_are_named_to_administrators(account, yt_dlp):
    _, answers = yt_dlp
    answers += [BOT_CHECK, "WARNING: The provided YouTube account cookies are no longer valid.\n" + BOT_CHECK]
    with pytest.raises(SourceTemporarilyUnavailable):
        check()
    assert "cookies have expired" in video_sites.state(YOUTUBE)["refused"]["reason"]


def test_an_unreadable_video_does_not_use_the_account(account, yt_dlp):
    calls, answers = yt_dlp
    answers.append(PRIVATE)
    with pytest.raises(SourceVideoUnavailable):
        check()
    assert len(calls) == 1


def test_other_sites_never_get_the_account(account, yt_dlp):
    calls, answers = yt_dlp
    answers.append("ERROR: HTTP Error 429: Too Many Requests")
    with pytest.raises(SourceTemporarilyUnavailable):
        video_check.read_video_info(video_sites.redis, "https://vimeo.com/1")
    assert len(calls) == 1


def test_cookies_without_a_sign_in_are_not_used(account, yt_dlp, default_settings):
    default_settings.secrets.youtube_cookies = SecretStr(COOKIES.replace("LOGIN_INFO", "PREF"))
    calls, answers = yt_dlp
    answers.append(BOT_CHECK)
    with pytest.raises(SourceTemporarilyUnavailable):
        check()
    assert len(calls) == 1
    # check reports them; they never keep a service from starting.
    assert any("youtube_cookies.txt" in problem for problem in validate_settings(default_settings, "all"))
    assert not any("youtube_cookies.txt" in problem for problem in validate_settings(default_settings, "api"))


def test_a_refused_download_asks_for_the_link_with_the_account(account, yt_dlp, tmp_path):
    calls, answers = yt_dlp
    answers.append(BOT_CHECK)
    video_info.save_video_info(tmp_path, {"title": "Nocturne"}, checked_at=time.time())

    audio.download_audio(URL, tmp_path)

    assert "--load-info-json" in calls[0][0]
    assert "--load-info-json" not in calls[1][0] and calls[1][0][-1] == URL
    assert calls[1][1] is not None
    assert video_sites.refusal(YOUTUBE) is None


def test_refused_captions_leave_links_on_while_the_account_is_left(account, default_settings):
    assert video_sites.caption_failure(YOUTUBE, CAPTIONS_LIMITED)
    assert video_sites.refusal(YOUTUBE) is None
    assert video_sites.caption_failure(YOUTUBE, CAPTIONS_LIMITED, account_used=True)
    assert video_sites.refusal(YOUTUBE) is not None


@pytest.mark.parametrize(
    ("page", "status"),
    [('{"LOGGED_IN":true}', "ok"), ('{"LOGGED_IN":false}', "fail"), ("", "warn")],
)
def test_the_online_check_reads_whether_the_cookies_sign_in(account, default_settings, page, status):
    class Http:
        def get(self, url, cookies, **_):
            self.sent = {cookie.name for cookie in cookies}
            return type("Response", (), {"text": page, "status_code": 200})

    http = Http()
    result = online_check.check_youtube_account(default_settings, http)
    assert result.status == status
    assert http.sent == {"LOGIN_INFO", "SAPISID"}
    assert "value" not in result.detail


def test_setup_keeps_only_youtubes_cookies(tmp_path):
    spec = importlib.util.spec_from_file_location("setup_script", Path(__file__).parent.parent / "scripts" / "setup.py")
    setup = importlib.util.module_from_spec(spec)
    import sys
    sys.modules["setup_script"] = setup
    try:
        spec.loader.exec_module(setup)
    finally:
        del sys.modules["setup_script"]
    export = tmp_path / "cookies.txt"
    export.write_text(COOKIES.replace("\n", "\r\n"), encoding="utf-8", newline="")

    text, problem = setup.read_secret_source(export, "youtube_cookies.txt")

    assert problem is None
    assert "bank-value" not in text and "other-value" not in text
    assert youtube_account.problem(text) is None
    export.write_text("email\npassword", encoding="utf-8")
    assert setup.read_secret_source(export, "youtube_cookies.txt")[1]


class Page:
    def __init__(self, signed_in):
        self.text = json.dumps({"LOGGED_IN": signed_in}, separators=(",", ":"))

    def get(self, *_, **__):
        return self


def test_an_ended_session_is_shown_and_reported_once_per_file(account, default_settings, caplog):
    redis = video_sites.redis
    youtube_account.check(redis, Page(True))
    assert youtube_account.state(redis)["ok"] is True and not caplog.records

    youtube_account.check(redis, Page(False))
    youtube_account.check(redis, Page(False))

    assert youtube_account.state(redis)["reason"] == "YouTube no longer accepts its cookies"
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert len(errors) == 1 and "login-value" not in errors[0].getMessage()
    # New cookies that do not work either are reported again.
    default_settings.secrets.youtube_cookies = SecretStr(COOKIES.replace("login-value", "newer"))
    youtube_account.check(redis, Page(False))
    assert len([record for record in caplog.records if record.levelname == "ERROR"]) == 2


def test_an_unreachable_youtube_says_nothing_about_the_account(account):
    class Down:
        def get(self, *_, **__):
            raise youtube_account.requests.ConnectionError()

    youtube_account.check(video_sites.redis, Down())
    assert youtube_account.state(video_sites.redis) is None


def test_without_an_account_its_state_is_forgotten(default_settings):
    video_sites.redis.set(youtube_account.STATE_KEY, "{}")
    youtube_account.check(video_sites.redis)
    assert youtube_account.state(video_sites.redis) is None


def test_cookies_that_expire_during_a_link_are_reported(account, yt_dlp, caplog):
    _, answers = yt_dlp
    answers += [BOT_CHECK, "WARNING: The provided YouTube account cookies are no longer valid.\n" + BOT_CHECK]
    with pytest.raises(SourceTemporarilyUnavailable):
        check()
    assert youtube_account.state(video_sites.redis)["ok"] is False
    assert any(record.levelname == "ERROR" for record in caplog.records)


# --- A broken account breaks nothing else --------------------------------------

@pytest.mark.parametrize("content", ["cookies".encode("utf-16"), b"\xff\xfe\x00\xd8", b"", b"email\npassword"])
def test_a_broken_file_never_keeps_a_service_from_starting(tmp_path, content):
    from app import config

    (tmp_path / "youtube_cookies.txt").write_bytes(content)
    (tmp_path / "metrics_token").write_text("token")

    loaded = config.load_settings(env_file=None, secrets_dir=str(tmp_path))

    assert loaded.secrets.metrics_token.get_secret_value() == "token"
    assert not any("youtube" in problem.lower() for role in ("api", "worker", "remote")
                   for problem in validate_settings(loaded, role))


@pytest.mark.parametrize("error", [
    "ERROR: failed to load cookies", "ERROR: [youtube] abc: Requested format is not available",
])
def test_an_account_that_fails_leaves_the_first_refusal(account, yt_dlp, error):
    _, answers = yt_dlp
    answers += [BOT_CHECK, error]
    with pytest.raises(SourceTemporarilyUnavailable) as raised:
        check()
    assert raised.value.retry_after == 30 * 60


def test_a_cookies_copy_that_cannot_be_written_leaves_the_first_refusal(account, yt_dlp, monkeypatch, tmp_path):
    def full(**_):
        raise OSError("No space left on device")

    _, answers = yt_dlp
    answers.append(BOT_CHECK)
    monkeypatch.setattr(youtube_account.tempfile, "mkstemp", full)
    with pytest.raises(SourceTemporarilyUnavailable):
        audio.download_audio(URL, tmp_path)


def test_a_video_the_account_cannot_read_keeps_links_on(account, yt_dlp):
    _, answers = yt_dlp
    answers += [BOT_CHECK, PRIVATE]
    with pytest.raises(SourceVideoUnavailable):
        check()
    assert video_sites.refusal(YOUTUBE) is None


def test_links_work_without_the_account_when_its_session_has_ended(account, yt_dlp):
    calls, _ = yt_dlp
    youtube_account.check(video_sites.redis, Page(False))
    assert check()["title"] == "Nocturne"
    assert [cookies for _, cookies, _ in calls] == [None]


def test_the_api_checks_the_account_in_its_own_loop(monkeypatch):
    from app import main

    class Stop(Exception):
        pass

    def sleep(seconds):
        raise Stop(seconds)

    checked = []
    monkeypatch.setattr(youtube_account, "check", checked.append)
    monkeypatch.setattr(main.time, "sleep", sleep)
    with pytest.raises(Stop):
        main.watch_youtube_account()
    assert checked == [main.transcription_routes.redis]
