import json
import subprocess
import time
from pathlib import Path

import pytest

from app import lyrics, variants, video_check, video_info
from app.clips import Clip
from app.errors import SourceTemporarilyUnavailable
from app.lyrics import CaptionTrack, choose_track, clean_text, cut_to_clip, make_lyrics, parse_vtt
from app.transcription import audio


def vtt(*cues: str) -> bytes:
    return ("WEBVTT\nKind: captions\nLanguage: en\n\n" + "\n\n".join(cues) + "\n").encode()


# --- Parsing ---------------------------------------------------------------------------------

def test_notes_on_what_is_heard_are_no_lyrics():
    for note in ("(upbeat music)", "(UPBEAT MUSIC)", "♪ (soft piano music) ♪", "(Interlude)", "(audience applauding)", "(music fades)"):
        assert clean_text(note) == "", note
    for sung in ("(I love this music)", "(ooh) the music plays", "(all my loving)", "Play that music"):
        assert clean_text(sung) == sung


def test_uploader_cues_become_clean_lines():
    data = vtt(
        "1\n00:00:01.000 --> 00:00:03.500 align:start position:0%\n<i>Hello</i> &amp; <b>goodbye</b>",
        "00:00:04.000 --> 00:00:06.000\n♪ Two lines of ♪\nthe same cue",
        "00:00:06.000 --> 00:00:07.000\n[Music]",
        "00:00:07.000 --> 00:00:08.000\n♪ ♪",
        "NOTE a comment --> that looks like timing\n",
        "01:00:00.000 --> 01:00:01.250\n>> Speaker&nbsp;one [Applause] sings",
    )

    assert parse_vtt(data) == [
        {"start": 1.0, "end": 3.5, "text": "Hello & goodbye"},
        {"start": 4.0, "end": 6.0, "text": "Two lines of the same cue"},
        {"start": 3600.0, "end": 3601.25, "text": "Speaker one sings"},
    ]


def test_automatic_rolling_captions_are_collapsed():
    # YouTube's automatic captions: each line is shown again above the next,
    # with a 10 ms cue between, and words timed inline.
    data = vtt(
        "00:00:00.320 --> 00:00:02.910 align:start position:0%\n \nI<00:00:00.640><c> walk</c><00:00:01.120><c> alone</c>",
        "00:00:02.910 --> 00:00:02.920 align:start position:0%\nI walk alone\n ",
        "00:00:02.920 --> 00:00:05.400 align:start position:0%\nI walk alone\n"
        "on<00:00:03.200><c> the</c><00:00:03.600><c> road</c>",
        "00:00:05.400 --> 00:00:05.410 align:start position:0%\non the road\n ",
        "00:00:05.410 --> 00:00:07.000 align:start position:0%\non the road\n[Music]",
    )

    assert parse_vtt(data, automatic=True) == [
        {"start": 0.32, "end": 5.4, "text": "I walk alone"},
        {"start": 2.92, "end": 7.0, "text": "on the road"},
    ]


def test_a_chorus_sung_again_later_is_kept():
    data = vtt("00:00:01.000 --> 00:00:02.000\nla la", "00:00:10.000 --> 00:00:11.000\nla la")
    assert [line["start"] for line in parse_vtt(data, automatic=True)] == [1.0, 10.0]


@pytest.mark.parametrize("data", [
    b"",
    b"not a caption file\n00:00:01.000 --> 00:00:02.000\nhello",
    b"<html>WEBVTT</html>",
    b"\x00\xff" * 1000,
    vtt("00:00:01.000 --> 00:00:02.000\n[Music]"),
    vtt("garbage --> 00:00:02.000\nhello", "00:00:99.000 --> 00:00:02.000\nhello"),
    vtt("99:00:00.000 --> 99:00:01.000\nafter a day"),
])
def test_hostile_or_empty_files_give_no_lines(data):
    assert parse_vtt(data) == []


def test_files_and_lines_are_bounded(monkeypatch):
    assert parse_vtt(b"WEBVTT\n\n" + b"x" * (lyrics.MAX_CAPTION_BYTES + 1)) == []

    long = parse_vtt(vtt("00:00:01.000 --> 00:00:02.000\n" + "word " * 1000 + "<" * 5000))
    assert len(long[0]["text"]) <= lyrics.MAX_LINE_CHARS and long[0]["text"].endswith("word")

    cues = [f"00:{i // 60:02d}:{i % 60:02d}.000 --> 00:{i // 60:02d}:{i % 60:02d}.500\nline {i}" for i in range(3600)]
    many = parse_vtt(vtt(*cues))
    assert len(many) == lyrics.MAX_LINES

    # Controls and bidirectional overrides are no text.
    assert parse_vtt(vtt("00:00:01.000 --> 00:00:02.000\na\x07b‮c​d"))[0]["text"] == "abcd"
    # An end before its start lasts no time.
    assert parse_vtt(vtt("00:00:05.000 --> 00:00:01.000\nx1")) == [{"start": 5.0, "end": 5.0, "text": "x1"}]


def test_lines_are_cut_and_shifted_to_the_clip():
    lines = [
        {"start": 1.0, "end": 4.0, "text": "before and in"},
        {"start": 12.0, "end": 14.0, "text": "inside"},
        {"start": 19.0, "end": 25.0, "text": "across the end"},
        {"start": 30.0, "end": 31.0, "text": "after"},
    ]

    assert cut_to_clip(lines, Clip(3.0, 20.0)) == [
        {"start": 0.0, "end": 1.0, "text": "before and in"},
        {"start": 9.0, "end": 11.0, "text": "inside"},
        {"start": 16.0, "end": 17.0, "text": "across the end"},
    ]
    # Without a clip, only what was transcribed (the charged length).
    assert [line["text"] for line in cut_to_clip(lines, None, max_seconds=13.0)] == ["before and in", "inside"]
    assert cut_to_clip(lines, None) == lines


# --- Choosing the track ----------------------------------------------------------------------

def track(*formats):
    return [{"ext": ext, "url": f"https://example.com/{ext}"} for ext in formats]


def test_the_uploaders_track_in_the_videos_language_comes_first():
    info = {
        "language": "pl",
        "subtitles": {"en": track("vtt"), "pl-PL": track("srt", "vtt"), "live_chat": track("json")},
        "automatic_captions": {"pl-orig": track("vtt"), "pl": track("vtt")},
    }
    assert choose_track(info) == CaptionTrack("pl-PL")
    # Without the video's language, the original automatic track tells the language sung.
    assert choose_track({**info, "language": None}) == CaptionTrack("pl-PL")
    # A track without VTT, or with an invalid code, is not chosen.
    assert choose_track({"subtitles": {"de": track("srv3"), "x" * 40: track("vtt"), "../a": track("vtt")}}) is None


def test_an_uploaders_translation_is_not_the_words_sung():
    # A Polish song whose uploader gave only other languages (Afrikaans first by code): the automatic Polish.
    info = {"subtitles": {"af": track("vtt"), "en": track("vtt")},
            "automatic_captions": {"pl-orig": track("vtt"), "af": track("vtt")}}
    assert choose_track(info) == CaptionTrack("pl-orig", True)
    assert choose_track({**info, "language": "pl"}) == CaptionTrack("pl-orig", True)
    # Nothing in the language sung: no lyrics rather than a translation.
    assert choose_track({"language": "pl", "subtitles": {"pt-BR": track("vtt")}}) is None
    # The language sung unknown: an uploader's only track is taken, one of several is not guessed.
    assert choose_track({"subtitles": {"pt-BR": track("vtt")}}) == CaptionTrack("pt-BR")
    assert choose_track({"subtitles": {"af": track("vtt"), "pl": track("vtt")}}) is None


def test_automatic_captions_only_without_the_uploaders():
    automatic = {"en": track("vtt"), "pl-orig": track("vtt"), "pl": track("vtt"), "de": track("vtt")}
    assert choose_track({"language": "pl", "automatic_captions": automatic}) == CaptionTrack("pl-orig", True)
    assert choose_track({"language": "de", "automatic_captions": automatic}) == CaptionTrack("de", True)
    # The spoken language unknown: its original track says it.
    assert choose_track({"automatic_captions": automatic}) == CaptionTrack("pl-orig", True)
    assert choose_track({"language": "fr", "automatic_captions": automatic}) is None
    assert choose_track({"automatic_captions": {"en": track("vtt")}}) is None
    assert choose_track({}) is None


def test_saved_info_keeps_only_the_chosen_track(tmp_path):
    info = {
        "title": "Song", "language": "pl",
        "subtitles": {},
        "automatic_captions": {"pl-orig": track("json3", "vtt", "vtt", "vtt"), "en": track("vtt")},
    }
    saved = json.loads(video_info.save_video_info(tmp_path, info, checked_at=1).read_text())

    assert saved["automatic_captions"] == {"pl-orig": track("vtt", "vtt")}
    assert "subtitles" not in saved
    # The choice made again from the saved info is the same.
    assert choose_track(saved) == choose_track(info)


def test_track_field_round_trip_and_junk():
    for value in (CaptionTrack("en"), CaptionTrack("pt-BR"), CaptionTrack("pl-orig", True)):
        assert CaptionTrack.parse(value.field()) == value
    for junk in (None, 3, "", "pl", "manual:", "manual:a,b", "manual:.*", "automatic:en\n", "other:en", "manual:" + "a" * 80):
        assert CaptionTrack.parse(junk) is None
    assert CaptionTrack("pl-orig", True).shown_language == "pl"
    options = CaptionTrack("pt-BR").yt_dlp_options(Path("job"))
    assert options[:3] == ["--write-subs", "--sub-langs", r"pt\-BR"] and "--ignore-errors" in options


def test_a_nodes_answer_carries_only_a_valid_track():
    answer = {"info": {"duration": 60, "title": "x", "caption_track": "manual:en"}}
    assert video_check.parse_answer(json.dumps(answer))["caption_track"] == "manual:en"
    answer["info"]["caption_track"] = "manual:.*,https://evil"
    assert "caption_track" not in video_check.parse_answer(json.dumps(answer))
    assert lyrics.track_of({"caption_track": "automatic:en-orig"}, delegated=True) == CaptionTrack("en-orig", True)


# --- The file --------------------------------------------------------------------------------

def test_make_lyrics_writes_the_clip_and_removes_the_captions(tmp_path):
    chosen = CaptionTrack("pl-orig", True)
    chosen.file(tmp_path).write_bytes(vtt("00:00:10.000 --> 00:00:12.000\nraz dwa", "00:00:30.000 --> 00:00:31.000\ntrzy"))
    (tmp_path / "captions.en.vtt").write_bytes(b"stray")

    path = make_lyrics(tmp_path, chosen, Clip(5.0, 20.0))

    assert path == tmp_path / variants.LYRICS_FILE_NAME
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "source": "captions", "automatic": True, "language": "pl",
        "lines": [{"start": 5.0, "end": 7.0, "text": "raz dwa"}],
    }
    assert not list(tmp_path.glob("captions.*"))
    assert variants.is_result_file(variants.LYRICS_FILE_NAME)


def test_no_lyrics_without_a_track_or_lines(tmp_path):
    assert make_lyrics(tmp_path, CaptionTrack("en")) is None
    CaptionTrack("en").file(tmp_path).write_bytes(vtt("00:00:01.000 --> 00:00:02.000\n[Music]"))
    assert make_lyrics(tmp_path, CaptionTrack("en")) is None
    assert not (tmp_path / variants.LYRICS_FILE_NAME).exists()
    assert lyrics.read_lyrics(b"[1]") is None and lyrics.read_lyrics(b"x" * (lyrics.MAX_LYRICS_BYTES + 1)) is None


# --- The download: no request of its own -------------------------------------------------------

CAPTION_TRACK = CaptionTrack("en")


@pytest.fixture
def downloads(monkeypatch):
    """Fake yt-dlp and ffmpeg: yt-dlp writes the captions it was asked for,
    or warns as yt-dlp does when they fail (caption_stderr)."""
    commands = []
    state = {"caption_stderr": None}

    def run_process(command, cancellation_callback=None):
        commands.append(command)
        if command[0] == "yt-dlp":
            output_dir = Path(command[command.index("-o") + 1]).parent
            (output_dir / "download.webm").write_bytes(b"audio")
            stderr = ""
            if "--sub-langs" in command:
                if state["caption_stderr"]:
                    stderr = state["caption_stderr"]
                else:
                    CAPTION_TRACK.file(output_dir).write_bytes(vtt("00:00:01.000 --> 00:00:02.000\nhello"))
            return subprocess.CompletedProcess(command, 0, json.dumps({"title": "Song", "duration": 130}), stderr)
        Path(command[-1]).write_bytes(b"RIFF")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(audio, "run_process", run_process)
    monkeypatch.setattr(audio, "ensure_safe_source_url", lambda url: url)
    monkeypatch.setattr(audio, "ffmpeg_thread_count", lambda: None)
    return commands, state


def yt_dlp_runs(commands):
    return [command for command in commands if command[0] == "yt-dlp"]


def test_captions_come_in_the_same_run_as_the_audio(downloads, tmp_path, video_sites, monkeypatch):
    commands, _ = downloads
    save_video_info = video_info.save_video_info(tmp_path, {"title": "Song"}, checked_at=time.time())
    paced = []
    monkeypatch.setattr(video_sites, "_wait_for_start", lambda *args: paced.append(args[0]))

    audio.download_audio("https://youtube.com/watch?v=1", tmp_path, captions=CAPTION_TRACK)

    runs = yt_dlp_runs(commands)
    assert len(runs) == 1 and runs[0][-2:] == ["--load-info-json", str(save_video_info)]
    assert runs[0][runs[0].index("--sub-langs") + 1] == "en" and "--write-subs" in runs[0]
    # The caption is a request to the site: the run is paced as one.
    assert paced == ["youtube.com"]
    assert json.loads((tmp_path / variants.LYRICS_FILE_NAME).read_text())["lines"][0]["text"] == "hello"


def test_without_a_track_nothing_more_is_asked(downloads, tmp_path, video_sites, monkeypatch):
    commands, _ = downloads
    video_info.save_video_info(tmp_path, {"title": "Song"}, checked_at=time.time())
    paced = []
    monkeypatch.setattr(video_sites, "_wait_for_start", lambda *args: paced.append(args[0]))

    audio.download_audio("https://youtube.com/watch?v=1", tmp_path)

    assert len(yt_dlp_runs(commands)) == 1 and "--sub-langs" not in yt_dlp_runs(commands)[0]
    assert paced == [] and not (tmp_path / variants.LYRICS_FILE_NAME).exists()


def test_a_failed_caption_is_not_retried_and_the_job_goes_on(downloads, tmp_path, video_sites):
    commands, state = downloads
    state["caption_stderr"] = "WARNING: Unable to download video subtitles for 'en': HTTP Error 404: Not Found"

    downloaded = audio.download_audio("https://youtube.com/watch?v=1", tmp_path, captions=CAPTION_TRACK)

    assert downloaded.path.name == "audio.wav"
    assert len(yt_dlp_runs(commands)) == 1
    assert not (tmp_path / variants.LYRICS_FILE_NAME).exists()
    assert video_sites.refusal("youtube.com") is None


def test_a_rate_limited_caption_opens_the_breaker(downloads, tmp_path, video_sites):
    commands, state = downloads
    state["caption_stderr"] = "WARNING: Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests"

    audio.download_audio("https://youtube.com/watch?v=1", tmp_path, captions=CAPTION_TRACK)

    assert len(yt_dlp_runs(commands)) == 1
    assert isinstance(video_sites.refusal("youtube.com"), SourceTemporarilyUnavailable)
    # The next download is refused before yt-dlp runs at all.
    with pytest.raises(SourceTemporarilyUnavailable):
        audio.download_audio("https://youtube.com/watch?v=2", tmp_path, captions=CAPTION_TRACK)
    assert len(yt_dlp_runs(commands)) == 1


def test_a_recovering_site_is_asked_for_the_audio_only(downloads, tmp_path, video_sites):
    commands, _ = downloads
    video_sites.redis.set(video_sites._key("youtube.com", video_sites.RECOVERING), "1")

    audio.download_audio("https://youtube.com/watch?v=1", tmp_path, captions=CAPTION_TRACK)

    assert len(yt_dlp_runs(commands)) == 1 and "--sub-langs" not in yt_dlp_runs(commands)[0]


def test_a_retry_from_the_link_keeps_the_written_track(tmp_path):
    CAPTION_TRACK.file(tmp_path).write_bytes(vtt("00:00:01.000 --> 00:00:02.000\nhello"))
    audio.remove_downloads(tmp_path)
    assert CAPTION_TRACK.file(tmp_path).exists()
    # A job's end removes them with its audio.
    audio.remove_audio_files(tmp_path)
    assert not CAPTION_TRACK.file(tmp_path).exists()


# --- The job and the API -----------------------------------------------------------------------

def test_job_captions_follow_the_setting(default_settings):
    from app.worker import tasks

    job = {"source_url": "https://youtube.com/watch?v=1", "captions": "manual:en"}
    assert tasks.job_captions(job) == CaptionTrack("en")
    assert tasks.job_captions({**job, "source_url": ""}) is None
    assert tasks.job_captions({**job, "captions": "manual:*"}) is None
    default_settings.worker.lyrics = False
    assert tasks.job_captions(job) is None


def test_stored_lyrics_mark_the_completed_job(api_context, monkeypatch):
    from app.worker import tasks

    client, settings, _ = api_context
    job_id = "lyrics-job"
    folder = tasks.job_dir(job_id)
    folder.mkdir(parents=True)
    (folder / variants.LYRICS_FILE_NAME).write_text(json.dumps(lyrics.lyrics_document(
        CaptionTrack("en"), [{"start": 0.0, "end": 1.0, "text": "hi"}])))
    result = folder / variants.RAW_FILE_NAME
    result.write_bytes(b"MThd")
    tasks.redis.hset(tasks.job_key(job_id), mapping={"status": "processing", "source_url": "https://y.com/v"})
    monkeypatch.setattr(tasks, "check_midi", lambda path: path)
    assert tasks.store_lyrics(job_id, folder)
    assert tasks.complete_job(job_id, result, has_lyrics=True)

    status = client.get(f"/api/transcriptions/{job_id}").json()
    assert status["lyrics"] is True
    assert client.get(f"/api/transcriptions/{job_id}/lyrics").json() == {
        "source": "captions", "automatic": False, "language": "en",
        "lines": [{"start": 0.0, "end": 1.0, "text": "hi"}],
    }


def stored_job(settings, job_id, user_id=None, **fields):
    from app.worker import tasks

    folder = Path(settings.service.data_dir) / "jobs" / job_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / variants.RAW_FILE_NAME).write_bytes(b"MThd")
    (folder / variants.LYRICS_FILE_NAME).write_text(json.dumps({"source": "captions", "lines": []}))
    mapping = {"status": "completed", "result": str(folder / variants.RAW_FILE_NAME), **fields}
    if user_id:
        mapping["user_id"] = user_id
    tasks.redis.hset(tasks.job_key(job_id), mapping=mapping)
    return job_id


def test_lyrics_only_for_the_owner_and_only_when_stored(api_context):
    client, settings, _ = api_context
    settings.billing.providers = ["google_play"]
    alice, bob = {"Authorization": "Bearer alice"}, {"Authorization": "Bearer bob"}
    with_lyrics = stored_job(settings, "with", "alice", lyrics="1")
    without = stored_job(settings, "without", "alice")
    running = stored_job(settings, "running", "alice", status="processing", lyrics="1")

    assert client.get(f"/api/transcriptions/{with_lyrics}/lyrics", headers=alice).status_code == 200
    assert client.get(f"/api/transcriptions/{with_lyrics}/lyrics", headers=bob).status_code == 404
    missing = client.get(f"/api/transcriptions/{without}/lyrics", headers=alice)
    assert missing.status_code == 404 and missing.json()["detail"]["error_code"] == "lyrics_unavailable"
    assert client.get(f"/api/transcriptions/{running}/lyrics", headers=alice).status_code == 409
    assert client.get(f"/api/transcriptions/{running}", headers=alice).json()["lyrics"] is False
    assert client.get("/api/transcriptions/nope/lyrics", headers=alice).status_code == 404
    # A file that is gone or no lyrics document: none, not an error.
    (Path(settings.service.data_dir) / "jobs" / "with" / variants.LYRICS_FILE_NAME).write_text("[]")
    assert client.get(f"/api/transcriptions/{with_lyrics}/lyrics", headers=alice).json()["detail"]["error_code"] \
        == "lyrics_unavailable"


def test_a_link_job_stores_the_chosen_track(api_context, monkeypatch):
    from app.api.routes import billing as billing_routes
    from app.api.routes import transcriptions as transcription_routes
    from app.worker import tasks

    client, settings, _ = api_context
    info = {"title": "Song", "duration": 130, "language": "en", "subtitles": {"en": track("vtt")}}
    monkeypatch.setattr(transcription_routes, "check_video",
                        lambda *args, **kwargs: billing_routes.CheckedVideo(130.0, video_info.slim(info), time.time()))

    job_id = client.post("/api/transcriptions", json={"source_url": "https://youtube.com/watch?v=1"}).json()["job_id"]
    assert tasks.redis.hget(tasks.job_key(job_id), "captions") == "manual:en"
    assert client.get("/api/server-info").json()["lyrics"] is True

    settings.worker.lyrics = False
    job_id = client.post("/api/transcriptions", json={"source_url": "https://youtube.com/watch?v=2"}).json()["job_id"]
    assert tasks.redis.hget(tasks.job_key(job_id), "captions") is None


# --- Real yt-dlp -------------------------------------------------------------------------------

from tests.test_video_info import info_with_streams, media_server, requires_yt_dlp  # noqa: E402,F401


@requires_yt_dlp
@pytest.mark.parametrize("caption_path, written", [("captions.vtt", True), ("expired/captions.vtt", False)])
def test_real_yt_dlp_writes_the_track_beside_the_audio(tmp_path, media_server, caption_path, written):
    (tmp_path / "served" / "captions.vtt").write_bytes(vtt("00:00:01.000 --> 00:00:02.000\nhello"))
    info = {**info_with_streams(media_server), "language": "en",
            "subtitles": {"en": [{"ext": "vtt", "url": f"{media_server}/{caption_path}"}],
                          "de": [{"ext": "vtt", "url": f"{media_server}/captions.vtt"}]}}
    output = tmp_path / "job"
    saved = video_info.save_video_info(output, info, checked_at=1)

    result = audio.run_yt_dlp(["--load-info-json", str(saved)], output, captions=choose_track(info))

    # A failed caption is only a warning: the audio still comes.
    assert (output / "download.webm").read_bytes() == b"AUDIO" * 100
    assert CAPTION_TRACK.file(output).exists() is written
    assert not (output / "captions.de.vtt").exists()
    assert ("Unable to download video subtitles" in result.stderr) is not written


# --- Crashes and hostile files -------------------------------------------------------------------

def test_hostile_files_parse_in_bounded_time():
    size = lyrics.MAX_CAPTION_BYTES - 100
    hostile = [
        b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n" + (b"<" * 199 + b"a") * (size // 200),
        b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n" + b"[" * size,
        b"WEBVTT\n\n" + b"00:00:01.000 --> 00:00:02.000\nx\n\n" * (size // 32),
        b"WEBVTT\n\n" + b"00:00:01.000 --> " * (size // 17),
        b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n" + b"&amp;" * (size // 5),
    ]
    for data in hostile:
        started = time.monotonic()
        parse_vtt(data, automatic=True)
        parse_vtt(data)
        assert time.monotonic() - started < 10


def test_a_crash_writing_the_lyrics_leaves_none_and_the_download_goes_on(downloads, tmp_path, monkeypatch):
    def power_cut(*args):
        raise OSError("power cut")

    monkeypatch.setattr(variants.os, "replace", power_cut)

    downloaded = audio.download_audio("https://youtube.com/watch?v=1", tmp_path, captions=CAPTION_TRACK)

    assert downloaded.path.name == "audio.wav"
    assert not (tmp_path / variants.LYRICS_FILE_NAME).exists()
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".")]


def test_a_crash_between_storing_and_completing_marks_nothing(api_context, monkeypatch):
    from app.worker import tasks

    client, _, _ = api_context
    job_id = "crash-job"
    folder = tasks.job_dir(job_id)
    folder.mkdir(parents=True)
    (folder / variants.LYRICS_FILE_NAME).write_text(json.dumps(lyrics.lyrics_document(CaptionTrack("en"), [])))
    tasks.redis.hset(tasks.job_key(job_id), mapping={"status": "processing", "source_url": "https://y.com/v"})
    assert tasks.store_lyrics(job_id, folder)

    def crash(path):
        raise RuntimeError("worker died")

    monkeypatch.setattr(tasks, "check_midi", crash)
    with pytest.raises(RuntimeError):
        tasks.complete_job(job_id, folder / variants.RAW_FILE_NAME, has_lyrics=True)

    # The file alone is never offered: the field comes only with completion.
    assert tasks.redis.hget(tasks.job_key(job_id), lyrics.STORED_FIELD) is None
    assert client.get(f"/api/transcriptions/{job_id}").json()["lyrics"] is False


def test_storage_that_fails_leaves_the_job_without_lyrics(tmp_path, monkeypatch):
    from app.worker import tasks

    (tmp_path / variants.LYRICS_FILE_NAME).write_text("{}")

    class Failing:
        def save_variant(self, *args, **kwargs):
            raise tasks.job_storage.StorageUnavailable("bucket down")

    monkeypatch.setattr(tasks, "storage", lambda: Failing())
    assert tasks.store_lyrics("job", tmp_path) is False
    assert tasks.store_lyrics("job", tmp_path / "missing") is False


def test_language_codes_cannot_leave_the_folder(tmp_path):
    for code in ("../../etc/passwd", "en/../x", "en\x00", "en vtt", "e"):
        assert CaptionTrack.parse(f"manual:{code}") is None
        assert choose_track({"subtitles": {code: track("vtt")}}) is None
