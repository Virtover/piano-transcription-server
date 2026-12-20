"""scripts/chord_eval.py, which measures chord charts against the songbook's chord sheets
(tests/fixtures/chord_sheets.json: chords and bars only, no lyric text)."""

import json
import sys
from pathlib import Path

import chord_songs as songs
from app import chords, sheet_music

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import chord_eval  # noqa: E402

SHEETS = Path(__file__).parent / "fixtures" / "chord_sheets.json"


def sheets() -> list[dict]:
    return json.loads(SHEETS.read_text(encoding="utf-8"))


def test_the_sheets_hold_chords_and_no_words():
    loaded = sheets()
    assert len(loaded) >= 40 and len({song["id"] for song in loaded}) == len(loaded)
    for song in loaded:
        for section in song["sections"]:
            for line in section["lines"]:
                assert set(line) == {"bars", "words"} and isinstance(line["words"], bool)
                for bar in line["bars"]:
                    for chord, share in bar:
                        assert chord is None or ({"root", "quality"} <= set(chord) <= {"root", "quality", "bass"} and 0 <= chord["root"] < 12)
                        assert 0 < share <= 1


def played(song: dict, shift: int) -> list[str]:
    """The sheet's beats as chord symbols, transposed by shift."""
    beats = []
    for chord in chord_eval.sheet_slots(song)[0]:
        if chord is None:
            beats.append(beats[-1] if beats else "C")
            continue
        quality = chord["quality"] if chord["quality"] in songs.QUALITY_TONES else ""
        beats.append(chords.SHARP_NAMES[(chord["root"] + shift) % 12] + quality)
    return beats


def test_a_sheet_played_scores_high_in_another_key():
    song = next(song for song in sheets() if song["meter"] == [4, 4] and song["sections"])
    beats = played(song, 3)[:400]
    score = sheet_music.generate(songs.midi(beats, bpm=song["bpm"] or 80))
    result = chord_eval.score_chart(score, {**song, "sections": song["sections"]})
    assert result["shift"] == 3            # the sheet moved up by 3, as played
    assert result["root"] >= 0.85 and result["majmin"] >= 0.85


def test_a_part_the_sheet_does_not_have_is_left_outside_it():
    song = next(song for song in sheets() if song["meter"] == [4, 4] and song["sections"])
    beats = played(song, 0)[:320]
    # A spontaneous part between two halves of the song: chords the sheet never has, long enough to matter.
    sheet_roots = {chord["root"] for chord in chord_eval.sheet_slots(song)[0] if chord}
    outside = [name for name in chords.SHARP_NAMES if chords.SHARP_NAMES.index(name) not in sheet_roots][:2]
    improvised = [outside[(k // 4) % len(outside)] + "m" for k in range(96)]
    score = sheet_music.generate(songs.midi(beats[:160] + improvised + beats[160:], bpm=song["bpm"] or 80))
    result = chord_eval.score_chart(score, song)
    assert 0.6 <= result["coverage"] < 0.95
    assert result["majmin_on"] >= 0.85
    assert result["majmin"] <= result["majmin_on"] and abs(result["majmin"] - result["majmin_on"] * result["coverage"]) < 1e-9


def test_the_form_needs_no_alignment():
    song = {"sections": [{"name": "intro"}, {"name": "verse"}, {"name": "chorus"}, {"name": "verse"},
                         {"name": "chorus"}, {"name": "tag"}]}
    assert chord_eval.form_score(["intro", "verse", "chorus", "verse", "chorus", "interlude"], song) == 1.0
    assert chord_eval.form_score(["intro", "verse", "verse", "chorus", "verse", "chorus", "interlude"], song) == 1.0
    assert chord_eval.form_score(["chorus"] * 6, song) == 1 - 5 / 6
