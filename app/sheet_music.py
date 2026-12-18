"""Sheet music from a MIDI file, for the app's score view and its export.

The bars come from the file's time signatures and its beats from its ticks:
a piano result has the tempo map of app/transcription/tempo.py, where every
beat of the recording is one quarter note, so the grid follows the music.
Notes are put on a sixteenth-note grid and split between two staves at
middle C. In each staff, notes that start together form a chord, which lasts
until the staff's next chord at most: a reading score, not a copy of every
held note. Bars are filled with rests, notes crossing a bar line are tied,
and lengths are written as the note values a player reads.

Every event keeps its time in seconds, and every note the time it was
played, so the app can follow playback and find the notes it waits for.

The input comes from users: its size, notes, and bars are bounded, and every
step is linear in the notes, or n log n. Nothing here imports app.config.
"""

import bisect
import io
import json
import logging
import math
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field

import mido

from app import chords

VERSION = 1
# Raised by one whenever the same MIDI file gets different sheet music (score) or a different chord chart (chart), so
# an app can offer its user the new one in place of the one it keeps. tests/test_sheet_music.py fails until it is.
# Answers from before revisions were told count as 1.
REVISIONS = {"score": 1, "chart": 4}
# Room for MAX_NOTES with their pedal and tempo messages, and no more: reading
# the file is most of the work, also for messages that are not notes.
MAX_MIDI_BYTES = 384 * 1024
# About 40 minutes of dense piano; each request then takes a few seconds and under 50 MB.
MAX_NOTES = 20_000
MAX_MEASURES = 3_000
# Grid steps per quarter note: sixteenth notes.
DIVISIONS = 4
# Notes from middle C up are in the treble staff.
SPLIT_PITCH = 60
DRUM_CHANNEL = 9
# The sustain pedal's controller, and the value from which it is down.
SUSTAIN_PEDAL = 64
PEDAL_DOWN = 64
DEFAULT_TEMPO = 500_000
TITLE_LIMIT = 200
# A child process's limits (limit_process): many times what the largest file needs.
CHILD_CPU_SECONDS = 60
CHILD_MEMORY_BYTES = 1024 * 1024 * 1024

# Note values in grid steps, longest first, with their names and dots.
VALUES = [(16, "whole", 0), (12, "half", 1), (8, "half", 0), (6, "quarter", 1), (4, "quarter", 0),
          (3, "eighth", 1), (2, "eighth", 0), (1, "16th", 0)]
SHARP_NAMES = [("C", 0), ("C", 1), ("D", 0), ("D", 1), ("E", 0), ("F", 0), ("F", 1), ("G", 0), ("G", 1), ("A", 0),
               ("A", 1), ("B", 0)]
FLAT_NAMES = [("C", 0), ("D", -1), ("D", 0), ("E", -1), ("E", 0), ("F", 0), ("G", -1), ("G", 0), ("A", -1), ("A", 0),
              ("B", -1), ("B", 0)]
SHARP_ORDER = "FCGDAEB"
ACCIDENTALS = {-1: "flat", 0: "natural", 1: "sharp"}
MIDI_KEYS = {"C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7, "F": -1, "Bb": -2, "Eb": -3,
             "Ab": -4, "Db": -5, "Gb": -6, "Cb": -7}


class SheetMusicError(ValueError):
    """A file that cannot become sheet music; the message is for users."""

    code = "sheet_music_failed"


@dataclass(frozen=True)
class Note:
    pitch: int
    start: int      # grid steps
    end: int
    onset: float    # seconds, as played


@dataclass
class Measure:
    number: int
    start: int
    length: int
    seconds: float
    time: tuple[int, int] | None = None   # written where the meter changes


@dataclass
class Event:
    staff: int      # 1 treble, 2 bass
    measure: int    # index into Score.measures
    start: int
    duration: int
    type: str
    dots: int
    seconds: float
    notes: list[dict] = field(default_factory=list)   # empty for a rest
    tie_start: bool = False
    tie_stop: bool = False
    whole_measure: bool = False

    def as_json(self) -> dict:
        result = {"staff": self.staff, "measure": self.measure, "start": self.start, "duration": self.duration,
                  "type": self.type, "dots": self.dots, "seconds": self.seconds}
        if self.notes:
            result["notes"] = self.notes
        else:
            result["rest"] = True
        if self.tie_start:
            result["tie_start"] = True
        if self.tie_stop:
            result["tie_stop"] = True
        if self.whole_measure:
            result["whole_measure"] = True
        return result


@dataclass
class Score:
    title: str
    fifths: int
    mode: str
    measures: list[Measure]
    events: list[Event]
    seconds: float
    chart: dict | None = None

    def as_json(self) -> dict:
        return {
            "version": VERSION,
            "revisions": REVISIONS,
            "title": self.title,
            "divisions": DIVISIONS,
            "key": {"fifths": self.fifths, "mode": self.mode},
            "seconds": self.seconds,
            "measures": [
                {"number": m.number, "start": m.start, "length": m.length, "seconds": m.seconds,
                 **({"time": list(m.time)} if m.time else {})}
                for m in self.measures
            ],
            "events": [event.as_json() for event in self.events],
            **({"chart": self.chart} if self.chart is not None else {}),
        }


# --- reading the file -----------------------------------------------------------------------------------------------


class _Clock:
    """Seconds of a tick, by the file's tempo changes."""

    def __init__(self, ticks_per_beat: int, tempos: list[tuple[int, int]]):
        self.ticks_per_beat = ticks_per_beat
        self.ticks = [0]
        self.tempos = [DEFAULT_TEMPO]
        self.starts = [0.0]
        for tick, tempo in sorted(tempos):
            if tick == self.ticks[-1]:
                self.tempos[-1] = tempo
                continue
            self.starts.append(self.seconds(tick))
            self.ticks.append(tick)
            self.tempos.append(tempo)

    def seconds(self, tick: float) -> float:
        i = bisect.bisect_right(self.ticks, tick) - 1
        return self.starts[i] + (tick - self.ticks[i]) * self.tempos[i] / self.ticks_per_beat / 1_000_000


def _read(data: bytes) -> mido.MidiFile:
    if not data:
        raise SheetMusicError("The MIDI file is empty")
    if len(data) > MAX_MIDI_BYTES:
        raise SheetMusicError(f"The MIDI file is larger than {MAX_MIDI_BYTES // 1024} KB")
    try:
        # clip: a data byte above 127 is read as 127, not refused.
        midi = mido.MidiFile(file=io.BytesIO(data), clip=True)
    except Exception as error:
        # mido raises many kinds for a damaged file; all mean the same here.
        raise SheetMusicError("This is not a MIDI file that can be read") from error
    if not 0 < midi.ticks_per_beat < 0x8000:
        # A negative division counts SMPTE frames, which has no beats.
        raise SheetMusicError("This MIDI file has no beats to write bars from")
    return midi


def _absolute(track) -> list[tuple[int, mido.Message]]:
    tick = 0
    events = []
    for message in track:
        tick += message.time
        events.append((tick, message))
    return events


def _contents(midi: mido.MidiFile):
    """The notes as (start tick, end tick, pitch, channel), the tempos, the
    time signatures, the key signature, if any, and the sustain pedal's
    presses as (channel, down tick, up tick)."""
    notes = []
    tempos = []
    signatures = []
    pedals = []
    key = None
    for track in midi.tracks:
        playing: dict[tuple[int, int], list[int]] = {}
        pressed: dict[int, int] = {}
        last = 0
        for tick, message in _absolute(track):
            last = tick
            kind = message.type
            if kind == "control_change" and message.control == SUSTAIN_PEDAL and message.channel != DRUM_CHANNEL:
                if message.value >= PEDAL_DOWN:
                    pressed.setdefault(message.channel, tick)
                elif message.channel in pressed:
                    down = pressed.pop(message.channel)
                    # Past MAX_NOTES presses the rest are not heard: the pedal only helps the chart.
                    if len(pedals) < MAX_NOTES:
                        pedals.append((message.channel, down, tick))
            elif kind == "set_tempo":
                tempos.append((tick, message.tempo))
            elif kind == "time_signature":
                signatures.append((tick, message.numerator, message.denominator))
            elif kind == "key_signature" and key is None:
                key = message.key
            elif kind in ("note_on", "note_off") and message.channel != DRUM_CHANNEL:
                held = playing.setdefault((message.channel, message.note), [])
                if kind == "note_on" and message.velocity > 0:
                    held.append(tick)
                elif held:
                    notes.append((held.pop(0), tick, message.note, message.channel))
                if len(notes) + len(held) > MAX_NOTES:
                    raise SheetMusicError(f"The MIDI file has more than {MAX_NOTES} notes")
        # A note never released ends with its track, and so does a pedal.
        notes.extend((start, last, pitch, channel) for (channel, pitch), starts in playing.items() for start in starts)
        pedals.extend((channel, down, last) for channel, down in pressed.items())
    if len(notes) > MAX_NOTES:
        raise SheetMusicError(f"The MIDI file has more than {MAX_NOTES} notes")
    if not notes:
        raise SheetMusicError("The MIDI file has no notes")
    return notes, tempos, signatures, key, pedals


def _held_ends(raw: list[tuple[int, int, int, int]], pedals: list[tuple[int, int, int]]) -> list[int]:
    """Each note's end as it sounds: a note released while its channel's pedal is down sounds until the pedal
    is up, or until the same key is struck again. For the chord chart only; the score keeps the notes as
    played. Linear in the notes and presses, after sorting."""
    presses: dict[int, tuple[list[int], list[int]]] = {}
    for channel, down, up in sorted(pedals):
        downs, ups = presses.setdefault(channel, ([], []))
        downs.append(down)
        ups.append(up)
    following: dict[tuple[int, int], int] = {}
    ends = [0] * len(raw)
    for index in sorted(range(len(raw)), key=lambda i: -raw[i][0]):
        start, end, pitch, channel = raw[index]
        held = end
        downs, ups = presses.get(channel, ((), ()))
        press = bisect.bisect_right(downs, end) - 1
        if press >= 0 and ups[press] > end:
            held = ups[press]
        again = following.get((channel, pitch))
        if again is not None and again > end:
            held = min(held, again)
        ends[index] = max(end, held)
        following[(channel, pitch)] = start
    return ends


# --- bars and key ---------------------------------------------------------------------------------------------------


def _bar_length(numerator: int, denominator: int) -> int | None:
    """A bar's length in grid steps, or None for a meter the grid cannot hold."""
    if numerator < 1 or denominator not in (1, 2, 4, 8, 16):
        return None
    return numerator * DIVISIONS * 4 // denominator


def _measures(signatures: list[tuple[int, int, int]], step: float, end: int, clock: _Clock) -> list[Measure]:
    """Bars from 0 to at least end, by the time signatures (4/4 until the first)."""
    changes: dict[int, tuple[int, int]] = {0: (4, 4)}
    for tick, numerator, denominator in sorted(signatures):
        if _bar_length(numerator, denominator) is not None:
            changes[round(tick / step)] = (numerator, denominator)
    starts = sorted(changes)
    measures: list[Measure] = []
    position = 0
    current = None
    while position < end:
        index = bisect.bisect_right(starts, position) - 1
        meter = changes[starts[index]]
        length = _bar_length(*meter)
        # A meter that changes inside a bar starts a new bar there.
        following = starts[index + 1] if index + 1 < len(starts) else None
        if following is not None and position + length > following:
            length = following - position
        measures.append(Measure(len(measures) + 1, position, length, round(clock.seconds(position * step), 3),
                                meter if meter != current else None))
        current = meter
        position += length
        if len(measures) > MAX_MEASURES:
            raise SheetMusicError(f"The music is longer than {MAX_MEASURES} bars")
    return measures


def _key(notes: list[Note], midi_key: str | None) -> tuple[int, str]:
    """The key signature as (fifths, mode): the file's, or the key whose
    profile matches how long each pitch class sounds."""
    if midi_key:
        minor = midi_key.endswith("m")
        tonic = midi_key[:-1] if minor else midi_key
        if tonic in MIDI_KEYS:
            fifths = MIDI_KEYS[tonic]
            # A minor key has its relative major's signature, three fifths below its tonic's major.
            return (fifths - 3 if minor else fifths), ("minor" if minor else "major")
    weights = [0.0] * 12
    for note in notes:
        # Capped: one long note does not decide the key.
        weights[note.pitch % 12] += min(note.end - note.start, DIVISIONS * 2)
    tonic, mode = chords.best_key(weights)
    return chords.fifths_of(tonic, mode), mode


# --- writing the staves ---------------------------------------------------------------------------------------------


def _pieces(position: int, length: int, compound: bool = False, half: int | None = None) -> list[tuple[int, str, int]]:
    """length grid steps from position in a bar, as note values a player
    reads: each the longest that fits and starts on a multiple of itself.
    A dotted value starts on a multiple of twice its undotted value, so it
    never hides the middle of a bar, except on its own beats in a compound
    meter (the dotted quarters of 6/8). A quarter may start off the beat, on
    an eighth, within one half of a bar of half steps (4/4): the syncopation
    of eighth, quarter, eighth is read at a glance, not as tied eighths."""
    result = []
    while length > 0:
        for steps, name, dots in VALUES:
            if dots:
                aligned = position % (steps * 4 // 3) == 0 or (compound and position % steps == 0)
            else:
                aligned = position % steps == 0 or (
                    half is not None and steps == DIVISIONS and position % (DIVISIONS // 2) == 0
                    and position // half == (position + steps - 1) // half)
            if steps <= length and aligned:
                result.append((steps, name, dots))
                position += steps
                length -= steps
                break
    return result


class _Speller:
    """Note names in the key, and the accidentals to write: an accidental
    holds to the end of its bar, on its line of its staff."""

    def __init__(self, fifths: int):
        self.names = SHARP_NAMES if fifths >= 0 else FLAT_NAMES
        order = SHARP_ORDER if fifths >= 0 else SHARP_ORDER[::-1]
        sign = 1 if fifths >= 0 else -1
        self.key = {step: (sign if step in order[:abs(fifths)] else 0) for step in "CDEFGAB"}
        self.bar: dict[tuple[int, str, int], int] = {}

    def new_bar(self) -> None:
        self.bar.clear()

    def spell(self, staff: int, pitch: int, onset: float, tied: bool) -> dict:
        step, alter = self.names[pitch % 12]
        octave = pitch // 12 - 1
        line = (staff, step, octave)
        current = self.bar.get(line, self.key[step])
        note = {"pitch": pitch, "step": step, "alter": alter, "octave": octave, "onset": round(onset, 3)}
        # A tied note's accidental is the one it continues.
        if alter != current and not tied:
            note["accidental"] = ACCIDENTALS[alter]
        self.bar[line] = alter
        return note


def _chords(notes: list[Note]) -> list[tuple[int, int, list[Note]]]:
    """One staff's notes as (start, end, notes) chords: notes that start
    together, held as long as the longest, until the next chord at most. A
    chord released a little before the next is held up to it: a sixteenth's
    gap, or one at most a third as long as the chord sounded, is a player's
    articulation, not a rest to read (written out, every note became a
    short one and a rest)."""
    by_start: dict[int, list[Note]] = {}
    for note in notes:
        by_start.setdefault(note.start, []).append(note)
    starts = sorted(by_start)
    chords = []
    for i, start in enumerate(starts):
        group = sorted(by_start[start], key=lambda n: n.pitch)
        # One sounding of each pitch.
        group = list({n.pitch: n for n in group}.values())
        end = max(n.end for n in group)
        if i + 1 < len(starts):
            following = starts[i + 1]
            gap = following - end
            if 0 < gap and (gap <= 1 or gap * 3 <= end - start):
                end = following
            end = min(end, following)
        chords.append((start, max(end, start + 1), group))
    return chords


def _staff_events(staff: int, chords, measures: list[Measure], speller: _Speller,
                  seconds_at) -> list[tuple[int, int, Event]]:
    """Events of one staff that fill every bar, as (measure, start, event)."""
    events = []
    chord_index = 0
    meter = (4, 4)
    for index, measure in enumerate(measures):
        bar_end = measure.start + measure.length
        position = measure.start
        speller.new_bar()
        meter = measure.time or meter
        compound = meter[1] == 8 and meter[0] % 3 == 0
        half = measure.length // 2 if meter == (4, 4) and measure.length == DIVISIONS * 4 else None
        # Chords that start in this bar, and the one tied in from the last.
        while position < bar_end:
            if chord_index < len(chords) and chords[chord_index][1] <= position:
                chord_index += 1
                continue
            if chord_index < len(chords) and chords[chord_index][0] <= position:
                start, end, group = chords[chord_index]
                stop = min(end, bar_end)
                tied_in = start < position
                pieces = _pieces(position - measure.start, stop - position, compound, half)
                for number, (steps, name, dots) in enumerate(pieces):
                    continued = tied_in or number > 0
                    events.append((index, position, Event(
                        staff, index, position, steps, name, dots, seconds_at(position),
                        [speller.spell(staff, n.pitch, n.onset, continued) for n in group],
                        tie_start=position + steps < end, tie_stop=continued,
                    )))
                    position += steps
                if stop == end:
                    chord_index += 1
                continue
            following = chords[chord_index][0] if chord_index < len(chords) else bar_end
            rest_end = min(following, bar_end)
            if position == measure.start and rest_end == bar_end:
                events.append((index, position, Event(staff, index, position, measure.length, "whole", 0,
                                                      seconds_at(position), whole_measure=True)))
                position = bar_end
                continue
            for steps, name, dots in _pieces(position - measure.start, rest_end - position, compound):
                events.append((index, position, Event(staff, index, position, steps, name, dots, seconds_at(position))))
                position += steps
    return events


MUSICXML_DOCTYPE = ('<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 4.0 Partwise//EN" '
                    '"http://www.musicxml.org/dtds/partwise.dtd">')
# Named in every MusicXML file: what made it, for whoever opens it.
SOFTWARE = "Piano Weave"
CREDIT = "Generated by Piano Weave"
# MusicXML's usual voices for the two staves of a piano.
VOICES = {1: "1", 2: "5"}


def _sub(parent: ElementTree.Element, tag: str, text: str | None = None, **attributes) -> ElementTree.Element:
    element = ElementTree.SubElement(parent, tag, attributes)
    if text is not None:
        element.text = text
    return element


def to_musicxml(score: Score) -> bytes:
    """The score as a MusicXML 4.0 file, for notation programs."""
    root = ElementTree.Element("score-partwise", version="4.0")
    if score.title:
        _sub(_sub(root, "work"), "work-title", score.title)
    identification = _sub(root, "identification")
    _sub(identification, "rights", CREDIT)
    _sub(_sub(identification, "encoding"), "software", SOFTWARE)
    # Printed at the foot of the first page by notation programs
    credit = _sub(root, "credit", page="1")
    _sub(credit, "credit-type", "rights")
    _sub(credit, "credit-words", CREDIT, **{"default-x": "616", "default-y": "80", "font-size": "8",
                                           "justify": "center", "valign": "bottom"})
    part_list = _sub(root, "part-list")
    _sub(_sub(part_list, "score-part", id="P1"), "part-name", "Piano")
    part = _sub(root, "part", id="P1")
    by_measure: dict[int, list[Event]] = {}
    meter = (4, 4)
    for event in score.events:
        by_measure.setdefault(event.measure, []).append(event)
    # The chord symbols over the staves, where they change.
    changes: dict[int, list[dict]] = {}
    for change in (score.chart or {}).get("changes", []):
        if change["chord"] is not None:
            changes.setdefault(change["measure"], []).append(change)
    for index, measure in enumerate(score.measures):
        element = _sub(part, "measure", number=str(measure.number))
        if index == 0 or measure.time:
            attributes = _sub(element, "attributes")
            if index == 0:
                _sub(attributes, "divisions", str(DIVISIONS))
                key = _sub(attributes, "key")
                _sub(key, "fifths", str(score.fifths))
                _sub(key, "mode", score.mode)
            if measure.time:
                time = _sub(attributes, "time")
                _sub(time, "beats", str(measure.time[0]))
                _sub(time, "beat-type", str(measure.time[1]))
            if index == 0:
                _sub(attributes, "staves", "2")
                for number, sign, line in (("1", "G", "2"), ("2", "F", "4")):
                    clef = _sub(attributes, "clef", number=number)
                    _sub(clef, "sign", sign)
                    _sub(clef, "line", line)
        events = by_measure.get(index, [])
        meter = measure.time or meter
        for change in changes.get(index, []):
            _write_harmony(element, change["start"] - measure.start, score.chart["chords"][change["chord"]])
        for staff in (1, 2):
            if staff == 2:
                backup = _sub(element, "backup")
                _sub(backup, "duration", str(measure.length))
            staff_events = [e for e in events if e.staff == staff]
            beams = _beams(staff_events, measure, meter)
            for number, event in enumerate(staff_events):
                _write_event(element, event, beams.get(number, ()))
    body = ElementTree.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n' + MUSICXML_DOCTYPE + "\n" + body).encode()


# A chord's quality as MusicXML's kind, its text, and a tone added to it.
HARMONY_KINDS = {"": ("major", "", None), "m": ("minor", "m", None), "7": ("dominant", "7", None),
                 "maj7": ("major-seventh", "maj7", None), "m7": ("minor-seventh", "m7", None),
                 "sus4": ("suspended-fourth", "sus4", None), "sus2": ("suspended-second", "sus2", None),
                 "dim": ("diminished", "dim", None), "add9": ("major", "add9", 9), "madd9": ("minor", "madd9", 9)}
HARMONY_ALTERS = {"#": "1", "b": "-1", "": "0"}


def _write_harmony(measure: ElementTree.Element, offset: int, chord: dict) -> None:
    """A chord symbol, offset grid steps into the bar, over the upper staff."""
    kind, text, added = HARMONY_KINDS[chord["quality"]]
    harmony = _sub(measure, "harmony", **{"print-frame": "no"})
    root = _sub(harmony, "root")
    _sub(root, "root-step", chord["root"][0])
    if chord["root"][1:]:
        _sub(root, "root-alter", HARMONY_ALTERS[chord["root"][1:]])
    # The symbol's own text (Bm7, not B minor-seventh); _sub's text is the element's content.
    _sub(harmony, "kind", kind).set("text", text)
    if "bass" in chord:
        bass = _sub(harmony, "bass")
        _sub(bass, "bass-step", chord["bass"][0])
        if chord["bass"][1:]:
            _sub(bass, "bass-alter", HARMONY_ALTERS[chord["bass"][1:]])
    if added:
        degree = _sub(harmony, "degree")
        _sub(degree, "degree-value", str(added))
        _sub(degree, "degree-alter", "0")
        _sub(degree, "degree-type", "add")
    if offset:
        _sub(harmony, "offset", str(offset))
    _sub(harmony, "staff", "1")


BEAMED = {"eighth": 1, "16th": 2}


def _beam_beat(event: Event, measure: Measure, meter: tuple[int, int]) -> int:
    """The beat an event starts in, as beams group: a dotted quarter in 3/8,
    6/8, 9/8 and 12/8, a quarter otherwise."""
    compound = meter[1] == 8 and meter[0] % 3 == 0
    length = DIVISIONS * 3 // 2 if compound else DIVISIONS
    return (event.start - measure.start) // length


def _beams(events: list[Event], measure: Measure, meter: tuple[int, int]) -> dict[int, list[tuple[int, str]]]:
    """Beams of one staff's events in a bar, by index: (level, MusicXML beam
    value). Eighths and sixteenths one after another in one beat share a
    beam; sixteenths side by side a second one, a lone sixteenth a hook. The
    app draws the same groups from the JSON."""
    result: dict[int, list[tuple[int, str]]] = {}
    groups: list[list[int]] = []
    run: list[int] = []
    for number, event in enumerate(events):
        if not event.notes or event.type not in BEAMED:
            run = []
            continue
        if run and _beam_beat(events[run[-1]], measure, meter) != _beam_beat(event, measure, meter):
            run = []
        if not run:
            groups.append(run)
        run.append(number)
    for group in (g for g in groups if len(g) >= 2):
        for position, number in enumerate(group):
            value = "begin" if position == 0 else "end" if position == len(group) - 1 else "continue"
            result[number] = [(1, value)]
        levels = [BEAMED[events[n].type] for n in group]
        for position, number in enumerate(group):
            if levels[position] < 2:
                continue
            before = position > 0 and levels[position - 1] >= 2
            after = position + 1 < len(group) and levels[position + 1] >= 2
            if before and after:
                value = "continue"
            elif after:
                value = "begin"
            elif before:
                value = "end"
            else:
                value = "backward hook" if position == len(group) - 1 else "forward hook"
            result[number].append((2, value))
    return result


def _write_event(measure: ElementTree.Element, event: Event, beams=()) -> None:
    for number, note in enumerate(event.notes or [None]):
        element = _sub(measure, "note")
        if number > 0:
            _sub(element, "chord")
        if note is None:
            if event.whole_measure:
                _sub(element, "rest", measure="yes")
            else:
                _sub(element, "rest")
        else:
            pitch = _sub(element, "pitch")
            _sub(pitch, "step", note["step"])
            if note["alter"]:
                _sub(pitch, "alter", str(note["alter"]))
            _sub(pitch, "octave", str(note["octave"]))
        _sub(element, "duration", str(event.duration))
        if note is not None:
            if event.tie_stop:
                _sub(element, "tie", type="stop")
            if event.tie_start:
                _sub(element, "tie", type="start")
        _sub(element, "voice", VOICES[event.staff])
        if not event.whole_measure:
            _sub(element, "type", event.type)
            for _ in range(event.dots):
                _sub(element, "dot")
        if note is not None and "accidental" in note:
            _sub(element, "accidental", note["accidental"])
        _sub(element, "staff", str(event.staff))
        for level, value in beams:
            _sub(element, "beam", value, number=str(level))
        if note is not None and (event.tie_start or event.tie_stop):
            notations = _sub(element, "notations")
            if event.tie_stop:
                _sub(notations, "tied", type="stop")
            if event.tie_start:
                _sub(notations, "tied", type="start")


def generate(data: bytes, title: str | None = None, lyrics: list[tuple[float, float, str]] | None = None) -> Score:
    """The sheet music of a MIDI file. Raises SheetMusicError for a file that
    is not MIDI, has no notes, or exceeds the limits. lyrics, the song's
    lyric lines as (start, end, text) in seconds, makes the chord chart's
    lines and sections follow them."""
    midi = _read(data)
    raw, tempos, signatures, midi_key, pedals = _contents(midi)
    clock = _Clock(midi.ticks_per_beat, tempos)
    step = midi.ticks_per_beat / DIVISIONS
    notes = []
    held = []
    onsets = []
    for (start_tick, end_tick, pitch, _), held_tick in zip(raw, _held_ends(raw, pedals)):
        onsets.append(start_tick)
        start = round(start_tick / step)
        note = Note(pitch, start, max(start + 1, round(end_tick / step)), clock.seconds(start_tick))
        notes.append(note)
        held.append(Note(pitch, start, max(note.end, round(held_tick / step)), note.onset))
    notes.sort(key=lambda n: (n.start, n.pitch))
    held.sort(key=lambda n: (n.start, n.pitch))
    end = max(n.end for n in notes)
    measures = _measures(signatures, step, end, clock)
    fifths, mode = _key(notes, midi_key)

    def seconds_at(position: int) -> float:
        return round(clock.seconds(position * step), 3)

    staves = {1: [n for n in notes if n.pitch >= SPLIT_PITCH], 2: [n for n in notes if n.pitch < SPLIT_PITCH]}
    events = []
    for staff, staff_notes in staves.items():
        events.extend(event for _, _, event in
                      _staff_events(staff, _chords(staff_notes), measures, _Speller(fifths), seconds_at))
    events.sort(key=lambda e: (e.measure, e.staff, e.start))
    last = measures[-1]
    try:
        chart = chords.chart(held, onsets, step, measures, tempos, midi.ticks_per_beat, DIVISIONS, fifths, mode,
                             (midi_key or "").removesuffix("m") in MIDI_KEYS, seconds_at, lyrics)
    except chords.TooLong:
        chart = None
    except Exception:
        # The chart is extra: a fault in it never costs the sheet music.
        logging.getLogger(__name__).exception("No chord chart for a file of %d notes", len(notes))
        chart = None
    return Score(clean_title(title), fifths, mode, measures, events, seconds_at(last.start + last.length), chart)


def clean_title(title: str | None) -> str:
    """title without control characters, which XML cannot hold, and cut to TITLE_LIMIT."""
    return "".join(c for c in (title or "") if c.isprintable()).strip()[:TITLE_LIMIT]


def render(data: bytes, title: str | None, musicxml: bool, lyrics: list[tuple[float, float, str]] | None = None) -> bytes:
    """The API's answer: the score as compact JSON, or a MusicXML file. Run in
    a child process (limit_process), never in the API's own threads."""
    score = generate(data, title, lyrics)
    if musicxml:
        return to_musicxml(score)
    return json.dumps(score.as_json(), separators=(",", ":"), ensure_ascii=False).encode()


def limit_process() -> None:
    """A child's own limits, on Linux: CPU time and address space, so a file
    that slips past the limits above ends its child, not the API; and the
    first process the kernel ends if the container runs out of memory."""
    try:
        import resource
    except ImportError:
        return
    try:
        with open("/proc/self/oom_score_adj", "w") as file:
            file.write("1000")
    except OSError:
        pass
    for limit, value in ((resource.RLIMIT_CPU, CHILD_CPU_SECONDS), (resource.RLIMIT_AS, CHILD_MEMORY_BYTES)):
        current = resource.getrlimit(limit)[1]
        if current != resource.RLIM_INFINITY:
            value = min(value, current)
        # Soft and hard alike: a child cannot raise them again.
        resource.setrlimit(limit, (value, value))
