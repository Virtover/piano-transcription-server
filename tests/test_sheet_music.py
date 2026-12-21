import base64
import gzip
import hashlib
import io
import json
import random
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import mido
import pytest

from app import sheet_music
from app.api.routes import sheet_music as sheet_music_routes
from app.sheet_music import SheetMusicError

TPB = 480


def midi_bytes(notes, meta=(), ticks_per_beat=TPB, channel=0) -> bytes:
    """A one-track MIDI file of (start beat, end beat, pitch) notes and
    (beat, MetaMessage) meta events."""
    midi = mido.MidiFile(ticks_per_beat=ticks_per_beat)
    track = mido.MidiTrack()
    midi.tracks.append(track)
    events = [(round(beat * ticks_per_beat), 0, message) for beat, message in meta]
    for start, end, pitch in notes:
        events.append((round(start * ticks_per_beat), 2, mido.Message("note_on", note=pitch, velocity=80, channel=channel)))
        events.append((round(end * ticks_per_beat), 1, mido.Message("note_off", note=pitch, channel=channel)))
    events.sort(key=lambda event: event[:2])
    last = 0
    for tick, _, message in events:
        track.append(message.copy(time=tick - last))
        last = tick
    buffer = io.BytesIO()
    midi.save(file=buffer)
    return buffer.getvalue()


def staff_events(score, staff):
    return [event for event in score.events if event.staff == staff]


def test_bars_values_and_ties():
    # A whole bar of quarters, then a half note that starts on beat 4 and is tied over the bar line.
    notes = [(0, 1, 60), (1, 2, 62), (2, 3, 64), (3, 5, 65)]
    score = sheet_music.generate(midi_bytes(notes))
    treble = staff_events(score, 1)
    assert [(e.start, e.duration, e.type) for e in treble] == [
        (0, 4, "quarter"), (4, 4, "quarter"), (8, 4, "quarter"), (12, 4, "quarter"),
        (16, 4, "quarter"), (20, 4, "quarter"), (24, 8, "half"),
    ]
    tied = treble[3:5]
    assert tied[0].tie_start and not tied[0].tie_stop
    assert tied[1].tie_stop and not tied[1].tie_start
    assert treble[5].notes == [] and treble[6].notes == []
    # The bass staff has only whole-bar rests.
    assert all(e.whole_measure for e in staff_events(score, 2))
    assert [m.length for m in score.measures] == [16, 16]


def test_short_gaps_are_held_not_written_as_rests():
    # Staccato as played: quarters released early, and a sixteenth's gap. Neither is a rest to read.
    notes = [(0, 0.7, 60), (1, 1.75, 62), (2, 3, 64), (3.5, 4, 65)]
    treble = staff_events(sheet_music.generate(midi_bytes(notes)), 1)
    assert [(e.start, e.duration, bool(e.notes)) for e in treble] == [
        (0, 4, True), (4, 4, True), (8, 4, True), (12, 2, False), (14, 2, True),
    ]


def test_a_syncopated_quarter_is_one_note():
    # Eighth, quarter, eighth: the quarter off the beat is not two tied eighths, but never crosses the bar's middle.
    notes = [(0, 0.5, 60), (0.5, 1.5, 62), (1.5, 2, 64), (2, 3, 65), (3, 3.5, 67), (3.5, 4.5, 69)]
    treble = staff_events(sheet_music.generate(midi_bytes(notes)), 1)
    assert [(e.start, e.type, e.tie_start) for e in treble][:4] == [
        (0, "eighth", False), (2, "quarter", False), (6, "eighth", False), (8, "quarter", False),
    ]
    # Across the bar line it is still tied.
    assert treble[5].tie_start and treble[5].type == "eighth"


def test_musicxml_beams_eighths_and_sixteenths_by_the_beat():
    notes = [(0, 0.5, 60), (0.5, 0.75, 62), (0.75, 1, 64), (1, 1.5, 65), (1.5, 2, 67), (2, 4, 69)]
    text = sheet_music.to_musicxml(sheet_music.generate(midi_bytes(notes)))
    root = ElementTree.fromstring(text.split(b"\n", 2)[2])
    treble = [n for n in root.iter("note") if n.findtext("staff") == "1"]
    beams = [[(b.get("number"), b.text) for b in n.findall("beam")] for n in treble]
    assert beams[:5] == [
        [("1", "begin")],
        [("1", "continue"), ("2", "begin")],
        [("1", "end"), ("2", "end")],
        [("1", "begin")],
        [("1", "end")],
    ]
    assert beams[5] == []


def test_every_bar_of_every_staff_is_filled():
    rng = random.Random(7)
    notes = []
    for _ in range(400):
        start = rng.randrange(0, 400) / 4 + rng.choice((0, 0.07, -0.05))
        notes.append((max(0, start), max(0, start) + rng.choice((0.25, 0.5, 1, 1.5, 3, 7)), rng.randrange(28, 100)))
    meta = [(0, mido.MetaMessage("time_signature", numerator=3, denominator=4)),
            (30, mido.MetaMessage("time_signature", numerator=6, denominator=8))]
    score = sheet_music.generate(midi_bytes(notes, meta))
    assert score.measures[0].time == (3, 4)
    for index, measure in enumerate(score.measures):
        for staff in (1, 2):
            events = [e for e in score.events if e.measure == index and e.staff == staff]
            assert sum(e.duration for e in events) == measure.length
            assert all(measure.start <= e.start < measure.start + measure.length for e in events)
            assert all(e.type in {name for _, name, _ in sheet_music.VALUES} for e in events)


def test_accidentals_last_to_the_end_of_the_bar():
    # F#, F#, F (natural), then F# again in the next bar.
    notes = [(0, 1, 66), (1, 2, 66), (2, 3, 65), (4, 5, 66)]
    score = sheet_music.generate(midi_bytes(notes, [(0, mido.MetaMessage("key_signature", key="C"))]))
    marks = [e.notes[0].get("accidental") for e in staff_events(score, 1) if e.notes]
    assert marks == ["sharp", None, "natural", "sharp"]


def test_the_key_comes_from_the_file_or_from_the_notes():
    a_minor = midi_bytes([(0, 1, 69)], [(0, mido.MetaMessage("key_signature", key="Am"))])
    assert (sheet_music.generate(a_minor).fifths, sheet_music.generate(a_minor).mode) == (0, "minor")
    # A G major scale and its tonic chord: one sharp, spelled F#.
    g_major = [(i, i + 1, p) for i, p in enumerate([67, 69, 71, 72, 74, 76, 78, 79])] + [(8, 12, 55), (8, 12, 59)]
    score = sheet_music.generate(midi_bytes(g_major))
    assert score.fifths == 1
    f_sharp = next(n for e in score.events for n in e.notes if n["pitch"] == 78)
    assert (f_sharp["step"], f_sharp["alter"]) == ("F", 1) and "accidental" not in f_sharp


def test_times_follow_the_tempo_changes():
    meta = [(0, mido.MetaMessage("set_tempo", tempo=500_000)), (4, mido.MetaMessage("set_tempo", tempo=1_000_000))]
    score = sheet_music.generate(midi_bytes([(0, 1, 60), (4, 5, 60), (5, 6, 60)], meta))
    onsets = [e.notes[0]["onset"] for e in staff_events(score, 1) if e.notes]
    assert onsets == [0.0, 2.0, 3.0]
    assert [m.seconds for m in score.measures] == [0.0, 2.0]
    assert score.seconds == 6.0


@pytest.mark.parametrize("data, message", [
    (b"", "empty"),
    (b"not a midi file at all", "not a MIDI file"),
    # The header's division in SMPTE frames (25 fps, 40 ticks), which mido does not write itself.
    (midi_bytes([(0, 1, 60)])[:12] + b"\xe7\x28" + midi_bytes([(0, 1, 60)])[14:], "no beats"),
    (midi_bytes([(0, 1, 36)], channel=9), "no notes"),
    (b"M" * (sheet_music.MAX_MIDI_BYTES + 1), "larger than"),
], ids=["empty", "not-midi", "smpte", "drums-only", "too-large"])
def test_files_that_cannot_become_sheet_music(data, message):
    with pytest.raises(SheetMusicError, match=message):
        sheet_music.generate(data)


def test_limits_bound_the_work(monkeypatch):
    monkeypatch.setattr(sheet_music, "MAX_NOTES", 10)
    with pytest.raises(SheetMusicError, match="more than 10 notes"):
        sheet_music.generate(midi_bytes([(i, i + 1, 60) for i in range(11)]))
    monkeypatch.setattr(sheet_music, "MAX_MEASURES", 5)
    with pytest.raises(SheetMusicError, match="longer than 5 bars"):
        sheet_music.generate(midi_bytes([(0, 1, 60), (40, 41, 60)]))


def test_damaged_files_only_ever_raise_sheet_music_errors():
    """Whatever a user sends, the answer is a score or a SheetMusicError,
    never another exception (a 500)."""
    valid = midi_bytes([(i / 2, i / 2 + 1, 48 + i % 40) for i in range(60)],
                       [(0, mido.MetaMessage("time_signature", numerator=3, denominator=4))])
    rng = random.Random(3)
    for _ in range(300):
        data = bytearray(valid)
        for _ in range(rng.randrange(1, 12)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        if rng.random() < 0.3:
            del data[rng.randrange(len(data)):]
        try:
            score = sheet_music.generate(bytes(data))
        except SheetMusicError:
            continue
        sheet_music.to_musicxml(score)


def test_musicxml():
    c_major = [(0, mido.MetaMessage("key_signature", key="C"))]
    score = sheet_music.generate(midi_bytes([(0, 1, 61), (1, 5, 48)], c_major), title='<b>"Nocturne"</b> \x07')
    text = sheet_music.to_musicxml(score)
    assert text.startswith(b'<?xml version="1.0" encoding="UTF-8"')
    root = ElementTree.fromstring(text.split(b"\n", 2)[2])
    assert root.findtext("work/work-title") == '<b>"Nocturne"</b>'
    assert root.findtext("identification/encoding/software") == "Piano Weave"
    assert root.findtext("credit/credit-words") == "Generated by Piano Weave"
    # In the order MusicXML's schema has them: the credit before the part list.
    tags = [child.tag for child in root]
    assert tags.index("identification") < tags.index("credit") < tags.index("part-list")
    measures = root.findall("part/measure")
    assert len(measures) == 2
    first = measures[0]
    assert first.findtext("attributes/divisions") == "4"
    assert [clef.findtext("sign") for clef in first.findall("attributes/clef")] == ["G", "F"]
    assert first.findtext("backup/duration") == "16"
    c_sharp = first.find("note")
    assert (c_sharp.findtext("pitch/step"), c_sharp.findtext("pitch/alter"), c_sharp.findtext("accidental")) == \
        ("C", "1", "sharp")
    # The bass C from beat 2 to the next bar's beat 1: quarter, half, quarter, tied.
    ties = [tie.get("type") for tie in root.iter("tie")]
    assert ties == ["start", "stop", "start", "stop"]


def test_api_json_musicxml_and_gzip(api_context):
    client, _, _ = api_context
    data = midi_bytes([(i, i + 1, 60 + i % 12) for i in range(64)])
    response = client.post("/api/sheet-music?title=Etude", content=data,
                           headers={"Content-Type": "audio/midi", "Accept-Encoding": "identity"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    assert body["version"] == 1 and body["title"] == "Etude" and body["divisions"] == 4
    assert len(body["measures"]) == 16

    response = client.post("/api/sheet-music?format=musicxml&title=Etude%20%2F..%2Fx", content=data,
                           headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="Etude x.musicxml"'
    assert b"<score-partwise" in response.content

    # Asked by an HTTP client that unpacks gzip itself: the raw bytes are compressed.
    with client.stream("POST", "/api/sheet-music", content=data, headers={"Accept-Encoding": "gzip"}) as streamed:
        assert streamed.headers["content-encoding"] == "gzip"
        raw = b"".join(streamed.iter_raw())
    assert gzip.decompress(raw).startswith(b'{"version":1')


def test_a_client_that_goes_away_while_sending_is_no_error(api_context, monkeypatch, caplog):
    from starlette.requests import ClientDisconnect, Request
    client, _, _ = api_context

    async def gone(self):
        yield b"MThd"
        raise ClientDisconnect()

    monkeypatch.setattr(Request, "stream", gone)
    with caplog.at_level("INFO"):
        response = client.post("/api/sheet-music", content=b"MThd" * 10)
    assert response.status_code == 499
    assert not [r for r in caplog.records if r.levelname in ("ERROR", "CRITICAL")]
    assert any("went away" in r.getMessage() for r in caplog.records)


def test_api_refusals(api_context, monkeypatch):
    client, settings, _ = api_context
    response = client.post("/api/sheet-music", content=b"junk")
    assert response.status_code == 422
    assert response.json()["detail"]["error_code"] == "sheet_music_failed"

    response = client.post("/api/sheet-music", content=b"M" * (sheet_music.MAX_MIDI_BYTES + 1))
    assert response.status_code == 413

    monkeypatch.setattr(sheet_music_routes, "slots", sheet_music_routes.threading.BoundedSemaphore(1))
    sheet_music_routes.slots.acquire()
    response = client.post("/api/sheet-music", content=midi_bytes([(0, 1, 60)]))
    assert response.status_code == 503 and response.headers["retry-after"] == "5"
    sheet_music_routes.slots.release()

    settings.billing.providers = ["google_play"]
    assert client.post("/api/sheet-music", content=midi_bytes([(0, 1, 60)])).status_code == 401
    signed_in = client.post("/api/sheet-music", content=midi_bytes([(0, 1, 60)]),
                            headers={"Authorization": "Bearer user"})
    assert signed_in.status_code == 200


def test_api_limits_each_user(api_context, monkeypatch):
    client, settings, _ = api_context
    settings.billing.providers = ["google_play"]
    redis = sheet_music_routes.redis
    data = midi_bytes([(0, 1, 60)])

    def post(user="alice"):
        return client.post("/api/sheet-music", content=data, headers={"Authorization": f"Bearer {user}"})

    # One at a time: a second while the first is under way waits, and is not counted.
    busy, count = sheet_music_routes._user_keys(sheet_music_routes.AuthenticatedUser("alice", "alice@example.com"))
    redis.set(busy, "1")
    response = post()
    assert response.status_code == 429 and response.json()["detail"]["error_code"] == "sheet_music_busy"
    assert response.headers["retry-after"] == "5"
    assert post("bob").status_code == 200
    redis.delete(busy)
    assert post().status_code == 200
    assert redis.get(count) == "1" and not redis.exists(busy)

    # A full server's 503 is not counted either.
    monkeypatch.setattr(sheet_music_routes, "slots", sheet_music_routes.threading.BoundedSemaphore(1))
    sheet_music_routes.slots.acquire()
    assert post().status_code == 503
    sheet_music_routes.slots.release()
    assert redis.get(count) == "1" and not redis.exists(busy)

    monkeypatch.setattr(sheet_music_routes, "USER_LIMIT", 2)
    assert post().status_code == 200
    response = post()
    assert response.status_code == 429 and response.json()["detail"]["error_code"] == "sheet_music_limit"
    assert 0 < int(response.headers["retry-after"]) <= sheet_music_routes.USER_WINDOW
    assert post("bob").status_code == 200


def test_api_background_has_its_own_budget_and_leaves_a_slot(api_context, monkeypatch):
    client, settings, _ = api_context
    settings.billing.providers = ["google_play"]
    data = midi_bytes([(0, 1, 60)])

    def post(background):
        return client.post("/api/sheet-music" + ("?background=true" if background else ""), content=data,
                           headers={"Authorization": "Bearer alice"})

    monkeypatch.setattr(sheet_music_routes, "BACKGROUND_LIMIT", 1)
    assert post(True).status_code == 200
    response = post(True)
    assert response.status_code == 429 and response.json()["detail"]["error_code"] == "sheet_music_limit"
    # Opened now: still its own budget.
    assert post(False).status_code == 200

    # Background ones hold at most SLOTS - 1: past that they wait, and sheet music opened now still has a slot.
    monkeypatch.setattr(sheet_music_routes, "BACKGROUND_LIMIT", 10)
    sheet_music_routes.background_slots.acquire()
    response = post(True)
    assert response.status_code == 503 and response.headers["retry-after"] == "30"
    assert post(False).status_code == 200
    sheet_music_routes.background_slots.release()
    assert post(True).status_code == 200


def test_a_child_past_its_limits_fails_only_its_file(api_context, monkeypatch):
    client, _, _ = api_context

    class Ended:
        def submit(self, *args):
            raise sheet_music_routes.BrokenProcessPool()

        def shutdown(self, **options):
            pass

    real_pool = sheet_music_routes.pool
    # A file that ends its child on every try: refused, and the next file gets a new pool.
    monkeypatch.setattr(sheet_music_routes, "pool", lambda: Ended())
    response = client.post("/api/sheet-music", content=midi_bytes([(0, 1, 60)]))
    assert response.status_code == 422 and response.json()["detail"]["error_code"] == "sheet_music_failed"
    monkeypatch.setattr(sheet_music_routes, "pool", real_pool)
    assert client.post("/api/sheet-music", content=midi_bytes([(0, 1, 60)])).status_code == 200

    # A file in a pool another file broke: made on the next pool.
    monkeypatch.setattr(sheet_music_routes, "_pool", Ended())
    assert client.post("/api/sheet-music", content=midi_bytes([(0, 1, 60)])).status_code == 200


def test_server_info_offers_sheet_music(api_context):
    client, _, _ = api_context
    assert client.get("/api/server-info").json()["sheet_music"] is True


def stored_job(settings, user_id=None, files=None, **fields):
    """A completed job with its raw result and levels kept, as a worker leaves them."""
    from app import variants
    from app.worker import tasks

    job_id = "job-" + str(len(files or {})) + "-" + (user_id or "none")
    folder = Path(settings.service.data_dir) / "jobs" / job_id
    folder.mkdir(parents=True, exist_ok=True)
    files = files or {"raw": midi_bytes([(0, 1, 60), (1, 2, 64)]), "full": midi_bytes([(0, 2, 60)])}
    for variant, data in files.items():
        (folder / variants.file_name(variant)).write_bytes(data)
    mapping = {"status": "completed", "result": str(folder / variants.RAW_FILE_NAME), "title": "Prelude",
               "variants": variants.stored_field(files), **fields}
    if user_id:
        mapping["user_id"] = user_id
    tasks.redis.hset(tasks.job_key(job_id), mapping=mapping)
    return job_id


def test_a_jobs_own_levels_come_outside_the_users_limits(api_context, monkeypatch):
    client, settings, _ = api_context
    settings.billing.providers = ["google_play"]
    job_id = stored_job(settings, user_id="alice")
    alice = {"Authorization": "Bearer alice", "Accept-Encoding": "identity"}
    # The user's own budgets are spent: a job's levels still come.
    monkeypatch.setattr(sheet_music_routes, "USER_LIMIT", 0)
    monkeypatch.setattr(sheet_music_routes, "BACKGROUND_LIMIT", 0)

    response = client.get(f"/api/transcriptions/{job_id}/sheet-music", headers=alice)
    assert response.status_code == 200
    body = response.json()
    assert body["title"] == "Prelude" and [n["pitch"] for e in body["events"] for n in e.get("notes", [])] == [60, 64]
    full = client.get(f"/api/transcriptions/{job_id}/sheet-music?variant=full", headers=alice).json()
    assert [n["pitch"] for e in full["events"] for n in e.get("notes", [])] == [60]
    xml = client.get(f"/api/transcriptions/{job_id}/sheet-music?variant=full&format=musicxml", headers=alice)
    assert xml.status_code == 200 and b"<score-partwise" in xml.content
    assert xml.headers["content-disposition"] == 'attachment; filename="Prelude.musicxml"'
    assert not any(key.startswith(sheet_music_routes.USER_KEY) for key in sheet_music_routes.redis.keys())

    # Only its owner's, only levels it has, only once it is done.
    assert client.get(f"/api/transcriptions/{job_id}/sheet-music", headers={"Authorization": "Bearer bob"}).status_code == 404
    response = client.get(f"/api/transcriptions/{job_id}/sheet-music?variant=easy", headers=alice)
    assert response.status_code == 404 and response.json()["detail"]["error_code"] == "variant_unavailable"
    assert client.get(f"/api/transcriptions/{job_id}/sheet-music?variant=../x", headers=alice).status_code == 422
    unfinished = stored_job(settings, user_id="alice", files={"raw": midi_bytes([(0, 1, 60)])}, status="processing")
    assert client.get(f"/api/transcriptions/{unfinished}/sheet-music", headers=alice).status_code == 409


def test_a_jobs_own_levels_are_bounded_by_the_job(api_context, monkeypatch):
    client, settings, _ = api_context
    job_id = stored_job(settings)
    url = f"/api/transcriptions/{job_id}/sheet-music"
    monkeypatch.setattr(sheet_music_routes, "JOB_LIMIT", 2)

    # On the background slots: with those taken it waits, uncounted.
    monkeypatch.setattr(sheet_music_routes, "background_slots", sheet_music_routes.threading.BoundedSemaphore(1))
    sheet_music_routes.background_slots.acquire()
    response = client.get(url)
    assert response.status_code == 503 and response.headers["retry-after"] == str(sheet_music_routes.BACKGROUND_RETRY_AFTER)
    sheet_music_routes.background_slots.release()

    assert client.get(url).status_code == 200
    assert client.get(url + "?variant=full").status_code == 200
    response = client.get(url)
    assert response.status_code == 429 and response.json()["detail"]["error_code"] == "sheet_music_limit"
    assert 0 < int(response.headers["retry-after"]) <= sheet_music_routes.JOB_WINDOW


def test_a_jobs_level_too_large_or_gone(api_context, tmp_path):
    client, settings, _ = api_context
    job_id = stored_job(settings, files={"raw": b"M" * (sheet_music.MAX_MIDI_BYTES + 1)})
    response = client.get(f"/api/transcriptions/{job_id}/sheet-music")
    assert response.status_code == 422 and response.json()["detail"]["error_code"] == "sheet_music_failed"

    gone = stored_job(settings, files={"raw": midi_bytes([(0, 1, 60)]), "full": midi_bytes([(0, 1, 60)])})
    (Path(settings.service.data_dir) / "jobs" / gone / "piano-full.mid").unlink()
    assert client.get(f"/api/transcriptions/{gone}/sheet-music?variant=full").status_code == 404

    # A result path outside the job's folder is never read.
    from app.worker import tasks
    outside = tmp_path / "secret.mid"
    outside.write_bytes(midi_bytes([(0, 1, 60)]))
    tasks.redis.hset(tasks.job_key(gone), "result", str(outside))
    response = client.get(f"/api/transcriptions/{gone}/sheet-music")
    assert response.status_code == 500 and response.json()["detail"] == "Invalid result path"


def test_a_jobs_chart_lines_follow_its_lyrics(api_context, monkeypatch):
    import json
    from app import variants
    from tests import chord_songs

    client, settings, _ = api_context
    beats, _ = chord_songs.song_beats(chord_songs.GLEBOKO_TAK, chord_songs.GLEBOKO_TAK_FORM)
    data = chord_songs.midi(beats[:64])
    job_id = stored_job(settings, files={"raw": data, "full": data}, lyrics="1")
    folder = Path(settings.service.data_dir) / "jobs" / job_id
    lines = [{"start": 6.9, "end": 9.0, "text": "a"}, {"start": 13.8, "end": 16.0, "text": "b"}]
    (folder / variants.LYRICS_FILE_NAME).write_text(json.dumps({"source": "captions", "lines": lines}))
    url = f"/api/transcriptions/{job_id}/sheet-music"

    chart = client.get(url).json()["chart"]
    assert [words for words in chart["line_lyrics"] if words] == [[0], [1]]
    assert len(chart["lines"]) == len(chart["line_lyrics"])
    # MusicXML has no lines; a job without lyrics, or lyrics that cannot be read, only has none either.
    assert client.get(url + "?format=musicxml").status_code == 200
    (folder / variants.LYRICS_FILE_NAME).write_text("{not json")
    assert "lines" not in client.get(url).json()["chart"]
    (folder / variants.LYRICS_FILE_NAME).write_text(json.dumps({"lines": [{"start": "x"}, 7, {"start": 7.0}]}))
    assert [w for w in client.get(url).json()["chart"]["line_lyrics"] if w] == [[2]]
    from app.worker import tasks
    tasks.redis.hdel(tasks.job_key(job_id), "lyrics")
    assert "lines" not in client.get(url).json()["chart"]

    # The file sent to POST /api/sheet-music has no lyrics.
    assert "lines" not in client.post("/api/sheet-music", content=data).json()["chart"]


def json_body(data: bytes, lyrics=None) -> dict:
    return {"midi": base64.b64encode(data).decode(), **({"lyrics": lyrics} if lyrics is not None else {})}


def test_a_chart_made_again_follows_the_lyrics_sent(api_context):
    """A song kept by the app, whose job is long gone, gets the same chart the job's own request gives."""
    from app import variants
    from tests import chord_songs

    client, settings, _ = api_context
    beats, _ = chord_songs.song_beats(chord_songs.GLEBOKO_TAK, chord_songs.GLEBOKO_TAK_FORM)
    data = chord_songs.midi(beats[:64])
    lines = [(6.9, 9.0, "a"), (None, None, "?"), (13.8, 16.0, "b")]
    job_id = stored_job(settings, files={"raw": data, "full": data}, lyrics="1")
    (Path(settings.service.data_dir) / "jobs" / job_id / variants.LYRICS_FILE_NAME).write_text(
        json.dumps({"lines": [{"start": s, "end": e, "text": t} for s, e, t in lines]}))
    of_job = client.get(f"/api/transcriptions/{job_id}/sheet-music").json()

    sent = client.post("/api/sheet-music", json=json_body(data, lines))
    assert sent.status_code == 200
    assert sent.json()["chart"] == of_job["chart"] and sent.json()["events"] == of_job["events"]
    assert [words for words in sent.json()["chart"]["line_lyrics"] if words] == [[0], [2]]
    # Without lyrics it is what the raw file gives.
    raw = client.post("/api/sheet-music", content=data).json()
    for lyrics in (None, []):
        assert client.post("/api/sheet-music", json=json_body(data, lyrics)).json() == raw
    assert client.post("/api/sheet-music?format=musicxml", json=json_body(data, lines)).status_code == 200


@pytest.mark.parametrize("body", [
    b"", b"{", b"[]", b"7", b"null", b"{}", b'{"midi": 5}', b'{"midi": "%%%"}', b'{"midi": "\xff"}', pytest.param(b"[" * 200_000, id="deep"),
    b'{"midi": "", "lyrics": 1}', b'{"midi": "", "lyrics": [1]}', b'{"midi": "", "lyrics": [[1, 2]]}',
    b'{"midi": "", "lyrics": {"a": 1}}', b'{"midi": "TVRoZA=="}',
])
def test_a_json_body_that_is_not_as_documented_is_refused(api_context, body):
    client, _, _ = api_context
    response = client.post("/api/sheet-music", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json()["detail"]["error_code"] == "sheet_music_failed"


def test_a_json_body_is_bounded_and_its_odd_lines_only_left_out(api_context):
    client, settings, _ = api_context
    data = midi_bytes([(i, i + 1, 60 + i % 12) for i in range(64)])
    headers = {"Content-Type": "application/json; charset=utf-8"}
    assert client.post("/api/sheet-music", content=b" " * (sheet_music_routes.MAX_JSON_BYTES + 1),
                       headers=headers).status_code == 413
    assert client.post("/api/sheet-music", content=(b" " * 1_000_000 for _ in range(4)), headers=headers).status_code == 413
    # A MIDI file past its own limit is refused in JSON too.
    assert client.post("/api/sheet-music", json=json_body(b"M" * (sheet_music.MAX_MIDI_BYTES + 1))).status_code == 422

    odd = '[[NaN, 2, "a"], [Infinity, 3, "b"], [-1, 0, "c"], [true, 1, "d"], [1' + "0" * 400 + ', 1, "e"], [4, 1, 7], ' \
          '[8, "x", "' + "w" * 5000 + '"]]'
    body = json.dumps(json_body(data))[:-1] + ', "lyrics": ' + odd + "}"
    response = client.post("/api/sheet-music", content=body, headers=headers)
    assert response.status_code == 200
    many = [[i / 100, i / 100 + 1, "la"] for i in range(5000)]
    chart = client.post("/api/sheet-music", json=json_body(data, many)).json()["chart"]
    assert max(i for words in chart["line_lyrics"] for i in words) < 3000

    # The same limits and sign-in as the raw file.
    settings.billing.providers = ["google_play"]
    assert client.post("/api/sheet-music", json=json_body(data)).status_code == 401


def test_revisions_are_told_with_the_sheet_music_and_by_the_server(api_context):
    client, _, _ = api_context
    answer = client.post("/api/sheet-music", content=midi_bytes([(0, 1, 60)])).json()
    assert answer["revisions"] == sheet_music.REVISIONS
    assert client.get("/api/server-info").json()["sheet_music_revisions"] == sheet_music.REVISIONS


# What each revision makes of the songs below. Other digests mean that the same file now gets other sheet music or
# another chart: raise that number in sheet_music.REVISIONS, so apps offer it, and put the new digest here.
REVISION_DIGESTS = {"score": (1, "03f66e43099220a5"), "chart": (7, "86a9b07cbf11891a")}


def test_a_changed_output_raises_its_revision():
    from tests import chord_songs

    beats, _ = chord_songs.song_beats(chord_songs.GLEBOKO_TAK, chord_songs.GLEBOKO_TAK_FORM)
    song = chord_songs.midi(beats)
    words = [(i * 7.0, i * 7.0 + 5, ["first words", "some other line", "come back again"][i % 3]) for i in range(30)]
    tune = [(i * 0.75, i * 0.75 + 0.7, 60 + i * 7 % 24) for i in range(200)]
    bass = [(i * 3.0, i * 3.0 + 2.5, 36 + i * 5 % 12) for i in range(50)]
    waltz = midi_bytes(tune + bass, [(0, mido.MetaMessage("time_signature", numerator=3, denominator=4))])
    digests = {"score": hashlib.sha256(), "chart": hashlib.sha256()}
    for data, lyrics in ((song, None), (song, words), (waltz, None), (waltz, words)):
        score = sheet_music.generate(data, "Song", lyrics).as_json()
        chart = score.pop("chart")
        del score["revisions"]
        for name, part in (("score", score), ("chart", chart)):
            digests[name].update(json.dumps(part, sort_keys=True).encode())
    assert {name: (sheet_music.REVISIONS[name], digest.hexdigest()[:16]) for name, digest in digests.items()} \
        == REVISION_DIGESTS
