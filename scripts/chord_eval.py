"""Chord charts against real chord sheets: how well app/chords.py does on recordings.

  python scripts/chord_eval.py parse SONGBOOK.docx tests/fixtures/chord_sheets.json
      The songbook's chord sheets as ground truth: each song's sections, their bars' chords, and how many bars
      each of its lines holds, with its key, tempo, meter, and video link. No lyric text is kept, only whether a
      line has words.
  python scripts/chord_eval.py score tests/fixtures/chord_sheets.json RESULTS_DIR [--json]
      Every RESULTS_DIR/<song id>/<name>.mid (and lyrics.json beside it, if any) made into sheet music as the
      server makes it, its chart scored against the song's sheet.

Scoring. A sheet says which chords come in which bars, not when, and a recording often plays its sections in
another order, repeats some, or adds a spontaneous part. So the sheet is aligned to the chart first: a Viterbi
pass walks the sheet slot by slot (a slot is a beat of the sheet's bar) as the chart's beats go by, stepping
one slot a beat, with a cost for waiting or skipping a slot (a tempo the sheet does not keep), and from the
end of any section to the start of any section with a cost (another order). A recording's parts the sheet does not have
(a spontaneous part, an improvised solo) may be left outside the sheet: such a beat earns a weak match's worth,
and going there or back costs as a section jump does. The sheet is tried in all twelve
transpositions (a video in another key) and at half, the same, and double the chart's beat; the best is kept.
Accuracy is then the share of the chart's beats, from its first chord to its last, whose chord matches the
aligned sheet's:
  root   the root alone
  majmin root and major or minor (a seventh is major, m7 minor; sus, dim as major and minor)
  full   root and the quality as the chart names it (the sheet's 9ths and 6ths reduced to the chart's qualities)
  bass   root and the note under it (D/F#; a chord without a slash has its root there)
The sheet is aligned to each chart anew, in that chart's favour: compare two charts of different roots on one shared
alignment too, or a gain may be the alignment's alone.
Beats outside the sheet count as misses; majmin_on is majmin over the beats on the sheet only, and coverage
their share, so a chart cannot gain by being pushed off the sheet.
With the recording's lyrics, the alignment also rewards a beat sung where the sheet's line has words (or not sung
where it has none), which places the sheet's sections far better.
Sections: a chart section boundary within a bar of the aligned sheet's is a hit (F1; a section played times times
counts as that many), the ratio of the chart's boundaries to the sheet's (over 1: it splits more), the share of
beats whose section name matches the sheet's, and the form: 1 - the edit distance between the chart's and the
sheet's lists of section names (the same one back to back once), which needs no alignment. Lines (with lyrics): boundaries of the chart's lines against the
sheet's lyric lines, as F1 within a bar.

The alignment is generous (it picks the best of many readings), so the numbers are upper bounds; they compare
versions of app/chords.py on the same set, which is what they are for. Linear in beats times sheet slots.
"""

import argparse
import html
import json
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# --- the songbook -------------------------------------------------------------------------------------------------

NOTE_PCS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11, "H": 11}
CHORD = re.compile(r"^([A-H])([#b]?)([^/]*?)(?:/([A-H])([#b]?))?$")
# A sheet's chord suffix as the chart's quality.
QUALITIES = {
    "": "", "5": "", "6": "", "aug": "", "+": "", "maj": "", "M": "",
    "m": "m", "mi": "m", "min": "m", "m6": "m",
    "7": "7", "9": "7", "13": "7", "11": "7", "7sus4": "7", "7sus": "7",
    "maj7": "maj7", "maj9": "maj7", "M7": "maj7", "Δ": "maj7", "Δ7": "maj7",
    "m7": "m7", "m9": "m7", "m11": "m7", "mi7": "m7", "min7": "m7",
    "sus": "sus4", "sus4": "sus4", "4": "sus4",
    "sus2": "sus2", "2": "sus2",
    "dim": "dim", "°": "dim", "dim7": "dim", "m7b5": "dim",
    "add9": "add9", "add2": "add9", "(add9)": "add9", "6/9": "add9", "69": "add9",
    "madd9": "madd9", "m(add9)": "madd9", "madd2": "madd9", "m2": "madd9",
}
SIMPLE = {"": "", "m": "m", "7": "", "maj7": "", "m7": "m", "sus4": "", "sus2": "", "dim": "m", "add9": "",
          "madd9": "m"}
SECTION_WORDS = [
    ("pre_chorus", r"PRE[- ]?CHORUS|PRE[- ]?REFREN|PREREFREN"),
    ("tag", r"POST[- ]?CHORUS|POST[- ]?REFREN|TAG|VAMP"),
    ("verse", r"ZWROTKA|ZWRTOKA|VERSE|ZW"),
    ("chorus", r"REFREN|RERFEN|REFRAIN|CHORUS|REF"),
    ("bridge", r"PRE[- ]?BRIDGE|BRIDGE|MOST"),
    ("intro", r"INTRO|WST[EĘ]P"),
    ("outro", r"OUTRO|ENDING|END|CODA|ZAKO[NŃ]CZENIE"),
    ("interlude", r"INTERLUDE|INTRELUDE|INSTRUMENTAL|INST|PRZEJ[SŚ]CIE|BREAK|TU?OURNAROUND|TURNAROUND|SOLO|RIFF"),
]
HEADER = re.compile(r"^\s*(" + "|".join(pattern for _, pattern in SECTION_WORDS) + r")\b(.*)$")
TIMES = re.compile(r"\(?\s*[x×]\s*(\d{1,2})\s*\)?|\(?\s*(\d{1,2})\s*[x×]\s*\)?", re.IGNORECASE)
URL = re.compile(r"https?://(?:www\.)?(?:youtube\.com/watch\?[^\s\]]*v=[\w-]{11}|youtu\.be/[\w-]{11})[^\s\]]*")
META = re.compile(r"BPM:\s*([\d.]+)\s*,\s*(\d{1,2})/(\d{1,2})")
SKIP_TITLES = ("MSZA", "PIEŚNI", "KOLĘDY", "REFERENCES")


def docx_lines(path: str) -> list[str]:
    """The document's paragraphs as text, a line break inside one as its own line, links as their address."""
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8")
        rels = z.read("word/_rels/document.xml.rels").decode("utf-8")
    targets = dict(re.findall(r'Id="([^"]+)"[^>]*Target="([^"]+)"', rels))
    lines = []
    for paragraph in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        text = ""
        for token in re.finditer(r'<w:hyperlink [^>]*r:id="([^"]+)"|<w:t(?: [^>]*)?>([^<]*)</w:t>|<w:tab/>|<w:br/>',
                                 paragraph):
            if token.group(1):
                text += " " + targets.get(token.group(1), "") + " "
            elif token.group(2) is not None:
                text += html.unescape(token.group(2))
            elif token.group(0) == "<w:tab/>":
                text += "\t"
            else:
                text += "\n"
        lines.extend(text.split("\n"))
    return lines


def parse_chord(token: str) -> dict | None:
    match = CHORD.match(token.strip())
    if not match:
        return None
    letter, accidental, suffix, bass_letter, bass_accidental = match.groups()
    quality = QUALITIES.get(suffix.replace("(", "").replace(")", "") if suffix not in QUALITIES else suffix)
    if quality is None:
        return None
    root = (NOTE_PCS[letter] + {"#": 1, "b": -1, "": 0}[accidental]) % 12
    chord = {"root": root, "quality": quality}
    if bass_letter:
        chord["bass"] = (NOTE_PCS[bass_letter] + {"#": 1, "b": -1, "": 0}[bass_accidental]) % 12
    return chord


def parse_bar(text: str) -> list | None:
    """A bar's slots: [chord, share of the bar] pairs. "D . . F#m7" is four beats, D for three; "Em7 Bm" two
    halves. None when it holds anything but chords and dots."""
    tokens = text.split()
    if not tokens:
        return None
    slots: list = []
    for token in tokens:
        if token == ".":
            if not slots:
                return None
            slots.append([slots[-1][0]])
            continue
        if token.upper() in ("N.C.", "NC", "N.C", "-"):
            slots.append([None])
            continue
        chord = parse_chord(token)
        if chord is None:
            return None
        slots.append([chord])
    share = 1 / len(slots)
    return [[slot[0], share] for slot in slots]


def _section_name(word: str) -> str:
    for name, pattern in SECTION_WORDS:
        if re.fullmatch(pattern, word):
            return name
    return "interlude"


def parse_songbook(lines: list[str]) -> list[dict]:
    """Songs with a video link and bar-notated chords: their meta and sections, as the fixture keeps them."""
    toc = []
    for line in lines[:400]:
        match = re.match(r"^(.+?)\t(\d+)\s*$", line)
        if match and match.group(1).strip() not in SKIP_TITLES:
            toc.append(match.group(1).strip())
    titles = set(toc)
    starts = [i for i, line in enumerate(lines) if line.strip() in titles and i > 200]
    songs = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        song = _parse_song(lines[start].strip(), lines[start + 1:end])
        if song is not None:
            songs.append(song)
    # One sheet a video: the first (the songbook's default key).
    seen, unique = set(), []
    for song in songs:
        if song["video"] not in seen:
            seen.add(song["video"])
            unique.append(song)
    for index, song in enumerate(unique):
        song["id"] = f"s{index:02d}"
    return unique


def _parse_song(title: str, body: list[str]) -> dict | None:
    head = " ".join(body[:4])
    url = URL.search(head)
    if not url:
        return None
    video_id = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url.group(0)).group(1)
    meta = META.search(head)
    note = head[url.end():url.end() + 60].strip()
    note_match = re.match(r"^\(([^)]{1,40})\)", note)
    sections: list[dict] = []
    current = None
    by_label: dict[str, dict] = {}
    for raw in body[2:]:
        line = raw.replace("\xa0", " ")
        if "|" in line:
            text, rest = line.split("|", 1)
            rest = "|" + rest
        else:
            text, rest = line, ""
        header = HEADER.match(text.strip())
        if header and not re.search(r"[a-wyząćęłńóśźż]", header.group(2)):
            word, after = header.group(1), header.group(2)
            label = (word + " " + re.sub(r"\(.*?\)|\d+:\d+|[x×]\s*\d+|\d+\s*[x×]", "", after)).split()
            label_text = " ".join(label)
            times = TIMES.search(after)
            current = {"name": _section_name(word), "label": label_text,
                       "times": int(times.group(1) or times.group(2)) if times else 1, "lines": []}
            sections.append(current)
            text = ""
        if not rest.strip():
            continue
        if current is None:
            current = {"name": "intro", "label": "", "times": 1, "lines": []}
            sections.append(current)
        # Bars between pipes; a repeat after the last pipe repeats the line.
        parts = rest.split("|")
        trailing = parts[-1]
        bars = []
        for part in parts[1:-1]:
            if not part.strip():
                continue
            bar = parse_bar(part)
            if bar is None:
                # A note ("<- the last time", "(2x)"): the bars before it are the line's.
                break
            bars.append(bar)
        if not bars:
            continue
        repeat = TIMES.search(trailing)
        line_entry = {"bars": bars, "words": bool(re.search(r"\w", text))}
        for _ in range(int(repeat.group(1) or repeat.group(2)) if repeat else 1):
            current["lines"].append(line_entry)
    # A section without bars repeats the last one of its label (or of its name).
    resolved = []
    for section in sections:
        if section["lines"]:
            by_label[section["label"]] = section
            by_label.setdefault(section["name"], section)
            by_label[section["name"]] = section
            resolved.append(section)
        else:
            source = by_label.get(section["label"]) or by_label.get(section["name"])
            if source is not None:
                resolved.append({**section, "lines": source["lines"]})
    if sum(len(line["bars"]) for s in resolved for line in s["lines"]) < 8:
        return None
    return {
        "title": title,
        "video": video_id,
        "video_note": note_match.group(1) if note_match else "",
        "bpm": float(meta.group(1)) if meta else None,
        "meter": [int(meta.group(2)), int(meta.group(3))] if meta else None,
        "sections": [{"name": s["name"], "label": s["label"], "times": min(s["times"], 8), "lines": s["lines"]}
                     for s in resolved],
    }


def command_parse(args) -> None:
    songs = parse_songbook(docx_lines(args.songbook))
    Path(args.output).write_text(json.dumps(songs, ensure_ascii=False, separators=(",", ":")) + "\n",
                                 encoding="utf-8")
    for song in songs:
        bars = sum(len(line["bars"]) * s["times"] for s in song["sections"] for line in s["lines"])
        print(f"{song['id']} {song['video']} {bars:4d} bars {song['bpm']} {song['meter']} {song['title']}"
              f" {song['video_note']}")


# --- scoring ------------------------------------------------------------------------------------------------------

# Viterbi costs, in beats' worth of matches: waiting on a slot or skipping one (a tempo the sheet does not keep),
# and moving from the end of a section to the start of any (another order than the sheet's).
STAY = 0.35
SKIP = 0.35
JUMP = 3.0
# A beat outside the sheet (a spontaneous part, an improvised solo the songbook leaves out) earns this, as a weak
# match would; going there or back costs a JUMP. Its beats are left out of the "_on" accuracies and counted as
# misses in the plain ones, so a chart cannot gain by being pushed off the sheet.
OFF = 0.3
# With lyrics: a beat sung where the sheet has words, or not sung where it has none, as a share of a chord match.
SUNG_MATCH = 0.5
# What the chart's section name is called on a sheet.
SHEET_NAMES = {"tag": "interlude"}


def sheet_slots(song: dict) -> tuple[list, list[int], list[int], list[str], list[int], int]:
    """The sheet as one sequence of beat slots: each slot's chord, section instance, line start, and bar start
    flags; each section instance's name; and the slots a bar holds."""
    numerator, denominator = song.get("meter") or (4, 4)
    per_bar = numerator // 3 if denominator == 8 and numerator % 3 == 0 and numerator > 3 else numerator
    chords, instance, line_starts, names, bar_starts = [], [], [], [], []
    for section in song["sections"]:
        for _ in range(section["times"]):
            names.append(SHEET_NAMES.get(section["name"], section["name"]))
            for line in section["lines"]:
                line_starts.append(len(chords) if line["words"] else -1)
                for bar in line["bars"]:
                    bar_starts.append(len(chords))
                    edges, total = [], 0.0
                    for chord, share in bar:
                        total += share
                        edges.append((total, chord))
                    for slot in range(per_bar):
                        middle = (slot + 0.5) / per_bar
                        chord = next((c for edge, c in edges if middle < edge + 1e-9), edges[-1][1])
                        chords.append(chord)
                        instance.append(len(names) - 1)
    return chords, instance, [s for s in line_starts if s >= 0], names, bar_starts, per_bar


def sheet_sung(song: dict) -> list[bool]:
    """Each of the sheet's slots (as sheet_slots gives them): whether its line has words."""
    numerator, denominator = song.get("meter") or (4, 4)
    per_bar = numerator // 3 if denominator == 8 and numerator % 3 == 0 and numerator > 3 else numerator
    return [line["words"] for section in song["sections"] for _ in range(section["times"])
            for line in section["lines"] for _ in line["bars"] for _ in range(per_bar)]


def chart_sung(score, beat_starts: list[int], lyric_lines) -> list[bool] | None:
    """Each chart beat: whether a lyric line is sung at its middle."""
    import bisect
    if not lyric_lines:
        return None
    measures = score.measures
    starts = [m.start for m in measures]
    ends = sorted((start, end) for start, end, *_ in lyric_lines if isinstance(start, (int, float)))
    line_starts = [start for start, _ in ends]
    reach = []
    furthest = float("-inf")
    for _, end in ends:
        furthest = max(furthest, end)
        reach.append(furthest)
    sung = []
    for index, start in enumerate(beat_starts):
        following = beat_starts[index + 1] if index + 1 < len(beat_starts) else start + 4
        middle = (start + following) / 2
        m = max(0, bisect.bisect_right(starts, middle) - 1)
        measure = measures[m]
        after = measures[m + 1].seconds if m + 1 < len(measures) else measure.seconds + (measure.seconds - measures[m - 1].seconds if m else 2.0)
        second = measure.seconds + (after - measure.seconds) * (middle - measure.start) / measure.length
        k = bisect.bisect_right(line_starts, second) - 1
        sung.append(k >= 0 and reach[k] > second)
    return sung


def _label(chord: dict | None, kind: str, shift: int = 0):
    if chord is None:
        return None
    root = (chord["root"] + shift) % 12
    if kind == "root":
        return root
    if kind == "majmin":
        return root, SIMPLE[chord["quality"]]
    if kind == "bass":
        # The root and the note under it: a chord without a slash has its root there.
        return root, (chord["bass"] + shift) % 12 if chord.get("bass") is not None else root
    return root, chord["quality"]


def chart_beats(score) -> tuple[list, list[int], list[float]]:
    """The chart's chord at every beat (as {root, quality}), each beat's grid start, and its time."""
    from app import chords as chord_module, sheet_music
    import bisect
    chart = score.chart
    beats = chord_module._beats(score.measures, sheet_music.DIVISIONS, chart["metered"])
    starts = [change["start"] for change in chart["changes"]]
    labels = []
    for start, _, _ in beats:
        index = bisect.bisect_right(starts, start) - 1
        chord_index = chart["changes"][index]["chord"] if index >= 0 else None
        entry = None if chord_index is None else chart["chords"][chord_index]
        labels.append(None if entry is None else {"root": entry["root_pc"], "quality": entry["quality"],
                                                  **({"bass": entry["bass_pc"]} if "bass_pc" in entry else {})})
    return labels, [start for start, _, _ in beats], []


def align(chart_labels: list, song: dict, rates=(0.5, 1.0, 2.0), sung: list[bool] | None = None) -> dict:
    """The best alignment of the sheet to the chart's beats: transposition, rate, and for every beat the sheet
    slot it is at. With sung, whether each chart beat has words, a beat matching its slot's words counts too."""
    import numpy as np
    slots, instance, _, _, _, _ = sheet_slots(song)
    slot_sung = np.array(sheet_sung(song))
    best = None
    first = next((i for i, c in enumerate(chart_labels) if c is not None), 0)
    last = max((i for i, c in enumerate(chart_labels) if c is not None), default=-1) + 1
    beats = chart_labels[first:last]
    if not beats or not slots:
        return {"score": 0, "path": [], "first": first, "shift": 0, "rate": 1.0, "frames": []}
    for rate in rates:
        # Frames: the sheet at the chart's beat rate, each frame a sheet slot.
        frames = [int(f * rate) for f in range(int(len(slots) / rate))]
        if not frames:
            continue
        frame_instance = np.array([instance[s] for s in frames])
        starts = np.flatnonzero(np.r_[True, frame_instance[1:] != frame_instance[:-1]])
        ends = np.r_[starts[1:] - 1, len(frames) - 1]
        for shift in range(12):
            sheet = [_label(slots[s], "majmin", shift) for s in frames]
            vocabulary = {label: i for i, label in enumerate(set(sheet) | {_label(c, "majmin") for c in beats})}
            sheet_ids = np.array([vocabulary[label] if label is not None else -1 for label in sheet])
            n = len(frames)
            off_state = n   # the state outside the sheet
            score = np.full(n + 1, -1e9)
            back = np.zeros((len(beats), n + 1), dtype=np.int32)
            for t, chord in enumerate(beats):
                label = _label(chord, "majmin")
                match = (sheet_ids == vocabulary[label]).astype(float) if label is not None else np.zeros(n)
                if sung is not None:
                    match += SUNG_MATCH * (slot_sung[frames] == sung[first + t])
                match = np.r_[match, OFF]
                if t == 0:
                    new = np.full(n + 1, -1e9)
                    new[starts] = 0.0
                    new[off_state] = -JUMP
                    back[t] = np.arange(n + 1)
                else:
                    sheet_score = score[:n]
                    step = np.r_[-1e9, sheet_score[:-1]]
                    stay = sheet_score - STAY
                    skip = np.r_[-1e9, -1e9, sheet_score[:-2]] - SKIP
                    choices = np.vstack([step, stay, skip])
                    which = choices.argmax(axis=0)
                    new = np.r_[choices.max(axis=0), -1e9]
                    origin = np.r_[np.arange(n) - np.array([1, 0, 2])[which], off_state]
                    # From the end of any section, or from outside the sheet, to the start of any section.
                    end_best = ends[sheet_score[ends].argmax()]
                    source = off_state if score[off_state] > score[end_best] else end_best
                    jump = score[source] - JUMP
                    better = jump > new[starts]
                    new[starts[better]] = jump
                    origin[starts[better]] = source
                    # Outside the sheet: staying there, or leaving the sheet from anywhere.
                    leave = int(sheet_score.argmax())
                    if score[off_state] >= sheet_score[leave] - JUMP:
                        new[off_state], origin[off_state] = score[off_state], off_state
                    else:
                        new[off_state], origin[off_state] = sheet_score[leave] - JUMP, leave
                    back[t] = origin
                score = new + match
            total = float(score.max())
            if best is None or total > best["score"]:
                state = int(score.argmax())
                path = [0] * len(beats)
                for t in range(len(beats) - 1, -1, -1):
                    path[t] = state
                    state = int(back[t][state])
                best = {"score": total, "path": path, "first": first, "shift": shift, "rate": rate,
                        "frames": frames}
    return best


def _f1(found: list[int], truth: list[int], tolerance: int) -> float:
    if not found and not truth:
        return 1.0
    if not found or not truth:
        return 0.0
    hit_found = sum(1 for f in found if any(abs(f - t) <= tolerance for t in truth))
    hit_truth = sum(1 for t in truth if any(abs(f - t) <= tolerance for f in found))
    precision, recall = hit_found / len(found), hit_truth / len(truth)
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def _form(names: list[str]) -> list[str]:
    """A form as a chord sheet lists it: section names in order, the same one back to back once."""
    return [name for i, name in enumerate(names) if i == 0 or names[i - 1] != name]


def _edit_distance(a: list, b: list) -> int:
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        previous, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (x != y))
    return row[-1]


def form_score(chart_names: list[str], song: dict) -> float:
    """How alike the chart's form and the sheet's are, without aligning them: 1 - their edit distance over the
    longer's length."""
    ours = _form(chart_names)
    theirs = _form([SHEET_NAMES.get(s["name"], s["name"]) for s in song["sections"]])
    return 1 - _edit_distance(ours, theirs) / max(1, len(ours), len(theirs))


def score_chart(score, song: dict, lyric_lines=None) -> dict:
    """The chart of score (app.sheet_music.Score) against the song's sheet; with the recording's lyric lines,
    aligned by where words are sung too."""
    import bisect
    chart = score.chart
    labels, beat_starts, _ = chart_beats(score)
    alignment = align(labels, song, sung=chart_sung(score, beat_starts, lyric_lines))
    slots, instance, line_starts, names, bar_starts, per_bar = sheet_slots(song)
    first, path, frames, shift = alignment["first"], alignment["path"], alignment["frames"], alignment["shift"]
    result = {"metered": chart["metered"], "beats": len(path), "shift": shift, "rate": alignment["rate"]}
    if not path:
        return result
    on_sheet = [t for t, frame in enumerate(path) if frame < len(frames)]
    result["coverage"] = len(on_sheet) / len(path)
    for kind in ("root", "majmin", "full", "bass"):
        hits = sum(1 for t in on_sheet
                   if labels[first + t] is not None and _label(labels[first + t], kind) == _label(slots[frames[path[t]]], kind, shift))
        result[kind] = hits / len(path)
        result[kind + "_on"] = hits / max(1, len(on_sheet))
    # Sections, in beats of the aligned span; outside the sheet is an instance of its own.
    sheet_instance = [instance[frames[frame]] if frame < len(frames) else -1 for frame in path]
    truth = [t for t in range(1, len(path)) if sheet_instance[t] != sheet_instance[t - 1]]
    tolerance = per_bar if chart["metered"] else 4
    if chart["metered"]:
        measure_starts = [m.start for m in score.measures]
        # A section played times times back to back is that many parts, as the sheet's repeats are.
        found = [bisect.bisect_left(beat_starts, measure_starts[s["start"] + k * (s["end"] - s["start"]) // s.get("times", 1)])
                 - first for s in chart["sections"] for k in range(s.get("times", 1))]
    else:
        changes = chart["changes"]
        found = [bisect.bisect_left(beat_starts, changes[s["start"]]["start"]) - first for s in chart["sections"]]
    found = [f for f in found if 0 < f < len(path)]
    result["sections_f1"] = _f1(found, truth, tolerance)
    # How many boundaries the chart has for each of the sheet's: above 1, it splits more than the sheet.
    result["sections_ratio"] = len(found) / max(1, len(truth))
    result["sections"] = len(chart["sections"])
    result["form"] = form_score([section["name"] for section in chart["sections"]], song)
    if chart["metered"] and chart["sections"]:
        name_at = [None] * len(path)
        for section in chart["sections"]:
            begin = bisect.bisect_left(beat_starts, measure_starts[section["start"]]) - first
            end = bisect.bisect_left(beat_starts, measure_starts[section["end"] - 1] + score.measures[section["end"] - 1].length) - first
            for t in range(max(0, begin), min(len(path), end)):
                name_at[t] = section["name"]
        result["names"] = sum(1 for t in on_sheet if name_at[t] == names[sheet_instance[t]]) / max(1, len(on_sheet))
        # Which name the chart gives the beats of each of the sheet's: "sheet>chart" -> beats.
        confusion: dict[str, int] = {}
        for t in on_sheet:
            pair = f"{names[sheet_instance[t]]}>{name_at[t]}"
            confusion[pair] = confusion.get(pair, 0) + 1
        result["name_confusion"] = confusion
    # Lines: where the sheet's lyric lines start, against the chart's lines.
    if chart.get("line_lyrics") is not None or (not chart["metered"] and chart.get("lines")):
        sheet_slot = [frames[frame] if frame < len(frames) else -1 for frame in path]
        starts = set(line_starts)
        truth_lines = [t for t in range(1, len(path)) if sheet_slot[t] in starts and sheet_slot[t - 1] != sheet_slot[t]]
        if chart["metered"]:
            line_found = [bisect.bisect_left(beat_starts, measure_starts[a]) - first for a, _ in chart["lines"]]
        else:
            line_found = [bisect.bisect_left(beat_starts, chart["changes"][a]["start"]) - first for a, _ in chart["lines"]]
        line_found = [f for f in line_found if 0 < f < len(path)]
        result["lines_f1"] = _f1(line_found, truth_lines, per_bar)
        result["lines"] = len(chart["lines"])
    return result


def score_file(path: Path, song: dict, lyric_lines=None) -> dict:
    from app import sheet_music
    data = path.read_bytes()
    score = sheet_music.generate(data, lyrics=lyric_lines or None)
    if score.chart is None:
        return {"metered": None}
    return score_chart(score, song, lyric_lines)


def _lyric_lines(folder: Path):
    path = folder / "lyrics.json"
    if not path.is_file():
        return None
    document = json.loads(path.read_text(encoding="utf-8"))
    return [(line["start"], line["end"], line.get("text", "")) for line in document.get("lines", [])]


HELD_OUT = 4   # every fourth song, from the fourth, is held out of tuning


def command_score(args) -> None:
    songs = json.loads(Path(args.sheets).read_text(encoding="utf-8"))
    results = Path(args.results)
    rows = []
    names = [n for n in args.files.split(",") if n]
    for index, song in enumerate(songs):
        if args.only and song["id"] not in args.only.split(","):
            continue
        folder = results / song["id"]
        lyric_lines = _lyric_lines(folder) if not args.no_lyrics else None
        for name in names:
            path = folder / (name + ".mid")
            if not path.is_file():
                continue
            row = {"id": song["id"], "file": name, "held_out": index % HELD_OUT == HELD_OUT - 1,
                   "lyrics": lyric_lines is not None}
            try:
                row.update(score_file(path, song, lyric_lines))
            except Exception as error:   # one song's fault is reported, not fatal
                row["error"] = f"{type(error).__name__}: {error}"
            rows.append(row)
            if not args.json:
                print(_format(row), flush=True)
    if args.json:
        print(json.dumps(rows))
        return
    for name in names:
        for held in (False, True):
            group = [r for r in rows if r["file"] == name and r["held_out"] == held and r.get("beats")]
            if not group:
                continue
            line = f"{name:>14} {'held-out' if held else 'tuning':8} n={len(group):2d}"
            for key in ("root", "majmin", "full", "bass", "majmin_on", "coverage", "sections_f1", "names", "lines_f1"):
                values = [r[key] for r in group if key in r]
                if values:
                    line += f" {key}={sum(values) / len(values):.3f}"
            line += f" metered={sum(1 for r in group if r['metered']) / len(group):.2f}"
            print(line)


def _format(row: dict) -> str:
    if "error" in row:
        return f"{row['id']} {row['file']:>14} ERROR {row['error']}"
    if not row.get("beats"):
        return f"{row['id']} {row['file']:>14} no chart"
    parts = [f"{row['id']} {row['file']:>14} {'M' if row['metered'] else 'U'}{'*' if row['held_out'] else ' '}",
             f"root={row['root']:.2f} mm={row['majmin']:.2f} full={row['full']:.2f} bass={row['bass']:.2f}",
             f"on={row['majmin_on']:.2f} cov={row['coverage']:.2f}", f"sec={row['sections_f1']:.2f}/{row['sections']}"]
    if "names" in row:
        parts.append(f"names={row['names']:.2f}")
    if "lines_f1" in row:
        parts.append(f"lines={row['lines_f1']:.2f}/{row['lines']}")
    parts.append(f"shift={row['shift']} rate={row['rate']}")
    return " ".join(parts)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    parse = commands.add_parser("parse")
    parse.add_argument("songbook")
    parse.add_argument("output")
    score = commands.add_parser("score")
    score.add_argument("sheets")
    score.add_argument("results")
    score.add_argument("--json", action="store_true")
    score.add_argument("--only", default="", help="song ids, comma-separated")
    score.add_argument("--files", default="piano-raw,ensemble-full", help="the MIDI files' names, comma-separated")
    score.add_argument("--no-lyrics", action="store_true", help="score without the lyrics beside the files")
    args = parser.parse_args(argv)
    if sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    {"parse": command_parse, "score": command_score}[args.command](args)


if __name__ == "__main__":
    main()
