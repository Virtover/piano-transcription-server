import bisect
import io
import json
import math
import random

import mido
import numpy as np
import pytest

import chord_songs as songs
from app import chord_model, chords, sheet_music


def chart_of(data: bytes) -> dict:
    return sheet_music.generate(data).chart


def chord_at(chart: dict, position: int) -> str | None:
    """The chord sounding at a grid position, as a symbol (F#m7, D/F#)."""
    starts = [change["start"] for change in chart["changes"]]
    index = chart["changes"][bisect.bisect_right(starts, position) - 1]["chord"]
    if index is None:
        return None
    chord = chart["chords"][index]
    return chord["root"] + chord["quality"] + ("/" + chord["bass"] if "bass" in chord else "")


def accuracy(chart: dict, beats: list[str]) -> float:
    return sum(chord_at(chart, i * sheet_music.DIVISIONS) == symbol for i, symbol in enumerate(beats)) / len(beats)


GLEBOKO_BEATS, GLEBOKO_SECTIONS = songs.song_beats(songs.GLEBOKO_TAK, songs.GLEBOKO_TAK_FORM)


@pytest.mark.parametrize("playing", [
    {},
    # A band that speeds up by a fifth over the song and wavers from beat to beat, played loosely.
    {"drift": 0.2, "wobble": 0.06, "jitter": 0.1},
    {"bpm": 120, "drift": -0.15, "wobble": 0.03, "jitter": 0.05, "seed": 7},
], ids=["steady", "speeding-up", "slowing-down"])
def test_chords_in_their_bars_whatever_the_tempo(playing):
    chart = chart_of(songs.midi(GLEBOKO_BEATS, **playing))
    assert chart["metered"] is True
    assert accuracy(chart, GLEBOKO_BEATS) >= 0.95
    assert chart["key"] == {"tonic": "D", "pc": 2, "mode": "major", "fifths": 2}
    assert chart["meter"] == [4, 4]
    tempo = chart["tempo"]
    assert tempo["min"] <= tempo["bpm"] <= tempo["max"]
    assert tempo["steady"] == (not playing)


def test_sections_are_found_and_named():
    chart = chart_of(songs.midi(GLEBOKO_BEATS, drift=0.1, wobble=0.04, jitter=0.08))
    sections = chart["sections"]
    named = [(s["name"], s["start"], s["end"]) for s in sections]
    # The intro has the verse's chords, so it is part of the first verse; the rest is the song's form.
    # Sections with the same chords back to back are one, played twice: "bridge x2", not bridge 1 and 2.
    # Without words, a verse and a chorus are often the same chords: the parts are numbered by their music only.
    assert named == [("section", 0, 12), ("section", 12, 20), ("section", 20, 32), ("section", 32, 40),
                     ("section", 40, 56), ("section", 56, 72)]
    assert [s.get("times", 1) for s in sections] == [1, 1, 1, 1, 2, 2]
    assert [s["number"] for s in sections] == [1, 2, 1, 2, 3, 2]
    choruses = [s for s in sections if s["number"] == 2]
    assert len({s["group"] for s in choruses}) == 1
    assert "repeat_of" not in choruses[0] and all(s["repeat_of"] == 1 for s in choruses[1:])


def test_a_file_whose_bars_mean_nothing_has_chords_by_time():
    # Transkun's fixed 120 BPM on a song at 70: the bars are not the song's.
    data = songs.midi(GLEBOKO_BEATS, tempo_map=False, drift=0.1, wobble=0.04, jitter=0.08)
    chart = chart_of(data)
    assert chart["metered"] is False
    assert chart["tempo"] is None and chart["meter"] is None
    assert chart["section_unit"] == "changes"
    # Each beat of the song, by its time.
    seconds = []
    elapsed = 0.0
    for i in range(len(GLEBOKO_BEATS)):
        length = 60 / (70 * (1 + 0.1 * i / len(GLEBOKO_BEATS)) * (1 + 0.04 * math.sin(i / 3.0)))
        seconds.append(elapsed + length / 2)
        elapsed += length
    times = [change["seconds"] for change in chart["changes"]]
    right = 0
    for symbol, second in zip(GLEBOKO_BEATS, seconds):
        index = chart["changes"][bisect.bisect_right(times, second) - 1]["chord"]
        chord = chart["chords"][index] if index is not None else None
        right += chord is not None and chord["root"] + chord["quality"] == symbol
    assert right / len(GLEBOKO_BEATS) >= 0.85


def test_a_quantized_file_without_a_tempo_map_is_metered():
    # A notation program's file: one tempo, every note on the grid.
    beats = [chord for bar in ("C", "Am", "F", "G7") for chord in [bar] * 4]
    notes = []
    for i, symbol in enumerate(beats):
        root, quality, _ = songs.parse(symbol)
        notes.extend((i, i + 1, 48 + (root + t) % 12 + 12 * (t > 0)) for t in songs.QUALITY_TONES[quality])
    chart = chart_of(midi_bytes(notes, [(0, mido.MetaMessage("set_tempo", tempo=600_000))]))
    assert chart["metered"] is True
    assert chart["tempo"] == {"bpm": 100, "min": 100, "max": 100, "steady": True}
    assert accuracy(chart, beats) == 1.0


def test_chord_qualities_slash_chords_and_spelling():
    bars = ["C", "Fmaj7", "Dm7", "G7", "Csus4", "C/E", "Bb", "Am"]
    beats = [chord for bar in bars for chord in [bar] * 4]
    notes = []
    for i, symbol in enumerate(beats):
        root, quality, bass = songs.parse(symbol)
        notes.append((i, i + 1, 36 + (bass if bass is not None else root)))
        notes.extend((i, i + 1, 60 + (root + t) % 12) for t in songs.QUALITY_TONES[quality])
    chart = chart_of(midi_bytes(notes, [(0, mido.MetaMessage("set_tempo", tempo=500_000))]))
    assert [chord_at(chart, i * 16) for i in range(len(bars))] == bars
    simple = {c["root"] + c["simple"] for c in chart["chords"]}
    assert simple == {"C", "F", "Dm", "G7", "Bb", "Am"}
    slash = next(c for c in chart["chords"] if "bass" in c)
    assert (slash["root_pc"], slash["bass_pc"]) == (0, 4)


@pytest.mark.parametrize("fifths, mode, names", [
    (2, "major", {10: "Bb", 6: "F#", 0: "C", 8: "G#", 3: "Eb"}),
    (-3, "major", {1: "Db", 8: "Ab", 11: "B", 6: "Gb"}),   # the flat sixth as B, not Cb
    (-1, "minor", {10: "Bb", 1: "C#", 3: "Eb", 2: "D"}),
    (6, "major", {5: "E#", 10: "A#", 0: "C"}),   # E# in its scale, C not B#
])
def test_roots_are_spelled_as_steps_of_the_key(fifths, mode, names):
    spelling = chords.Spelling(fifths, mode)
    assert {pc: spelling.name(pc) for pc in names} == names


def test_close_relative_keys_are_both_named():
    # Am and C alike: the chart names both.
    beats = [chord for bar in ("Am", "C", "Am", "C", "F", "G", "Am", "C") for chord in [bar] * 4]
    notes = []
    for i, symbol in enumerate(beats):
        root, quality, _ = songs.parse(symbol)
        notes.extend((i, i + 1, 57 + (root + t - 9) % 12) for t in songs.QUALITY_TONES[quality])
    key = chart_of(midi_bytes(notes, [(0, mido.MetaMessage("set_tempo", tempo=500_000))]))["key"]
    assert {key["tonic"], key.get("relative", {}).get("tonic")} == {"A", "C"}


def test_the_files_own_key_is_kept():
    data = midi_bytes([(i, i + 1, 60 + (i % 3) * 4) for i in range(16)],
                      [(0, mido.MetaMessage("key_signature", key="Eb"))])
    key = chart_of(data)["key"]
    assert key["tonic"] == "Eb" and "relative" not in key


def test_silence_is_no_chord():
    # A silence of GAP_BEATS or more is no chord; a shorter one (a break, a part the transcription missed) keeps
    # the chord before it, as a chord sheet goes on through it.
    gap = chords.GAP_BEATS
    chart = chart_of(midi_bytes([(0, 4, 60), (0, 4, 64), (0, 4, 67), (4 + gap, 8 + gap, 62), (4 + gap, 8 + gap, 65),
                                 (4 + gap, 8 + gap, 69)]))
    assert chord_at(chart, 0) == "C" and chord_at(chart, (4 + gap // 2) * 4) is None and chord_at(chart, (5 + gap) * 4) == "Dm"
    chart = chart_of(midi_bytes([(0, 4, 60), (0, 4, 64), (0, 4, 67), (12, 16, 62), (12, 16, 65), (12, 16, 69)]))
    assert chord_at(chart, 0) == "C" and chord_at(chart, 8 * 4) == "C" and chord_at(chart, 13 * 4) == "Dm"


def test_the_chart_comes_with_the_score_as_json():
    body = json.loads(sheet_music.render(songs.midi(GLEBOKO_BEATS[:64]), "Głęboko tak", musicxml=False))
    chart = body["chart"]
    assert set(chart) == {"metered", "key", "tempo", "meter", "chords", "changes", "sections", "section_unit"}
    for change in chart["changes"]:
        assert 0 <= change["measure"] < len(body["measures"])
        assert change["chord"] is None or 0 <= change["chord"] < len(chart["chords"])
    starts = [change["start"] for change in chart["changes"]]
    assert starts == sorted(set(starts))


def test_random_files_always_make_a_chart_within_bounds():
    rng = random.Random(11)
    for _ in range(30):
        notes = [(start := rng.uniform(0, 200), start + rng.uniform(0.05, 12), rng.randint(21, 108))
                 for _ in range(rng.randint(1, 400))]
        meta = [(rng.uniform(0, 200), mido.MetaMessage("set_tempo", tempo=rng.randint(200_000, 2_000_000)))
                for _ in range(rng.randint(0, 50))]
        if rng.random() < 0.3:
            meta.append((rng.uniform(0, 100), mido.MetaMessage("time_signature", numerator=rng.choice((2, 3, 5, 6, 7, 12)),
                                                                denominator=rng.choice((2, 4, 8)))))
        score = sheet_music.generate(midi_bytes(notes, meta))
        chart = score.chart
        json.dumps(chart)
        units = len(score.measures) if chart["section_unit"] == "bars" else len(chart["changes"])
        for section in chart["sections"]:
            assert 0 <= section["start"] < section["end"] <= units
        assert chart["sections"] == sorted(chart["sections"], key=lambda s: s["start"])


def test_the_largest_file_stays_fast(monkeypatch):
    """The limits' worst case, a dense hour of notes on a tempo map, in well under the child's CPU limit."""
    import time
    rng = random.Random(3)
    beats = 2_800 * 4
    meta = [(i, mido.MetaMessage("set_tempo", tempo=rng.randint(700_000, 900_000))) for i in range(beats)]
    notes = [(start := rng.uniform(0, beats - 10), start + rng.uniform(0.1, 8), rng.randint(30, 90))
             for _ in range(sheet_music.MAX_NOTES - 10)]
    data = midi_bytes(notes, meta)
    assert len(data) <= sheet_music.MAX_MIDI_BYTES
    started = time.process_time()
    chart = chart_of(data)
    assert time.process_time() - started < sheet_music.CHILD_CPU_SECONDS / 6
    assert len(chart["chords"]) <= 12 * len(chords.CHORDS) * 12 * 12


def midi_bytes(notes, meta=(), ticks_per_beat=480) -> bytes:
    """A one-track MIDI file of (start beat, end beat, pitch) notes and (beat, MetaMessage) meta events."""
    midi = mido.MidiFile(ticks_per_beat=ticks_per_beat)
    track = mido.MidiTrack()
    midi.tracks.append(track)
    events = [(round(beat * ticks_per_beat), 0, message) for beat, message in meta]
    for start, end, pitch in notes:
        events.append((round(start * ticks_per_beat), 2, mido.Message("note_on", note=pitch, velocity=80)))
        events.append((round(end * ticks_per_beat), 1, mido.Message("note_off", note=pitch)))
    events.sort(key=lambda event: event[:2])
    last = 0
    for tick, _, message in events:
        track.append(message.copy(time=tick - last))
        last = tick
    buffer = io.BytesIO()
    midi.save(file=buffer)
    return buffer.getvalue()


def test_musicxml_writes_the_chord_symbols():
    import xml.etree.ElementTree as ElementTree
    beats = [chord for bar in ("D", "Bm7", "G/B", "Asus4") for chord in [bar] * 4]
    notes = []
    for i, symbol in enumerate(beats):
        root, quality, bass = songs.parse(symbol)
        notes.append((i, i + 1, 36 + (bass if bass is not None else root)))
        notes.extend((i, i + 1, 60 + (root + t) % 12) for t in songs.QUALITY_TONES[quality])
    data = midi_bytes(notes, [(0, mido.MetaMessage("set_tempo", tempo=500_000))])
    root = ElementTree.fromstring(sheet_music.render(data, "x", musicxml=True).split(b"\n", 2)[2])
    harmonies = [(h.findtext("root/root-step"), h.findtext("root/root-alter"), h.find("kind").get("text"),
                  h.findtext("bass/bass-step")) for h in root.iter("harmony")]
    assert harmonies == [("D", None, "", None), ("B", None, "m7", None), ("G", None, "", "B"),
                         ("A", None, "sus4", None)]


def test_the_model_leaves_out_a_faint_colour_and_keeps_a_played_one():
    states = chords._states(0, "major")
    beats = [(4 * t, 4 * t + 4, chords.CHANGE_BAR if t % 4 == 0 else chords.CHANGE_BEAT) for t in range(4)]
    learned = np.full((4, chord_model.NONE + 1), -12.0)
    learned[:, 7 * chord_model.QUALITIES] = -0.01          # G, surely no G7
    learned[:, 7 * chord_model.QUALITIES + 2] = -5.0

    def quality(seventh, learned):
        heard = [[0, 0, 1.0, 0, 0, seventh, 0, 1.5, 0, 0, 0, 1.0]] * 4
        path = chords._qualities([7 * chord_model.QUALITIES] * 4, heard, beats, states, learned)
        return {chords.CHORDS[states[s][1]][0] for s in path}
    assert quality(0.9, None) == {"7"} and quality(0.9, learned) == {""}
    assert quality(2.0, None) == quality(2.0, learned) == {"7"}


def test_a_chord_with_tones_that_do_not_sound_fits_less():
    states = chords._states(0, "major")
    c_major = next(i for i, s in enumerate(states) if s[:2] == (0, 0))
    a_minor_7 = next(i for i, s in enumerate(states) if s[0] == 9 and chords.CHORDS[s[1]][0] == "m7")
    # C E G: C major and A minor seventh (A C E G) both hold every tone that sounds; C fits better before its
    # cost is counted, as the share of the chord's tones that sound is part of the fit.
    fits = chords._emissions([[1.0, 0, 0, 0, 1.0, 0, 0, 1.0, 0, 0, 0, 0]], [None], states)[0]
    assert fits[c_major] + states[c_major][3] > fits[a_minor_7] + states[a_minor_7][3]
    # A C E G with A held longest: A minor seventh.
    fits = chords._emissions([[1.0, 0, 0, 0, 1.0, 0, 0, 1.0, 0, 2.0, 0, 0]], [None], states)[0]
    assert fits[a_minor_7] > fits[c_major]


@pytest.fixture
def templates_only(monkeypatch):
    """The chords chosen by their templates alone, without the learned model (app.chord_model)."""
    monkeypatch.setattr(chord_model, "_load", lambda: None)


def test_a_passage_played_again_reads_alike(templates_only):
    # How repeats vote, before the learned model has its say (which reads the bar alone as Am7).
    # C Am F G four times, each bar's chord in the middle register with its root in the bass; in the third time,
    # the C bar is played as A C E with no bass, which alone reads as Am. Its repeats say C.
    progression = [(0, 4, 7), (9, 0, 4), (5, 9, 0), (7, 11, 2)]
    notes = []
    for time in range(4):
        for bar, tones in enumerate(progression):
            start = (time * 4 + bar) * 4
            if time == 2 and bar == 0:
                notes.extend((start + beat, start + beat + 1, pitch) for beat in range(4) for pitch in (57, 60, 64))
                continue
            notes.append((start, start + 4, 36 + tones[0]))
            notes.extend((start + beat, start + beat + 1, 60 + pc) for beat in range(4) for pc in tones)
    chart = chart_of(midi_bytes(notes, [(0, mido.MetaMessage("set_tempo", tempo=500_000))]))
    assert [chord_at(chart, bar * 16) for bar in range(16)] == ["C", "Am", "F", "G"] * 4


def test_a_beat_read_otherwise_in_one_playing_takes_its_repeats_chord():
    states = chords._states(0, "major")
    of = {name: next(i for i, s in enumerate(states) if s[0] == root and chords.CHORDS[s[1]][0] == "")
          for name, root in (("C", 0), ("F", 5), ("G", 7), ("A", 9))}
    tones = {"C": (0, 4, 7), "F": (5, 9, 0), "G": (7, 11, 2), "A": (9, 1, 4)}
    progression = ["C", "F", "G", "C"]

    def song(times):
        beats, weights, path = [], [], []
        for t in range(times * 4 * 4):
            beats.append((t, t + 1, chords.CHANGE_BAR if t % 4 == 0 else chords.CHANGE_BEAT))
            name = progression[t // 4 % 4]
            weights.append([1.0 if pc in tones[name] else 0.0 for pc in range(12)])
            path.append(of[name])
        return beats, weights, path

    # Played six times, one beat of one playing read as A: its five repeats outvote it
    beats, weights, path = song(6)
    odd = list(path)
    odd[2 * 16 + 1] = of["A"]
    assert chords._vote(odd, weights, beats, states) == path
    # Played twice: one repeat never changes a chord (it may be a turnaround of its own)
    beats, weights, path = song(2)
    odd = list(path)
    odd[1] = of["A"]
    assert chords._vote(odd, weights, beats, states) == odd


def test_repeats_are_compared_within_a_horizon(monkeypatch):
    # The work grows linearly with the song: a bar is compared only with those within POOL_HORIZON bars.
    monkeypatch.setattr(chords, "POOL_HORIZON", 8)
    calls = []
    original = chords.np.einsum
    monkeypatch.setattr(chords.np, "einsum", lambda *a, **k: calls.append(1) or original(*a, **k))
    beats = [(i, i + 1, chords.CHANGE_BAR if i % 4 == 0 else chords.CHANGE_BEAT) for i in range(4 * 200)]
    weights = [[1.0 if pc in (0, 4, 7) else 0.0 for pc in range(12)] for _ in beats]
    assert len(chords._pool_repeats(weights, beats)) == len(beats)
    assert len(calls) == 8 - chords.POOL_BARS + 1


def test_an_odd_meter_with_too_many_beats_has_sheet_music_without_a_chart(monkeypatch):
    monkeypatch.setattr(chords, "MAX_BEATS", 100)
    data = midi_bytes([(i, i + 1, 60) for i in range(60)],
                      [(0, mido.MetaMessage("time_signature", numerator=7, denominator=16))])
    score = sheet_music.generate(data)
    assert score.chart is None and score.events
    assert "chart" not in json.loads(sheet_music.render(data, None, musicxml=False))
    assert b"<harmony" not in sheet_music.render(data, None, musicxml=True)


def test_a_fault_in_the_chart_never_costs_the_sheet_music(monkeypatch):
    def broken(*args, **kwargs):
        raise ZeroDivisionError()

    monkeypatch.setattr(chords, "chart", broken)
    score = sheet_music.generate(midi_bytes([(0, 1, 60)]))
    assert score.chart is None and score.events


def test_a_compound_meter_has_its_chords_on_dotted_quarters(templates_only):
    # The grid: chords on dotted quarters. The learned model, trained mostly in 4/4, holds C over a beat-long F.
    # 6/8: two beats of three eighths a bar; C for a bar, then F and G a beat each.
    beats = ["C", "C", "F", "G"] * 4
    notes = []
    for i, symbol in enumerate(beats):
        root, quality, _ = songs.parse(symbol)
        notes.append((i * 1.5, i * 1.5 + 1.5, 36 + root))
        notes.extend((i * 1.5, i * 1.5 + 1.5, 60 + (root + t) % 12) for t in songs.QUALITY_TONES[quality])
    chart = chart_of(midi_bytes(notes, [(0, mido.MetaMessage("time_signature", numerator=6, denominator=8))]))
    assert chart["meter"] == [6, 8]
    assert [chord_at(chart, i * 6) for i in range(len(beats))] == beats


def test_a_chart_without_bars_is_still_written_in_lines_and_sections():
    chart = chart_of(songs.midi(GLEBOKO_BEATS, tempo_map=False, drift=0.1, wobble=0.04, jitter=0.08))
    lines, changes = chart["lines"], chart["changes"]
    # Lines cover every change once, in order, a few chords each.
    assert lines[0][0] == 0 and lines[-1][1] == len(changes)
    assert all(a[1] == b[0] for a, b in zip(lines, lines[1:])) and all(1 <= end - start <= 8 for start, end in lines)

    def line(start, end):
        return " ".join(chart["chords"][c["chord"]]["root"] + chart["chords"][c["chord"]]["simple"]
                        for c in changes[start:end] if c["chord"] is not None)

    # The verse's line, as the chord sheet writes it, is found as a line of its own.
    assert sum(line(*span) == "D F#m G A" for span in lines) >= 2
    sections = chart["sections"]
    assert sections[0]["start"] == 0 and sections[-1]["end"] == len(changes)
    assert all(s["name"] == "section" for s in sections)
    starts = {start for start, _ in lines}
    assert all(s["start"] in starts for s in sections)


def test_a_metered_chart_counts_its_sections_in_bars():
    chart = chart_of(songs.midi(GLEBOKO_BEATS))
    assert chart["section_unit"] == "bars" and "lines" not in chart


# --- the pedal, gaps, and lines of lyrics ------------------------------------------------------------------------


def pedal(beat: float, down: bool) -> tuple[float, mido.Message]:
    return beat, mido.Message("control_change", control=sheet_music.SUSTAIN_PEDAL, value=127 if down else 0)


def test_the_pedal_holds_notes_for_the_chart_only(monkeypatch):
    # A broken chord, each tone struck short and held by the pedal to the bar's end: the chart hears them sound
    # together; the score keeps the notes as played.
    notes = [(beat, beat + 0.25, pitch) for beat, pitch in enumerate((45, 60, 64, 67))]
    data = midi_bytes(notes, [pedal(0, True), pedal(3.9, False), (0, mido.MetaMessage("set_tempo", tempo=500_000))])
    heard = []
    chart = chords.chart
    monkeypatch.setattr(chords, "chart", lambda notes, *args: heard.extend(notes) or chart(notes, *args))
    score = sheet_music.generate(data)
    step = sheet_music.DIVISIONS
    assert [(n.pitch, n.start, n.end) for n in heard] == [(45, 0, 4 * step), (60, step, 4 * step),
                                                          (64, 2 * step, 4 * step), (67, 3 * step, 4 * step)]
    assert {e.duration for e in score.events if e.notes} == {1}     # sixteenths, as played


def test_held_ends_stop_at_the_pedal_or_the_same_key():
    raw = [(0, 100, 60, 0), (200, 300, 60, 0), (0, 100, 64, 0), (0, 100, 67, 1)]
    pedals = [(0, 50, 1000)]
    # 60 held until it is struck again, then until the pedal is up; 64 until the pedal; channel 1 has none.
    assert sheet_music._held_ends(raw, pedals) == [200, 1000, 1000, 100]
    assert sheet_music._held_ends(raw, []) == [100, 300, 100, 100]


def test_a_short_silence_keeps_its_chord():
    notes = [(0, 4, 48), (0, 4, 60), (0, 4, 64), (0, 4, 67), (6, 12, 50), (6, 12, 62), (6, 12, 65), (6, 12, 69)]
    chart = chart_of(midi_bytes(notes, [(0, mido.MetaMessage("set_tempo", tempo=500_000))]))
    assert [chord_at(chart, beat * 4) for beat in (0, 4, 5, 6)] == ["C", "C", "C", "Dm"]


def sung(starts: list[float], seconds: float = 2.0) -> list[tuple[float, float, str]]:
    """Lyric lines starting at starts, each a few words of its own."""
    return [(start, start + seconds, f"line {i} words") for i, start in enumerate(starts)]


def bar_seconds(score, bar: int, beats: float = 0.0) -> float:
    if bar >= len(score.measures):
        return score.seconds
    measure = score.measures[bar]
    following = score.measures[bar + 1].seconds if bar + 1 < len(score.measures) else score.seconds
    return measure.seconds + (following - measure.seconds) * beats / 4


def test_lines_follow_the_lyrics_in_bars():
    data = songs.midi(GLEBOKO_BEATS, drift=0.1, wobble=0.04)
    score = sheet_music.generate(data)
    # Lines sung from bar 4 (a pickup an eighth before it), bar 6, bar 8 on its second beat, and two in bar 10.
    starts = [bar_seconds(score, 3, 3.5), bar_seconds(score, 6), bar_seconds(score, 8, 1),
              bar_seconds(score, 10, 0.2), bar_seconds(score, 10, 1.4)]
    chart = sheet_music.generate(data, lyrics=sung(starts)).chart
    lines, lyrics = chart["lines"], chart["line_lyrics"]
    assert [line for line, words in zip(lines, lyrics) if words] == [[4, 6], [6, 8], [8, 10], [10, 12]]
    assert [words for words in lyrics if words] == [[0], [1], [2], [3, 4]]
    # Lines cover every bar in order, none longer than two phrases, and break at every section.
    assert lines[0][0] == 0 and lines[-1][1] == len(score.measures)
    assert all(a[1] == b[0] for a, b in zip(lines, lines[1:]))
    assert all(end - start <= 2 * chords.PHRASE_BARS for start, end in lines)
    assert {s["start"] for s in chart["sections"]} <= {start for start, _ in lines}
    # Without lyrics, the chart has no lines of its own; the score is the same either way.
    plain = sheet_music.generate(data).chart
    assert "lines" not in plain and "line_lyrics" not in plain
    assert plain["changes"] == chart["changes"]


def test_lines_follow_the_lyrics_without_bars():
    data = songs.midi(GLEBOKO_BEATS, tempo_map=False, drift=0.1, wobble=0.04, jitter=0.08)
    plain = sheet_music.generate(data).chart
    assert plain["metered"] is False
    changes = plain["changes"]
    # A line starting with a change, and one starting halfway through a long chord.
    long = max(range(len(changes) - 1), key=lambda i: changes[i + 1]["start"] - changes[i]["start"])
    middle = (changes[long]["seconds"] + changes[long + 1]["seconds"]) / 2
    chart = sheet_music.generate(data, lyrics=sung([changes[3]["seconds"] + 0.05, middle])).chart
    new = chart["changes"]
    assert len(new) == len(changes) + 1
    starts = [change["start"] for change in new]
    assert starts == sorted(set(starts))
    split = next(i for i, change in enumerate(new) if change not in changes)
    assert new[split]["chord"] == new[split - 1]["chord"]
    lines, lyrics = chart["lines"], chart["line_lyrics"]
    assert [line[0] for line, words in zip(lines, lyrics) if words] == [3, split]
    assert lines[0][0] == 0 and lines[-1][1] == len(new) and all(a[1] == b[0] for a, b in zip(lines, lines[1:]))
    for section in chart["sections"]:
        assert 0 <= section["start"] < section["end"] <= len(new)
        assert section["start"] in {start for start, _ in lines}


def test_lyric_times_that_mean_nothing_are_left_out():
    data = songs.midi(GLEBOKO_BEATS[:64])
    hostile = [(math.nan, 1.0, "a"), (math.inf, 1.0, "a"), (-1.0, 1.0, "a"), (1e300, 1e301, "a"), ("1", 2, "a"), None,
               (True, 2.0, "a")] + [(5.0, 7.0, "la " * 1000)] * (chords.MAX_LYRIC_LINES + 10)
    chart = sheet_music.generate(data, lyrics=hostile).chart
    assert len(chart["line_lyrics"]) == len(chart["lines"])
    indices = [i for words in chart["line_lyrics"] for i in words]
    assert indices == list(range(7, chords.MAX_LYRIC_LINES))
    # None of them usable: no lines, as without lyrics.
    assert "lines" not in sheet_music.generate(data, lyrics=sung([math.nan, -3.0, 1e9])).chart


def test_random_lyrics_make_lines_within_bounds():
    rng = random.Random(5)
    for tempo_map in (True, False):
        data = songs.midi(GLEBOKO_BEATS[:96], tempo_map=tempo_map, jitter=0.1, seed=rng.randint(0, 99))
        for _ in range(10):
            starts = [rng.uniform(-5, 120) for _ in range(rng.randint(1, 60))]
            score = sheet_music.generate(data, lyrics=sung(starts))
            chart = score.chart
            units = len(score.measures) if chart["metered"] else len(chart["changes"])
            lines = chart["lines"]
            assert lines[0][0] == 0 and lines[-1][1] == units
            assert all(start < end for start, end in lines) and all(a[1] == b[0] for a, b in zip(lines, lines[1:]))
            if "line_lyrics" in chart:
                assert sorted(i for words in chart["line_lyrics"] for i in words) == sorted(
                    i for i, s in enumerate(starts) if 0 <= s < score.seconds)
            for section in chart["sections"]:
                assert 0 <= section["start"] < section["end"] <= units


def test_lyric_lines_close_together_share_a_line():
    # Captions split lines anywhere: a line sung within MIN_LINE_BARS (without bars, MIN_LINE_BEATS) of the one
    # before is on its line.
    data = songs.midi(GLEBOKO_BEATS[:64])
    score = sheet_music.generate(data)
    starts = [bar_seconds(score, 4), bar_seconds(score, 5), bar_seconds(score, 6, 2.2), bar_seconds(score, 9)]
    chart = sheet_music.generate(data, lyrics=sung(starts)).chart
    assert [(line[0], words) for line, words in zip(chart["lines"], chart["line_lyrics"]) if words] == \
        [(4, [0, 1]), (7, [2]), (9, [3])]
    unmetered = songs.midi(GLEBOKO_BEATS[:64], tempo_map=False)
    beat = 60 / 70
    chart = sheet_music.generate(unmetered, lyrics=sung([10 * beat, 13 * beat, 30 * beat])).chart
    assert [words for words in chart["line_lyrics"] if words] == [[0, 1], [2]]


def test_endless_pedalling_is_bounded(monkeypatch):
    monkeypatch.setattr(sheet_music, "MAX_NOTES", 50)
    meta = [pedal(i / 10, i % 2 == 0) for i in range(400)]
    chart = chart_of(midi_bytes([(0, 4, 60), (0, 4, 64), (0, 4, 67)], meta))
    assert chord_at(chart, 0) == "C"


def test_sections_follow_the_lyrics():
    # Głęboko tak sung: verses of new words, a chorus whose words come back, a bridge sung twice, and bars with no
    # words (the intro, an interlude). The intro has the verse's chords: only the words tell them apart.
    beats, form = songs.song_beats(songs.GLEBOKO_TAK, songs.GLEBOKO_TAK_FORM)
    data = songs.midi(beats)
    score = sheet_music.generate(data)
    lines = []
    verses = 0
    for name, start, end in form:
        verses += name == "verse"
        for k, bar in enumerate(range(start, end, 2)):
            text = {"verse": f"v{verses}a{k} v{verses}b{k} v{verses}c{k} v{verses}d{k}", "chorus": f"deep so deep c{k} glory{k}",
                    "bridge": f"rise and shine b{k} again{k}"}.get(name)
            if text:
                lines.append((bar_seconds(score, bar), bar_seconds(score, bar + 2) - 0.1, text))
    sections = sheet_music.generate(data, lyrics=lines).chart["sections"]
    assert [(s["name"], s["start"], s["end"], s.get("times", 1)) for s in sections] == [
        ("intro", 0, 4, 1), ("verse", 4, 12, 1), ("chorus", 12, 20, 1), ("interlude", 20, 24, 1), ("verse", 24, 32, 1),
        ("chorus", 32, 40, 1), ("bridge", 40, 56, 2), ("chorus", 56, 72, 2)]
    choruses = [s for s in sections if s["name"] == "chorus"]
    assert len({s["group"] for s in choruses}) == 1 and all(s["repeat_of"] == 2 for s in choruses[1:])
    assert [s["number"] for s in sections] == [0, 1, 1, 0, 2, 2, 0, 3]


def test_lyrics_that_never_come_back_leave_the_sections_to_the_chords():
    beats, form = songs.song_beats(songs.GLEBOKO_TAK, songs.GLEBOKO_TAK_FORM)
    data = songs.midi(beats)
    score = sheet_music.generate(data)
    lines = [(bar_seconds(score, bar), bar_seconds(score, bar + 2), f"word{bar} other{bar} more{bar}")
             for bar in range(0, 72, 2)]
    # The same sections, named by where words are sung (without any words, only numbered).
    def form(sections):
        return [(s["start"], s["end"], s["group"], s.get("times", 1)) for s in sections]
    assert form(sheet_music.generate(data, lyrics=lines).chart["sections"]) == form(score.chart["sections"])


def spans(chart) -> list[tuple]:
    return [(s["name"], s["start"], s["end"]) for s in chart["sections"]]


def test_a_clip_whose_words_never_come_back_names_its_sung_parts():
    data = songs.midi([chord for bar in ("G", "A", "D", "Bm") * 8 for chord in [bar] * 4])
    score = sheet_music.generate(data)

    def line(bar: int, text: str) -> tuple[float, float, str]:
        return bar_seconds(score, bar), bar_seconds(score, bar + 2), text

    verse = [line(bar, f"new{bar} words{bar} every{bar} time{bar}") for bar in range(8, 16, 2)]
    # Lines in a row that open alike are the chorus, whatever the chords repeat.
    chorus = [line(bar, f"sing along number{bar}") for bar in range(16, 24, 2)]
    assert spans(sheet_music.generate(data, lyrics=verse + chorus).chart) == [
        ("intro", 0, 8), ("verse", 8, 16), ("chorus", 16, 24), ("outro", 24, 32)]
    # Without them, the chords name the parts, but what is sung is never an intro, outro, or interlude, and what is
    # not sung never a verse.
    chart = sheet_music.generate(data, lyrics=verse).chart
    assert spans(chart)[0][0] == "intro"
    for name, start, end in spans(chart):
        if name in ("intro", "outro", "interlude"):
            assert end <= 8 + 1 or start >= 16 - 1
        else:
            assert start >= 8 - 1 and end <= 16 + 1
    assert [s["start"] for s in chart["sections"][1:]] == [s["end"] for s in chart["sections"][:-1]]
    assert chart["sections"][-1]["end"] == len(score.measures)


def test_a_walking_bass_under_one_chord_is_one_chord():
    notes = []
    for bar in range(8):
        for pitch in ((58, 61, 65) if bar % 2 == 0 else (56, 60, 63)):
            notes.append((bar * 4, bar * 4 + 4, pitch))
        root = 46 if bar % 2 == 0 else 44
        for beat, step in enumerate((0, -2, 2, 0)):
            notes.append((bar * 4 + beat, bar * 4 + beat + 1, root + step))
    chart = chart_of(midi_bytes(notes, [(0, mido.MetaMessage("set_tempo", tempo=500_000))]))
    assert len(chart["changes"]) <= 9
    assert [chord_at(chart, bar * 16)[:2] for bar in range(8)] == ["Bb", "Ab"] * 4


def test_many_lyric_lines_make_sections_in_bounded_time():
    import time
    rng = random.Random(3)
    beats = [chord for bar in ("D", "G", "A", "Bm") * 200 for chord in [bar] * 4]
    data = songs.midi(beats, bpm=160)
    score = sheet_music.generate(data)
    words = [f"w{i}" for i in range(30)]
    lines = [(bar_seconds(score, bar), bar_seconds(score, bar + 2), " ".join(rng.choices(words, k=8)))
             for bar in range(0, 800, 2)]
    started = time.monotonic()
    chart = sheet_music.generate(data, lyrics=lines).chart
    assert time.monotonic() - started < 20
    assert all(0 <= s["start"] < s["end"] <= len(score.measures) for s in chart["sections"])


def test_short_and_same_named_sections_join_their_neighbours():
    sections = [{"name": "intro", "group": 0, "start": 0, "end": 2}, {"name": "verse", "group": 1, "start": 2, "end": 6},
                {"name": "verse", "group": 2, "start": 6, "end": 10}, {"name": "interlude", "group": 3, "start": 10, "end": 12},
                {"name": "chorus", "group": 4, "start": 12, "end": 20, "times": 2},
                {"name": "outro", "group": 5, "start": 20, "end": 21}]
    merged = chords._merge_short(sections, 21)
    assert [(s["name"], s["start"], s["end"], s.get("times", 1)) for s in merged] == [
        ("intro", 0, 2, 1), ("verse", 2, 12, 1), ("chorus", 12, 20, 2), ("outro", 20, 21, 1)]


def test_parts_of_one_music_are_one_section_unnumbered():
    sections = [{"name": "intro", "group": 0, "start": 0, "end": 4}, {"name": "verse", "group": 1, "start": 4, "end": 12},
                {"name": "chorus", "group": 1, "start": 12, "end": 20}, {"name": "outro", "group": 2, "start": 20, "end": 24}]
    named = chords._neutral(sections)
    assert [(s["name"], s.get("number")) for s in named] == [("intro", None), ("section", 0), ("section", 0), ("outro", None)]
