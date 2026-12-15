"""Songs with known chords for tests/test_chords.py: a chord sheet becomes a
MIDI file as a pianist would play it, on a tempo map that drifts the way a
live band's does, so the chart can be checked bar by bar."""

import io
import math
import random

import mido

PCS = {"C": 0, "C#": 1, "Db": 1, "D": 2, "D#": 3, "Eb": 3, "E": 4, "F": 5, "F#": 6, "Gb": 6, "G": 7, "G#": 8,
       "Ab": 8, "A": 9, "A#": 10, "Bb": 10, "B": 11}
QUALITY_TONES = {"": (0, 4, 7), "m": (0, 3, 7), "7": (0, 4, 7, 10), "m7": (0, 3, 7, 10), "maj7": (0, 4, 7, 11),
                 "sus4": (0, 5, 7), "sus2": (0, 2, 7), "add9": (0, 2, 4, 7), "madd9": (0, 2, 3, 7), "dim": (0, 3, 6)}
TPB = 960


def parse(symbol: str) -> tuple[int, str, int | None]:
    """'F#m7' -> (6, 'm7', None); 'D/F#' -> (2, '', 6)."""
    symbol, _, bass = symbol.partition("/")
    root = symbol[:2] if len(symbol) > 1 and symbol[1] in "#b" else symbol[:1]
    return PCS[root], symbol[len(root):], PCS[bass] if bass else None


def bar(text: str) -> list[str]:
    """'D . . F#m7' -> four beats: D D D F#m7; 'G' -> G G G G."""
    tokens = text.split()
    if len(tokens) == 1:
        return tokens * 4
    beats, current = [], None
    for token in tokens:
        current = current if token == "." else token
        beats.append(current)
    return beats


GLEBOKO_TAK = {
    "intro": ["D . . F#m7", "D . . F#m7", "G", "G . A ."],
    "verse": ["D . . F#m7", "D . . F#m7", "G", "G . A .", "D . . F#m7", "D . . F#m7", "G", "G . A ."],
    "chorus": ["Em7 . Bm .", "D . A .", "Em7 . Bm .", "A", "Em7 . Bm .", "D . A .", "G", "G"],
    "bridge": ["D", "Em7", "Bm", "G", "D", "Em7", "Bm", "G"],
}
GLEBOKO_TAK_FORM = ["intro", "verse", "chorus", "intro", "verse", "chorus", "bridge", "bridge", "chorus", "chorus"]


def song_beats(parts: dict, form: list[str]) -> tuple[list[str], list[tuple[str, int, int]]]:
    """Every beat's chord, and the sections as (name, first bar, end bar)."""
    beats, sections = [], []
    for name in form:
        start = len(beats) // 4
        for text in parts[name]:
            beats.extend(bar(text))
        sections.append((name, start, len(beats) // 4))
    return beats, sections


def midi(beats: list[str], bpm: float = 70, drift: float = 0.0, wobble: float = 0.0, jitter: float = 0.0,
         tempo_map: bool = True, seed: int = 1) -> bytes:
    """A pianist's playing of the chords: the bass on each chord's root, the chord in the right hand, and a
    melody of chord tones with passing notes. drift: the tempo's slow rise over the song (0.1 = 10% faster at the
    end); wobble: its beat-to-beat waver; jitter: the notes' timing, in beats. Without a tempo map the
    seconds are the same but written at a fixed 120 BPM, as Transkun writes them."""
    rng = random.Random(seed)
    seconds_per_beat = []
    for i in range(len(beats) + 1):
        tempo = bpm * (1 + drift * i / max(1, len(beats))) * (1 + wobble * math.sin(i / 3.0))
        seconds_per_beat.append(60 / tempo)
    starts = [0.0]
    for length in seconds_per_beat:
        starts.append(starts[-1] + length)

    def at(beat: float) -> float:
        whole = min(int(beat), len(seconds_per_beat) - 1)
        return starts[whole] + (beat - whole) * seconds_per_beat[whole]

    notes = []   # (start seconds, end seconds, pitch)
    previous = None
    for i, symbol in enumerate(beats):
        root, quality, bass = parse(symbol)
        tones = [(root + t) % 12 for t in QUALITY_TONES[quality]]
        changed = symbol != previous
        previous = symbol
        if changed or i % 4 == 0:
            low = 36 + ((bass if bass is not None else root) - 0) % 12
            length = 1
            while i + length < len(beats) and beats[i + length] == symbol and (i + length) % 4:
                length += 1
            notes.append((at(i), at(i + length) - 0.02, low))
            notes.append((at(i), at(i + length) - 0.02, low + 12 if low + 12 < 55 else low + 7))
            for t in tones:
                notes.append((at(i), at(i + length) - 0.05, 55 + (t - 55) % 12 + (12 if (t - 55) % 12 < 3 else 0)))
        # Melody: eighths, a chord tone on the beat and a scale step off it.
        on = 72 + (rng.choice(tones) - 72) % 12
        notes.append((at(i), at(i + 0.5), on))
        passing = on + rng.choice((-2, -1, 2))
        notes.append((at(i + 0.5), at(i + 1), passing))
    if jitter:
        notes = [(s + rng.uniform(-jitter, jitter) * 0.5, e, p) for s, e, p in notes]
    notes = [(max(0.0, s), max(s + 0.03, e), p) for s, e, p in notes]

    result = mido.MidiFile(type=1, ticks_per_beat=TPB)
    track = mido.MidiTrack()
    result.tracks.append(track)
    events = []
    if tempo_map:
        for i in range(len(beats)):
            events.append((i * TPB, 0, mido.MetaMessage("set_tempo", tempo=round(seconds_per_beat[i] * 1e6))))
        events.append((0, 0, mido.MetaMessage("time_signature", numerator=4, denominator=4)))

        def tick(seconds: float) -> int:
            index = max(0, min(len(starts) - 2, next((k for k in range(len(starts) - 1) if starts[k + 1] > seconds),
                                                     len(starts) - 2)))
            return round((index + (seconds - starts[index]) / seconds_per_beat[index]) * TPB)
    else:
        events.append((0, 0, mido.MetaMessage("set_tempo", tempo=500_000)))

        def tick(seconds: float) -> int:
            return round(seconds * 2 * TPB)
    for s, e, p in notes:
        events.append((tick(s), 2, mido.Message("note_on", note=p, velocity=70)))
        events.append((tick(e), 1, mido.Message("note_off", note=p)))
    events.sort(key=lambda event: event[:2])
    last = 0
    for t, _, message in events:
        track.append(message.copy(time=t - last))
        last = t
    buffer = io.BytesIO()
    result.save(file=buffer)
    return buffer.getvalue()
