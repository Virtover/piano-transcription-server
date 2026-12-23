"""The chord chart of a MIDI file: its key, tempo, and meter, the chord of
every beat, and its sections, as a chord sheet writes them.

app.sheet_music calls chart() while it makes the sheet music, so the chart
comes in the same answer, from the same parsed notes, at no extra request.

Chords: each beat gets the pitch classes sounding in it, weighed by how long
they sound there (a held note fades over the next beats), and the lowest
note sounding, the bass. Every chord of CHORDS on every root is scored
against them (the cosine of the beat's pitch classes with the chord's tones,
so a chord with tones that do not sound fits less: C E G is C, not Am7). On
bars, half of each fit is a small learned model's instead (app.chord_model,
trained on hundreds of songs: what musicians call a beat's chord despite
voicings and passing notes). A
Viterbi pass picks the sequence that fits best with a
cost for every change, higher off the strong beats: melody notes and passing
tones average out over a chord's beats instead of changing it. A change
where a new bass is struck costs little, so a chord of one beat is heard.
Notes sound as long as the sustain pedal holds them (app.sheet_music gives
them so), and a short silence keeps the chord before it. Each chord's
quality (C, C7, Cmaj7, Csus4, ...) is then chosen over its whole span
(_qualities): a seventh that sounds through the chord is written.

Lines: with the song's lyrics (a job's captions, app.lyrics), the chart's
lines start where its lyric lines do, snapped to the nearest bar, or without
bars to the nearest beat, a chord split there if it goes on.

Bars: in a result with a tempo map (app/transcription/tempo.py) every beat
of the recording is a quarter note and the bars follow its downbeats, so a
tempo that drifts or wavers still has its chords in the right bars. A file
whose notes do not follow its own beats (a result at a fixed 120 BPM, whose
beats were too unclear for a tempo map) is not metered: its chords are given by
time, with no tempo and no sections, since its bars mean nothing.

Sections: with lyrics, where words are sung and which words come back
(_lyric_sections): sections start with sung lines, the words that return
are the chorus, new words a verse, and after the second chorus a vamp or
new words on new chords the bridge; bars without words are the intro,
outro, or an interlude. When no words come back, lines in a row that open
alike are the chorus (_refrain_sections), else the chords' sections are
cut and named by where words are sung (_name_sung). Without lyrics, bars
are grouped in phrases of PHRASE_BARS, phrases with mostly the same chords
are the same group, and runs of groups that repeat become one section.
Names (intro, verse, chorus, bridge, ...) are guesses from where and how
often they come; the app lets the user correct them. Without lyrics, only
the intro, outro, and interludes keep theirs: a verse and a chorus often
have the same chords, so the parts between are `section`, numbered by
their music (_neutral).
Names are codes, never text: the app shows them in its own language.

Repeats: bars that are played again share what is heard in them before the
chords are chosen (_pool_repeats), so a passage that comes back reads alike.

Every step is linear in the notes and beats, or bounded by a constant
(MAX_GROUPS, MAX_NGRAM, POOL_HORIZON); nothing here imports app.config.
"""

import bisect
import math
import re
import statistics

import numpy as np

from app import chord_model

# Krumhansl and Kessler's key profiles, from the tonic up.
MAJOR_PROFILE = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
MINOR_PROFILE = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]

# Chord qualities: (code, intervals from the root, cost per beat, the simple chart's code). The cost is what an
# extra tone must outweigh: a seventh or ninth sounds through a chord's beats, not in one melody note. Pianists
# colour plain chords with sixths, sevenths, and ninths that a chord sheet does not write, so the costs are high:
# on real recordings (scripts/chord_eval.py) lower ones named most chords with a tone their sheets did not have.
CHORDS = [
    ("", (0, 4, 7), 0.0, ""),
    ("m", (0, 3, 7), 0.0, "m"),
    ("7", (0, 4, 7, 10), 0.38, "7"),
    ("maj7", (0, 4, 7, 11), 0.38, ""),
    ("m7", (0, 3, 7, 10), 0.3, "m"),
    ("sus4", (0, 5, 7), 0.38, ""),
    ("sus2", (0, 2, 7), 0.5, ""),
    ("dim", (0, 3, 6), 0.38, "m"),
    ("add9", (0, 2, 4, 7), 0.6, ""),
    ("madd9", (0, 2, 3, 7), 0.6, "m"),
]
# How a chord fits a beat: COSINE_SCALE times (the cosine of the beat's pitch classes with the chord's tones, less
# COSINE_FLOOR), less the chord's cost. Tuned on real recordings (scripts/chord_eval.py).
COSINE_SCALE = 1.5
COSINE_FLOOR = 0.4
# The learned model's share of each fit (app.chord_model), and its log-probabilities' scale: tested on songs the
# model was not trained on (four-fold, scripts/train_chord_model.py).
MODEL_SHARE = 0.5
MODEL_SCALE = 0.5
# In choosing a quality on a root already chosen (_qualities), the model's share, its scale, and how much less a chord
# beyond the plain triad costs than in CHORDS there. Against the templates alone (scripts/chord_eval.py), a third fewer
# sevenths, suspensions, and ninths that are not in the songs' sheets are written, and a tenth more that are. A larger
# share scores higher by writing hardly any of them, even where one is played plainly.
QUALITY_SHARE = 0.15
QUALITY_SCALE = 0.5
QUALITY_DISCOUNT = 0.2
# Bars played again share what is heard in them (_pool_repeats): windows of POOL_BARS bars alike above the song's
# POOL_QUANTILE of likenesses (at least POOL_FLOOR, at most POOL_CEILING: in a song played alike every time, a
# repeat with one bar played otherwise still counts), each beat adding POOL_WEIGHT times its repeats' mean, compared
# within POOL_HORIZON bars.
POOL_BARS = 4
POOL_QUANTILE = 0.9
POOL_FLOOR = 0.5
POOL_CEILING = 0.9
POOL_WEIGHT = 2.5
POOL_HORIZON = 256
# A beat's own chord counts this many votes against its repeats' (_vote; a tie keeps it): enough repeats outvote a
# passing note, one repeat played otherwise never changes a chord struck on one beat (a turnaround).
VOTE_OWN = 3.0
# The bass on the chord's root, or on another of its tones (an inversion).
BASS_ROOT = 0.3
BASS_TONE = 0.08
# A chord of the key's scale is likelier than one outside it.
DIATONIC = 0.2
# The cost of a change on the bar's first beat, on its middle, and on another beat. A chord sheet changes
# chords by the bar or half bar; a change on another beat must be clear.
CHANGE_BAR = 0.5
CHANGE_HALF = 1.0
CHANGE_BEAT = 2.0
# The most a change costs where a new bass is struck. Cheap on a bar's last beat, where a chord of one beat leads
# into the next bar (D . . F#m7); dearer elsewhere, where a walking bass wrote more chords than the sheets have, and
# more of them wrong (scripts/chord_eval.py).
CHANGE_BASS = 1.2
CHANGE_BASS_LEAD = 0.6
# The least a change costs on a beat where nothing sounds: more than one on the bar's middle, where the next chord may
# be struck.
CHANGE_SILENT = 1.1
# The share of a change's full cost (a new bass takes nothing off it) that another quality on the same root pays
# (Csus4 C, D Dmaj7): a melody over a held chord is not a new chord.
SAME_ROOT_CHANGE = 0.75
# The most beats a chart is made of: 3,000 bars of eight beats. An odd meter can make many more (255/16), and the
# decoding's work grows with them: past this, the sheet music comes without a chart.
MAX_BEATS = 24_000
# Without bars: a change anywhere (cheaper than on a bar line, against the cosine's narrower range of fits).
UNMETERED_CHANGE = 0.4
# A held note's weight in the beats after its start, beat by beat, then SUSTAIN[-1] while it lasts, up to
# MAX_SUSTAIN beats: a chord held through two bars still counts in the second, and each note costs a bounded amount.
SUSTAIN = (1.0, 0.6, 0.35, 0.2)
MAX_SUSTAIN = 16
# A silence shorter than this many beats between two chords keeps the chord before it: a chord sheet goes on
# through a rest, a break, or a part the transcription has few notes in (16 bars; measured with chord_eval.py).
GAP_BEATS = 64
# A beat quieter than this share of the usual beat counts for less, and a silent one is no chord.
QUIET = 0.25
# Below the A under middle C, a note can be the bass; from the C above middle C, it is the melody's and counts
# for less.
BASS_BELOW = 57
MELODY_FROM = 72
MELODY_WEIGHT = 0.5
# A chord's bass is written (D/F#) when the same other note is its bass this share of its beats. At 0.6
# more than twice as many were written that are not in the songs' sheets, for a third more of those that are.
SLASH_SHARE = 0.8
# How metered a file without a tempo map must look: onsets that follow its sixteenth-note grid.
METERED_GRID = 0.35
MIN_TEMPO_MAP = 8
# Tempo changes of more than this share between the 10th and 90th percentile are not steady.
STEADY_SPREAD = 0.08
# Sections.
PHRASE_BARS = 4
# Names of the parts between sung ones, which chords alone place well.
GAP_NAMES = ("intro", "interlude", "outro")
# A part this short that is no chorus, verse, or bridge is an interlude.
SHORT_INTERLUDE = 4
# Without lyrics, a section shorter than this joins a neighbour (but the song's own intro and outro), and
# neighbours of one name are one section.
MIN_SECTION_BARS = 4
# Without bars, chords between repeated patterns are written this many to a line.
LINE_CHORDS = 4
SAME_PHRASE = 0.75
MAX_GROUPS = 40
MAX_NGRAM = 4
MAX_MERGES = 64
# A section's key is written when it differs from the song's by this much in correlation, over this many bars.
KEY_CHANGE_MARGIN = 0.1
KEY_CHANGE_BARS = 8
# A lyric line that starts within this many bars (or, without bars, beats) of the line before is on its line.
MIN_LINE_BARS = 2
MIN_LINE_BEATS = 8
# Sections from lyrics: an instrumental gap of this many bars ends a sung block, and a block of fewer words is
# not sung (automatic captions write "[Music]" as a word). Lines whose words, with those of the WINDOW_BARS from
# their start, match this well (cosine of their word counts) are the same words; one whose own words match less
# than SAME_OWN only leads into them. Lines whose own words match SAME_LINE are the same line sung again.
GAP_BARS = 3
MIN_SUNG_WORDS = 6
SAME_WORDS = 0.55
WINDOW_BARS = 4
SAME_OWN = 0.3
SAME_LINE = 0.8
# At most this many lines are compared, each with each: past it, the chords alone decide.
MAX_UNITS = 400
# This many sung lines in a row that open with the same REFRAIN_WORDS words are a chorus.
REFRAIN_LINES = 3
REFRAIN_WORDS = 2
WORD = re.compile(r"\w+")
MAX_LYRIC_CHARS = 400
# The most lyric lines a chart's lines follow (app.lyrics keeps no more).
MAX_LYRIC_LINES = 3000
# Major and relative minor this close are both named (F major / D minor).
RELATIVE_MARGIN = 0.12

MAJOR_TONICS = {-7: "Cb", -6: "Gb", -5: "Db", -4: "Ab", -3: "Eb", -2: "Bb", -1: "F", 0: "C", 1: "G", 2: "D",
                3: "A", 4: "E", 5: "B", 6: "F#", 7: "C#"}
LETTERS = "CDEFGAB"
LETTER_PCS = [0, 2, 4, 5, 7, 9, 11]
# Each semitone above the tonic as a step of the scale: the flat second, third, sixth, and seventh, the sharp fourth.
DEGREE_STEPS = [0, 1, 1, 2, 2, 3, 3, 4, 5, 5, 6, 6]
SHARP_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
FLAT_NAMES = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"]
MAJOR_SCALE = (0, 2, 4, 5, 7, 9, 11)
MINOR_SCALE = (0, 2, 3, 5, 7, 8, 10, 11)   # with the raised seventh of its dominant


# --- key ------------------------------------------------------------------------------------------------------------


def correlation(a: list[float], b: list[float]) -> float:
    mean_a, mean_b = sum(a) / len(a), sum(b) / len(b)
    da = [x - mean_a for x in a]
    db = [y - mean_b for y in b]
    norm = math.sqrt(sum(x * x for x in da) * sum(y * y for y in db))
    return sum(x * y for x, y in zip(da, db)) / norm if norm else -1.0


def key_scores(weights: list[float]) -> dict[tuple[int, str], float]:
    """How well each key, (tonic pitch class, mode), matches how long each pitch class sounds."""
    scores = {}
    for tonic in range(12):
        for mode, profile in (("major", MAJOR_PROFILE), ("minor", MINOR_PROFILE)):
            scores[(tonic, mode)] = correlation(weights, [profile[(pc - tonic) % 12] for pc in range(12)])
    return scores


def best_key(weights: list[float]) -> tuple[int, str]:
    scores = key_scores(weights)
    return max(scores, key=lambda key: (scores[key], key[1] == "major", -key[0]))


def fifths_of(tonic: int, mode: str) -> int:
    major_tonic = (tonic + 3) % 12 if mode == "minor" else tonic
    fifths = major_tonic * 7 % 12
    return fifths - 12 if fifths > 6 else fifths


def tonic_of(fifths: int, mode: str) -> int:
    major = fifths * 7 % 12
    return (major + 9) % 12 if mode == "minor" else major


class Spelling:
    """Note names in a key: each pitch class as the step of the scale it is (Bb in D major, the flat sixth)."""

    def __init__(self, fifths: int, mode: str):
        major_name = MAJOR_TONICS.get(fifths, "C")
        tonic_pc = tonic_of(fifths, mode)
        letter = LETTERS.index(major_name[0])
        if mode == "minor":
            letter = (letter + 5) % 7
        self.tonic_pc, self.letter, self.flats = tonic_pc, letter, fifths < 0
        self.scale = {(tonic_pc + step) % 12 for step in (MAJOR_SCALE if mode == "major" else MINOR_SCALE[:7])}

    def name(self, pc: int) -> str:
        letter = (self.letter + DEGREE_STEPS[(pc - self.tonic_pc) % 12]) % 7
        alter = (pc - LETTER_PCS[letter] + 6) % 12 - 6
        name = LETTERS[letter] + ("#" if alter > 0 else "b" if alter < 0 else "")
        # A double sharp or flat, or a Cb, Fb, E#, or B# outside the scale, reads worse than the plain name.
        if abs(alter) > 1 or (name in ("Cb", "Fb", "E#", "B#") and pc not in self.scale):
            return (FLAT_NAMES if self.flats else SHARP_NAMES)[pc]
        return name


def _key_json(tonic: int, mode: str) -> dict:
    fifths = fifths_of(tonic, mode)
    return {"tonic": Spelling(fifths, mode).name(tonic), "pc": tonic, "mode": mode, "fifths": fifths}


# --- beats ----------------------------------------------------------------------------------------------------------


def _beats(measures, divisions: int, metered: bool = True) -> list[tuple[int, int, float]]:
    """Every beat as (start, end, cost of a change there), in grid steps; a beat is one unit of the meter's
    denominator (three in a compound meter), and the bar's first and middle beats are its strong ones. Not metered, the beats are quarter
    notes of the file's own grid, none stronger than another: they only measure time."""
    if not metered:
        end = measures[-1].start + measures[-1].length if measures else 0
        unit = max(1, divisions)
        return [(position, min(position + unit, end), UNMETERED_CHANGE) for position in range(0, end, unit)]
    beats = []
    meter = (4, 4)
    for measure in measures:
        meter = measure.time or meter
        numerator, denominator = meter
        compound = denominator in (8, 16) and numerator % 3 == 0 and numerator > 3
        # A compound meter's beat is three of its units: 6/8 has two dotted quarters.
        unit = max(1, divisions * 4 // denominator) * (3 if compound else 1)
        count = numerator // 3 if compound else numerator
        for index, position in enumerate(range(measure.start, measure.start + measure.length, unit)):
            if index == 0:
                cost = CHANGE_BAR
            elif count % 2 == 0 and index == count // 2:
                cost = CHANGE_HALF
            else:
                cost = CHANGE_BEAT
            beats.append((position, min(position + unit, measure.start + measure.length), cost))
    return beats


def _profiles(notes, beats) -> tuple[list[list[float]], list[int | None], list[bool]]:
    """Each beat's pitch-class weights, its bass's pitch class (None when no low note sounds), and whether a
    new bass is struck on it: a low note, on the beat's first half, not the bass before."""
    starts = [start for start, _, _ in beats]
    weights = [[0.0] * 12 for _ in beats]
    lowest: list[int | None] = [None] * len(beats)
    struck: list[int | None] = [None] * len(beats)
    for note in notes:
        first = max(0, bisect.bisect_right(starts, note.start) - 1)
        if note.pitch < BASS_BELOW and first < len(beats):
            start, end, _ = beats[first]
            if 2 * (note.start - start) < end - start and (struck[first] is None or note.pitch < struck[first]):
                struck[first] = note.pitch
        for k, index in enumerate(range(first, min(first + MAX_SUSTAIN, len(beats)))):
            start, end, _ = beats[index]
            overlap = min(end, note.end) - max(start, note.start)
            if overlap <= 0:
                break
            weights[index][note.pitch % 12] += overlap * SUSTAIN[min(k, len(SUSTAIN) - 1)] * (MELODY_WEIGHT if note.pitch >= MELODY_FROM else 1.0)
            if note.pitch < BASS_BELOW and (lowest[index] is None or note.pitch < lowest[index]):
                lowest[index] = note.pitch
    basses = [None if pitch is None else pitch % 12 for pitch in lowest]
    moves = [pitch is not None and (t == 0 or basses[t - 1] != pitch % 12) for t, pitch in enumerate(struck)]
    return weights, basses, moves


# --- chords ---------------------------------------------------------------------------------------------------------


def _states(fifths: int, mode: str) -> list[tuple[int, int, tuple[int, ...], float]]:
    """Every chord as (root, quality index, its pitch classes, its fixed cost), diatonic ones a little cheaper."""
    tonic = tonic_of(fifths, mode)
    scale = {(tonic + step) % 12 for step in (MAJOR_SCALE if mode == "major" else MINOR_SCALE)}
    states = []
    for root in range(12):
        for quality, (_, intervals, cost, _) in enumerate(CHORDS):
            tones = tuple((root + interval) % 12 for interval in intervals)
            states.append((root, quality, tones, cost - (DIATONIC if all(t in scale for t in tones) else 0.0)))
    return states


def _emissions(weights, basses, states) -> "np.ndarray":
    """How well each chord fits each beat, as (beats, states): the cosine of the beat's pitch-class weights with
    the chord's tones, so a chord with tones that do not sound fits less than one whose tones all do (C E G
    fits C better than Am7, which holds them all too), and the bass on its root or another of its tones."""
    count = len(states)
    templates = np.zeros((count, 12))
    for s, (_, _, tones, _) in enumerate(states):
        templates[s, list(tones)] = 1.0 / math.sqrt(len(tones))
    w = np.asarray(weights, dtype=float).reshape(-1, 12)
    norms = np.linalg.norm(w, axis=1, keepdims=True)
    fits = COSINE_SCALE * ((w / np.where(norms > 0, norms, 1.0)) @ templates.T - COSINE_FLOOR)
    fits -= np.array([cost for *_, cost in states])
    roots = np.array([root for root, *_ in states])
    for t, bass in enumerate(basses):
        if bass is not None:
            fits[t] += np.where(roots == bass, BASS_ROOT, np.where(templates[:, bass] > 0, BASS_TONE, 0.0))
    return fits


def _qualities(path: list[int | None], weights, beats, states, learned=None) -> list[int | None]:
    """The quality of every beat of path, decoded again within each span of one root and family (major or
    minor, as the simple chart writes it): each quality of that family fits a beat by 2 * the share of its tones
    - 1 - its cost, and a change of quality on the root costs SAME_ROOT_CHANGE of the beat's change (Csus4 C).
    The cosine of _emissions finds roots and families best, but hears a played seventh as little more than its
    triad; this way a seventh, sixth, or ninth that sounds through the chord is written. With learned (_learned),
    QUALITY_SHARE of each fit is how likely the model holds the quality among its family's: a tone that sounds
    through a chord is often the player's own colour, which the model has learned to leave out."""
    w = np.asarray(weights, dtype=float).reshape(-1, 12)
    energies = w.sum(axis=1)
    sounding = energies[energies > 0]
    usual = float(np.median(sounding)) if len(sounding) else 1.0
    scales = np.minimum(1.0, energies / (usual * QUIET))
    shares = w / np.where(energies > 0, energies, 1.0)[:, None]
    qualities = len(CHORDS)
    minor = [CHORDS[q][3] == "m" for q in range(qualities)]
    result = list(path)
    t = 0
    while t < len(path):
        end = t
        family = None if path[t] is None else minor[states[path[t]][1]]
        root = None if path[t] is None else states[path[t]][0]
        while end < len(path) and path[end] is not None and family is not None \
                and states[path[end]][0] == root and minor[states[path[end]][1]] == family:
            end += 1
        if family is None:
            t += 1
            continue
        options = [root * qualities + q for q in range(qualities) if minor[q] == family]
        members = np.zeros((len(options), 12))
        for i, s in enumerate(options):
            members[i, list(states[s][2])] = 1.0
        costs = np.array([states[s][3] for s in options])
        if learned is not None:
            costs -= np.array([0.0 if CHORDS[s % qualities][0] in ("", "m") else QUALITY_DISCOUNT for s in options])
        fits = 2 * shares[t:end] @ members.T - 1 - costs
        if learned is not None:
            own = learned[t:end, options]
            own = own - np.log(np.exp(own).sum(axis=1, keepdims=True)) + math.log(len(options))
            fits = (1 - QUALITY_SHARE) * fits + QUALITY_SHARE * QUALITY_SCALE * own
        fits *= scales[t:end, None]
        score = fits[0].copy()
        back = []
        for u in range(1, end - t):
            turn = beats[t + u][2] * SAME_ROOT_CHANGE
            stay_or_turn = np.maximum(score, score.max() - turn)
            back.append(np.where(score >= score.max() - turn, np.arange(len(options)), int(score.argmax())))
            score = stay_or_turn + fits[u]
        choice = int(score.argmax())
        for u in range(end - t - 1, -1, -1):
            result[t + u] = options[choice]
            if u:
                choice = int(back[u - 1][choice])
        t = end
    return result


def _repeats(weights: list[list[float]], beats):
    """Which bars repeat which: (bar bounds in beats, bar lengths, [(d, bars i that repeat bar i + d)]), or None.

    Bars repeat one another where the POOL_BARS bars from them sound alike, bar by bar (the mean cosine of their
    pitch classes), above the song's own POOL_QUANTILE of such likenesses (within POOL_FLOOR and POOL_CEILING):
    a song's bars are all somewhat alike (one key, often one pattern), so only its likeliest repeats count; bars
    of other lengths never repeat each other. Bars are compared within POOL_HORIZON bars of each other only, so
    the work and memory grow linearly with the song."""
    starts = [t for t, beat in enumerate(beats) if beat[2] == CHANGE_BAR]
    count = len(starts)
    if count < 2 * POOL_BARS:
        return None
    bounds = np.array(starts + [len(beats)])
    lengths = np.diff(bounds)
    w = np.asarray(weights, dtype=float).reshape(-1, 12)
    bars = np.add.reduceat(w, bounds[:-1], axis=0) if len(w) else np.zeros((count, 12))
    norms = np.linalg.norm(bars, axis=1, keepdims=True)
    bars = bars / np.where(norms > 0, norms, 1.0)
    # For each distance d between bars: the likeness of the windows of POOL_BARS bars at i and i + d.
    windows = {}
    for d in range(POOL_BARS, min(POOL_HORIZON, count - POOL_BARS) + 1):
        alike = np.einsum("ij,ij->i", bars[:-d], bars[d:])
        sums = np.concatenate(([0.0], np.cumsum(alike)))
        windows[d] = (sums[POOL_BARS:] - sums[:-POOL_BARS]) / POOL_BARS   # window at i: bars i..i+POOL_BARS-1
    if not windows:
        return None
    every = np.concatenate(list(windows.values()))
    rank = min(len(every) - 1, int(POOL_QUANTILE * len(every)))
    limit = max(POOL_FLOOR, min(POOL_CEILING, float(np.partition(every, rank)[rank])))
    pairs = []
    for d, window in windows.items():
        # Bar i repeats bar i + d if a window holding both, in the same place, is alike enough.
        best = np.full(count - d, -np.inf)
        for k in range(POOL_BARS):
            # the window that starts k bars before i
            first = np.arange(count - d) - k
            valid = (first >= 0) & (first < len(window))
            best[valid] = np.maximum(best[valid], window[first[valid]])
        left = np.nonzero((best >= limit) & (lengths[:-d] == lengths[d:]))[0]
        if len(left):
            pairs.append((d, left))
    return bounds, lengths, pairs


def _beat_pairs(repeats):
    """Every pair of beats in the same place of two bars that repeat each other, both ways, as two index arrays."""
    bounds, lengths, pairs = repeats
    ours, theirs = [], []
    for d, left in pairs:
        for offset in range(int(lengths.max())):
            inside = left[lengths[left] > offset]
            if not len(inside):
                break
            a, b = bounds[inside] + offset, bounds[inside + d] + offset
            ours += [a, b]
            theirs += [b, a]
    if not ours:
        return None
    return np.concatenate(ours), np.concatenate(theirs)


def _pool_repeats(weights: list[list[float]], beats) -> list[list[float]]:
    """Bars that are played again share what is heard in them (_repeats), so a passage that comes back is read
    alike each time and a passing note in one playing does not decide its chord: each beat adds, at POOL_WEIGHT
    of its own weight, the mean of the same beat in its bar's repeats."""
    repeats = _repeats(weights, beats)
    found = None if repeats is None else _beat_pairs(repeats)
    if found is None:
        return weights
    ours, theirs = found
    w = np.asarray(weights, dtype=float).reshape(-1, 12)
    energies = w.sum(axis=1)
    shares = w / np.where(energies > 0, energies, 1.0)[:, None]
    added = np.zeros_like(w)
    np.add.at(added, ours, shares[theirs])
    mates = np.bincount(ours, minlength=len(w))
    paired = mates > 0
    result = w.copy()
    result[paired] += POOL_WEIGHT * energies[paired, None] * added[paired] / mates[paired, None]
    return result.tolist()


def _vote(path: list[int | None], weights, beats, states) -> list[int | None]:
    """Each beat of a bar played again takes the chord that most of its playings have there, its own counting
    VOTE_OWN votes and winning a tie: once the chords are read, a repeat read otherwise in one playing (a bar of
    Am among playings of C) is read as the others."""
    repeats = _repeats(weights, beats)
    found = None if repeats is None else _beat_pairs(repeats)
    if found is None:
        return path
    ours, theirs = found
    none = len(states)
    states_now = np.array([none if s is None else s for s in path])
    votes = np.zeros((len(path), none + 1), dtype=np.float32)
    np.add.at(votes, (ours, states_now[theirs]), 1.0)
    rows = np.arange(len(path))
    votes[rows, states_now] += VOTE_OWN
    chosen = votes.argmax(axis=1)
    # A tie keeps the beat's own chord
    chosen = np.where(votes[rows, states_now] >= votes[rows, chosen], states_now, chosen)
    return [None if s == none else int(s) for s in chosen]


def _learned(weights, basses, beats) -> "np.ndarray | None":
    """The learned model's log-probabilities of each chord class at each beat (app.chord_model), or None."""
    if not beats or not chord_model.available():
        return None
    x = chord_model.features(np.asarray(weights, dtype=float).reshape(-1, 12),
                             np.array([-1 if b is None else b for b in basses]), np.zeros(len(beats), dtype=bool),
                             np.array([change for _, _, change in beats], dtype=float))
    return chord_model.log_probabilities(x)


def _decode(weights, basses, beats, states, moves=None, learned=None) -> list[int | None]:
    """The state of every beat (None for no chord): the best sequence of chords, paying for each change. With
    learned (_learned), each chord's fit is MODEL_SHARE its log-probability over a uniform one's, times MODEL_SCALE,
    and the rest the templates' fit."""
    if not beats:
        return []
    energies = [sum(w) for w in weights]
    sounding = [e for e in energies if e > 0]
    usual = statistics.median(sounding) if sounding else 1.0
    none = len(states)
    fits = _emissions(weights, basses, states)
    if learned is not None and len(learned) == len(fits):
        classes = np.array([root * chord_model.QUALITIES + quality for root, quality, _, _ in states])
        fits = (1 - MODEL_SHARE) * fits + MODEL_SHARE * MODEL_SCALE * (learned[:, classes] + math.log(chord_model.NONE + 1))
    fits = fits.tolist()
    score = [0.0] * (none + 1)
    back: list[bytes] = []
    best_index = [0] * len(beats)
    qualities = len(CHORDS)
    root_best: list[list[int] | None] = [None] * len(beats)
    for t, (weight, bass) in enumerate(zip(weights, basses)):
        energy = energies[t]
        if t:
            best = max(range(none + 1), key=score.__getitem__)
            best_index[t] = best
            change = beats[t][2]
            if moves is not None and moves[t]:
                leads = t + 1 < len(beats) and beats[t + 1][2] == CHANGE_BAR
                change = min(change, CHANGE_BASS_LEAD if leads else CHANGE_BASS)
            if energy <= 0:
                # Nothing is struck in a silence: the change belongs to the beat that sounds again.
                change = max(change, CHANGE_SILENT)
            leave = score[best] - change
            # Another quality on the same root (Csus4 C) is less of a change than another chord.
            roots = [max(range(r * qualities, (r + 1) * qualities), key=score.__getitem__) for r in range(12)]
            root_best[t] = roots
            # A walking bass under one chord is no new chord: the bass's discount is for a change of root only.
            turn = beats[t][2] * SAME_ROOT_CHANGE
            came = bytearray(none + 1)
            for s in range(none + 1):
                if leave > score[s]:
                    score[s] = leave
                    came[s] = 1
            for s in range(none):
                origin = roots[s // qualities]
                if score[origin] - turn > score[s]:
                    score[s] = score[origin] - turn
                    came[s] = 2
            back.append(bytes(came))
        if energy <= 0:
            for s in range(none):
                score[s] -= QUIET
            continue
        scale = min(1.0, energy / (usual * QUIET)) if usual else 1.0
        for s, fit in enumerate(fits[t]):
            score[s] += fit * scale
        score[none] -= scale
    path: list[int | None] = [0] * len(beats)
    state = max(range(none + 1), key=score.__getitem__)
    for t in range(len(beats) - 1, -1, -1):
        path[t] = None if state == none else state
        if t and back[t - 1][state] == 1:
            state = best_index[t]
        elif t and back[t - 1][state] == 2:
            state = root_best[t][state // qualities]
    return path


def _fill_gaps(path: list[int | None], beats_limit: int) -> list[int | None]:
    """A short silence inside the music keeps the chord before it, as a chord sheet writes it: a rest or a
    breath is no "no chord". A gap of beats_limit beats or more, and silence before the first chord, stay."""
    filled = list(path)
    t = 0
    while t < len(filled):
        if filled[t] is not None or t == 0:
            t += 1
            continue
        end = t
        while end < len(filled) and filled[end] is None:
            end += 1
        if end < len(filled) and end - t < beats_limit and filled[t - 1] is not None:
            filled[t:end] = [filled[t - 1]] * (end - t)
        t = end
    return filled


def _slash(path, basses, start: int, end: int, root: int) -> int | None:
    """The chord's own bass over beats start to end, when one other note is its bass most of the time."""
    counts: dict[int, int] = {}
    for t in range(start, end):
        if basses[t] is not None:
            counts[basses[t]] = counts.get(basses[t], 0) + 1
    if not counts:
        return None
    bass, count = max(counts.items(), key=lambda item: (item[1], -item[0]))
    return bass if bass != root and count >= SLASH_SHARE * (end - start) else None


# --- tempo and meter ------------------------------------------------------------------------------------------------


def _metered(onsets: list[int], step: float, tempos) -> bool:
    """Whether the bars mean something: the file has a tempo map, or its onsets follow its sixteenth-note grid
    (a notation program's file, or one played to a click), measured as how concentrated their phase is."""
    if len({tick for tick, _ in tempos}) >= MIN_TEMPO_MAP:
        return True
    if not onsets:
        return False
    x = y = 0.0
    for tick in onsets:
        angle = 2 * math.pi * (tick / step % 1)
        x += math.cos(angle)
        y += math.sin(angle)
    concentration = math.hypot(x, y) / len(onsets)
    return concentration >= METERED_GRID + 1 / math.sqrt(len(onsets))


def _tempo(tempos, ticks_per_beat: int, end_tick: int) -> dict | None:
    """The tempo in BPM: the median beat's, and the 10th and 90th percentiles of its beats, weighed by beats."""
    changes = sorted({tick: tempo for tick, tempo in sorted(tempos)}.items())
    if not changes or changes[0][0] > 0:
        changes = [(0, 500_000)] + changes
    spans = []
    for (tick, tempo), following in zip(changes, [t for t, _ in changes[1:]] + [max(end_tick, changes[-1][0])]):
        beats = (following - tick) / ticks_per_beat
        if beats > 0 and tempo > 0:
            spans.append((60_000_000 / tempo, beats))
    if not spans:
        return None
    spans.sort()
    total = sum(beats for _, beats in spans)

    def percentile(share: float) -> float:
        seen = 0.0
        for bpm, beats in spans:
            seen += beats
            if seen >= share * total:
                return bpm
        return spans[-1][0]

    median, low, high = percentile(0.5), percentile(0.1), percentile(0.9)
    return {"bpm": round(median), "min": round(low), "max": round(high),
            "steady": (high - low) <= STEADY_SPREAD * median}


def _meter(measures) -> list[int] | None:
    counts: dict[tuple[int, int], int] = {}
    meter = (4, 4)
    for measure in measures:
        meter = measure.time or meter
        counts[meter] = counts.get(meter, 0) + 1
    return list(max(counts.items(), key=lambda item: item[1])[0]) if counts else None


# --- sections -------------------------------------------------------------------------------------------------------


def _bar_labels(path, beats, measures, states) -> list[tuple]:
    """Each bar's simple chord of every beat, to compare bars by."""
    labels: list[list] = [[] for _ in measures]
    starts = [m.start for m in measures]
    for t, (start, _, _) in enumerate(beats):
        index = bisect.bisect_right(starts, start) - 1
        state = path[t]
        labels[index].append(None if state is None else (states[state][0], CHORDS[states[state][1]][3]))
    return [tuple(bar) for bar in labels]


def _similarity(a: list[tuple], b: list[tuple]) -> float:
    beats_a = [label for bar in a for label in bar]
    beats_b = [label for bar in b for label in bar]
    longest = max(len(beats_a), len(beats_b))
    if not longest:
        return 1.0
    return sum(1 for x, y in zip(beats_a, beats_b) if x == y and x is not None) / longest


def _group_phrases(phrases: list[list[tuple]]) -> tuple[list[int | None], int]:
    """A group for each phrase, the first phrase of each group its example; and how many phrases repeat."""
    examples: list[list[tuple]] = []
    sizes: list[int] = []
    groups: list[int | None] = []
    for phrase in phrases:
        if all(label is None for bar in phrase for label in bar):
            groups.append(None)
            continue
        found = None
        best = SAME_PHRASE
        for index, example in enumerate(examples):
            similarity = _similarity(phrase, example)
            if similarity >= best:
                found, best = index, similarity
        if found is None and len(examples) < MAX_GROUPS:
            examples.append(phrase)
            sizes.append(0)
            found = len(examples) - 1
        if found is not None:
            sizes[found] += 1
        groups.append(found)
    return groups, sum(size for size in sizes if size > 1)


def _merge_runs(symbols: list) -> tuple[list, dict]:
    """Runs of symbols that repeat, each made one symbol, longest and most repeated first: AA B AA B -> X X."""
    rules: dict = {}
    for _ in range(MAX_MERGES):
        best = None
        for n in range(MAX_NGRAM, 1, -1):
            counts: dict[tuple, list[int]] = {}
            for i in range(len(symbols) - n + 1):
                run = tuple(symbols[i:i + n])
                # Runs of phrases only, never of runs: a verse and the chorus after it stay two sections.
                if not all(isinstance(symbol, int) for symbol in run):
                    continue
                places = counts.setdefault(run, [])
                if not places or places[-1] + n <= i:
                    places.append(i)
            for run, places in counts.items():
                gain = n * (len(places) - 1)
                if len(places) > 1 and (best is None or gain > best[0]):
                    best = (gain, run, places)
        if best is None:
            break
        _, run, places = best
        symbol = ("run", len(rules))
        rules[symbol] = run
        merged, i, at = [], 0, set(places)
        while i < len(symbols):
            if i in at:
                merged.append(symbol)
                i += len(run)
            else:
                merged.append(symbols[i])
                i += 1
        symbols = merged
    return symbols, rules


def _length(symbol, rules) -> int:
    return sum(_length(part, rules) for part in rules[symbol]) if symbol in rules else 1


def _sections(labels: list[tuple], metered: bool) -> list[dict]:
    """Sections of the bars: (start bar, end bar, group, name), names guessed."""
    if not metered or not labels:
        return []
    bars = len(labels)
    best = None
    for offset in range(min(PHRASE_BARS, bars)):
        phrases = [labels[i:i + PHRASE_BARS] for i in range(offset, bars, PHRASE_BARS)]
        groups, repeated = _group_phrases(phrases)
        if best is None or repeated > best[0]:
            best = (repeated, offset, groups)
    _, offset, groups = best
    # A phrase in no group (silence) is its own symbol, never part of a run.
    symbols = [group if group is not None else None for group in groups]
    merged, rules = _merge_runs(symbols)
    spans = []
    if offset:
        spans.append([0, offset, ("lead",)])
    position = offset
    for symbol in merged:
        length = min(_length(symbol, rules) * PHRASE_BARS, bars - position)
        if length <= 0:
            break
        key = symbol if symbol is not None else ("silence", position)
        # Consecutive same sections stay apart (a chorus sung twice), but silence joins what it follows.
        if symbol is None and spans:
            spans[-1][1] += length
        else:
            spans.append([position, position + length, key])
        position += length
    return _merge_short(_name(spans), bars)


def _name(spans: list[list]) -> list[dict]:
    """Names for the sections: the most repeated that returns latest is the chorus, the repeated one before it the
    verse, one that comes once between them the bridge, and what starts or ends the song alone its intro or outro."""
    keys = [span[2] for span in spans]
    count: dict = {}
    for key in keys:
        count[key] = count.get(key, 0) + 1
    repeated = [key for key in dict.fromkeys(keys) if count[key] > 1]
    last_place = {key: i for i, key in enumerate(keys)}
    first_place = {key: keys.index(key) for key in count}
    length = {key: span[1] - span[0] for span in spans for key in [span[2]]}
    chorus = max(repeated, key=lambda key: (count[key], last_place[key], length[key]), default=None)
    verse = None
    if chorus is not None:
        before = [key for key in repeated if key != chorus and first_place[key] < first_place[chorus]]
        verse = max(before, key=lambda key: (length[key] * count[key], -first_place[key]), default=None)
    names: dict = {}
    if chorus is not None:
        names[chorus] = "chorus"
    if verse is not None:
        names[verse] = "verse"
    # What always comes just before the chorus, short, and not the verse: the pre-chorus.
    for key in repeated:
        if key in names:
            continue
        follows = [keys[i + 1] if i + 1 < len(keys) else None for i, k in enumerate(keys) if k == key]
        if chorus is not None and all(f == chorus for f in follows) and length[key] <= 2 * PHRASE_BARS:
            names[key] = "pre_chorus"
    first_chorus = first_place.get(chorus, len(keys))
    # The bridge: after the first chorus, before the end, and only in one place (once, or repeated back to back).
    in_one_place = {key for key in count if last_place[key] - first_place[key] == count[key] - 1}
    middle = [i for i, key in enumerate(keys) if key in in_one_place and key not in names
              and first_chorus < first_place[key] and last_place[key] < len(keys) - 1]
    bridge = max((keys[i] for i in middle), key=lambda key: (length[key] * count[key], -first_place[key]), default=None)
    sections = []
    numbers: dict[str, int] = {}
    group_index: dict = {}
    for i, (start, end, key) in enumerate(spans):
        if key in names:
            name = names[key]
        elif i == 0 and count[key] == 1 and len(spans) > 1:
            name = "intro"
        elif i == len(spans) - 1 and count[key] == 1 and len(spans) > 1:
            name = "outro"
        elif bridge is not None and key == bridge:
            name = "bridge"
        elif end - start <= SHORT_INTERLUDE:
            name = "interlude"
        else:
            # Most of a song is its verses and choruses: a longer part is a verse, or once only after the first
            # chorus, a bridge.
            name = "verse" if i < first_chorus or count[key] > 1 else "bridge"
        group = group_index.setdefault(key, len(group_index))
        numbers[name] = numbers.get(name, 0) + 1
        section = {"name": name, "number": numbers[name], "group": group, "start": start, "end": end}
        first = next(j for j, other in enumerate(spans) if other[2] == key)
        if first != i:
            section["repeat_of"] = first
        sections.append(section)
    return _fold(sections)


def _merge_short(sections: list[dict], bars: int) -> list[dict]:
    """Fewer, longer sections, as a chord sheet has: a section shorter than MIN_SECTION_BARS (but the song's own
    intro or outro) joins the neighbour it is most like, the one of its name, else the shorter; then neighbours of
    one name are one section (repeats of one group stay apart, folded as times). Renumbered as _fold does."""
    if not MIN_SECTION_BARS:
        return sections
    parts = [dict(section, end=section["end"]) for section in sections]
    for part in parts:
        part.pop("times", None)
    # Unfolded: a section played twice is two parts of its group.
    expanded = []
    for section in sections:
        times = section.get("times", 1)
        step = (section["end"] - section["start"]) // times
        for k in range(times):
            end = section["end"] if k == times - 1 else section["start"] + (k + 1) * step
            expanded.append({"name": section["name"], "group": section["group"], "start": section["start"] + k * step,
                             "end": end, **({"key": section["key"]} if "key" in section else {})})
    parts = expanded
    changed = True
    while changed and len(parts) > 1:
        changed = False
        for i, part in enumerate(parts):
            length = part["end"] - part["start"]
            own = (i == 0 and part["name"] == "intro") or (i == len(parts) - 1 and part["name"] == "outro")
            if length >= MIN_SECTION_BARS or own:
                continue
            neighbours = [j for j in (i - 1, i + 1) if 0 <= j < len(parts)]
            j = min(neighbours, key=lambda j: (parts[j]["name"] != part["name"],
                                                parts[j]["end"] - parts[j]["start"], j))
            keep, lose = (parts[j], part) if parts[j]["end"] - parts[j]["start"] >= length else (part, parts[j])
            keep["start"], keep["end"] = min(keep["start"], lose["start"]), max(keep["end"], lose["end"])
            parts.remove(lose)
            changed = True
            break
    merged: list[dict] = []
    for part in parts:
        previous = merged[-1] if merged else None
        if previous is not None and previous["name"] == part["name"] and previous["group"] != part["group"]:
            previous["end"] = part["end"]
        else:
            merged.append(part)
    return _fold(merged)


def _fold(sections: list[dict]) -> list[dict]:
    """Sections of the same group back to back as one, played times times ("bridge x2", not bridge 1 and bridge 2);
    then numbered by name, a name that comes once not numbered, and repeat_of the first of the group."""
    folded: list[dict] = []
    for section in sections:
        previous = folded[-1] if folded else None
        if previous is not None and previous["group"] == section["group"] and previous["end"] == section["start"]:
            previous["end"] = section["end"]
            previous["times"] = previous.get("times", 1) + 1
        else:
            folded.append({k: v for k, v in section.items() if k not in ("repeat_of", "number")})
    return _number(folded)


def _number(sections: list[dict]) -> list[dict]:
    """Sections numbered by name (one that comes once is not), each with repeat_of, the first of its group."""
    for section in sections:
        section.pop("repeat_of", None)
    counts: dict[str, int] = {}
    for section in sections:
        counts[section["name"]] = counts.get(section["name"], 0) + 1
    numbers: dict[str, int] = {}
    first: dict[int, int] = {}
    for index, section in enumerate(sections):
        numbers[section["name"]] = numbers.get(section["name"], 0) + 1
        section["number"] = numbers[section["name"]] if counts[section["name"]] > 1 else 0
        if section["group"] in first:
            section["repeat_of"] = first[section["group"]]
        else:
            first[section["group"]] = index
    return sections


def _neutral(sections: list[dict]) -> list[dict]:
    """Sections from chords alone, their parts named `section` but the intro, outro, and interludes: without words,
    a verse and a chorus are often the same chords, and a wrong name misleads more than none. Numbered by their
    music, the same number for the same chords (Section 1, Section 2, Section 1), none when all are alike."""
    order: dict[int, int] = {}
    for section in sections:
        if section["name"] not in GAP_NAMES:
            order.setdefault(section["group"], len(order) + 1)
    for section in sections:
        if section["name"] not in GAP_NAMES:
            section["name"] = "section"
            section["number"] = order[section["group"]] if len(order) > 1 else 0
    return sections


def _silent(line: list) -> bool:
    return isinstance(line[2], tuple) and line[2][:1] == ("silence",)


def _by_changes(tokens: list) -> tuple[list[list[int]], list[dict]]:
    """Lines and sections of a chart without bars, from its chord changes alone (tokens, None for no chord): a
    pattern of up to MAX_NGRAM chords that repeats is a line (D F#m7 G A), chords between patterns are packed in
    lines of LINE_CHORDS, and lines that repeat together are a section. Lines as [first change, end change]."""
    ids: dict = {}
    symbols = [None if token is None else ids.setdefault(token, len(ids)) for token in tokens]
    merged, rules = _merge_runs(symbols)
    lines: list[list] = []      # [start, end, key]
    loose: list[int] = []
    position = 0

    def flush() -> None:
        while loose:
            part = loose[:LINE_CHORDS]
            del loose[:LINE_CHORDS]
            lines.append([part[0], part[-1] + 1, tuple(symbols[i] for i in part)])

    for symbol in merged:
        length = _length(symbol, rules)
        if symbol is None:
            flush()
            # No chord joins the line before it, as silence joins its section.
            if lines and lines[-1][1] == position:
                lines[-1][1] += length
            else:
                lines.append([position, position + length, ("silence", position)])
        elif symbol in rules:
            flush()
            lines.append([position, position + length, symbol])
        else:
            loose.append(position)
        position += length
    flush()
    lines.sort()
    # Short neighbours joined up to LINE_CHORDS chords (D F#m + G A is one line, as a chord sheet writes it); a line
    # of no chord stays apart.
    joined: list[list] = []
    for line in lines:
        previous = joined[-1] if joined else None
        if (previous is not None and not _silent(previous) and not _silent(line)
                and line[1] - previous[0] <= LINE_CHORDS):
            previous[1], previous[2] = line[1], ("joined", previous[2], line[2])
        else:
            joined.append(line)
    lines = joined
    # Each line read as a bar is read with chords: phrases of lines, grouped and named the same way.
    labels = [tuple(symbols[start:end]) for start, end, _ in lines]
    spans = [[lines[section["start"]][0], lines[section["end"] - 1][1], section]
             for section in _sections(labels, True)]
    for number, span in enumerate(spans, 1):
        section = span[2]
        section["start"], section["end"] = span[0], span[1]
        # Without bars the phrases are uneven, and guessed names mislead: every section is a neutral one, numbered,
        # its group still telling which repeat (the user names them).
        section["name"] = "section"
        section["number"] = number if len(spans) > 1 else 0
    return [[start, end] for start, end, _ in lines], [section for _, _, section in spans]


# --- sections from lyrics -------------------------------------------------------------------------------------------


def _line(item) -> tuple[float, float, str] | None:
    """A lyric line as (start, end, text), or None when its start means nothing."""
    if not isinstance(item, (tuple, list)) or len(item) != 3:
        return None
    start, end, text = item
    if not all(isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t) for t in (start, end)):
        return None
    return float(start), float(end), text if isinstance(text, str) else ""


def _words(text: str) -> list[str]:
    return WORD.findall(text[:MAX_LYRIC_CHARS].lower())[:MAX_LYRIC_CHARS // 2]


def _bar_words(measures, lyrics, seconds_at) -> tuple[list[dict[str, float]], set[int]] | None:
    """The words sung in each bar: each lyric line from the bar nearest its start to the bar nearest its end, its
    words spread evenly over them; and the bars lines start at. None when the lyrics have no words in the
    music."""
    times = [measure.seconds for measure in measures]
    end = seconds_at(measures[-1].start + measures[-1].length)
    bars: list[dict[str, float]] = [{} for _ in measures]
    starts: set[int] = set()
    for item in lyrics[:MAX_LYRIC_LINES]:
        line = _line(item)
        if line is None or not 0 <= line[0] < end:
            continue
        words = _words(line[2])
        if not words:
            continue
        first = _nearest(times, line[0])
        last = max(first + 1, _nearest(times + [end], min(max(line[1], line[0]), end)))
        span = min(last, len(measures)) - first
        for k, word in enumerate(words):
            bar = bars[first + min(span - 1, k * span // len(words))]
            bar[word] = bar.get(word, 0.0) + 1.0
        starts.add(first)
    return (bars, starts) if starts else None


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    dot = sum(value * b.get(word, 0.0) for word, value in a.items())
    norm = math.sqrt(sum(v * v for v in a.values()) * sum(v * v for v in b.values()))
    return dot / norm if norm else 0.0


def _period(ids: list) -> int:
    """The shortest k whose repeats make ids (A B A B: 2), len(ids) if none."""
    for k in range(1, len(ids)):
        if len(ids) % k == 0 and all(ids[i] == ids[i - k] for i in range(k, len(ids))):
            return k
    return len(ids)


def _sung_blocks(words: list[dict[str, float]]) -> list[list]:
    """Runs of sung and of instrumental bars as [start, end, sung]: gaps shorter than GAP_BARS are inside a sung
    run, and a run of fewer than MIN_SUNG_WORDS words (a caption's "[Music]" heard as a word) is not sung."""
    bars = len(words)
    count = [sum(bar.values()) for bar in words]
    merged: list[list] = []      # [start, end, sung]
    is_sung = [c > 0 for c in count]
    for _ in range(2):
        blocks: list[list] = []
        for bar in range(bars):
            if blocks and blocks[-1][2] == is_sung[bar]:
                blocks[-1][1] = bar + 1
            else:
                blocks.append([bar, bar + 1, is_sung[bar]])
        merged = []
        for block in blocks:
            if merged and not block[2] and block[1] - block[0] < GAP_BARS and block[1] < bars:
                merged[-1][1] = block[1]
            elif merged and merged[-1][2] == block[2]:
                merged[-1][1] = block[1]
            else:
                merged.append(list(block))
        is_sung = [False] * bars
        for start, end, block_sung in merged:
            if block_sung and sum(count[start:end]) >= MIN_SUNG_WORDS:
                is_sung[start:end] = [True] * (end - start)
    return merged


def _refrains(measures, lyrics, seconds_at) -> list[tuple[int, int]]:
    """The bars (start, end) of each run of REFRAIN_LINES or more lines that open with the same words, as a chorus
    does whose lines differ only in how they end."""
    times = [measure.seconds for measure in measures]
    end = seconds_at(measures[-1].start + measures[-1].length)
    lines = []
    for item in lyrics[:MAX_LYRIC_LINES]:
        line = _line(item)
        words = _words(line[2]) if line is not None and 0 <= line[0] < end else []
        if words:
            lines.append((line[0], line[1], tuple(words[:REFRAIN_WORDS])))
    lines.sort()
    found = []
    i = 0
    while i < len(lines):
        j = i + 1
        while j < len(lines) and lines[j][2] == lines[i][2]:
            j += 1
        if j - i >= REFRAIN_LINES and len(lines[i][2]) == REFRAIN_WORDS:
            start = _nearest(times, lines[i][0])
            stop = _nearest(times + [end], min(max(lines[j - 1][1], lines[j - 1][0]), end))
            found.append((start, max(start + 1, stop)))
        i = j
    return found


def _refrain_sections(words: list[dict[str, float]], refrains: list[tuple[int, int]]) -> list[dict] | None:
    """Sections where no words come back but lines open alike (_refrains): those are the chorus, other sung parts
    verses, and bars without words the intro, outro, or an interlude. None without a refrain of a section's
    length."""
    refrains = [(start, end) for start, end in refrains if end - start >= MIN_SECTION_BARS]
    if not refrains:
        return None
    parts: list[list] = []      # [start, end, name]
    blocks = _sung_blocks(words)
    first_sung = next((start for start, _, sung in blocks if sung), len(words))
    for start, end, sung in blocks:
        if not sung:
            parts.append([start, end, "intro" if start < first_sung else "outro" if end == len(words) else "interlude"])
            continue
        cuts = sorted({start, end, *(bar for refrain in refrains for bar in refrain if start < bar < end)})
        pieces: list[list] = []
        for a, b in zip(cuts, cuts[1:]):
            name = "chorus" if any(r_start <= a and b <= r_end for r_start, r_end in refrains) else "verse"
            # A bar or two of other words at a chorus's edge belong to what is beside them.
            if pieces and (pieces[-1][2] == name or b - a < MIN_SECTION_BARS):
                pieces[-1][1] = b
            elif pieces and pieces[-1][1] - pieces[-1][0] < MIN_SECTION_BARS:
                pieces[-1][1:] = [b, name]
            else:
                pieces.append([a, b, name])
        parts.extend(pieces)
    return _number([{"name": name, "group": group, "start": start, "end": end}
                    for group, (start, end, name) in enumerate(parts)])


def _name_sung(sections: list[dict], words: list[dict[str, float]]) -> list[dict]:
    """The chords' own sections (_sections), where the lyrics are known but none come back (a short clip, a song
    of verses): no sung part is an intro, outro, or interlude, and no other section is without words. A section is
    cut where the singing starts or stops; its sung part keeps its name, or is a verse, and its instrumental one is
    the intro, outro, or an interlude."""
    blocks = _sung_blocks(words)
    if not any(sung for _, _, sung in blocks):
        return sections
    first_sung = next(start for start, _, sung in blocks if sung)
    parts: list[dict] = []
    groups = max((section["group"] for section in sections), default=-1) + 1
    for section in sections:
        pieces = [[max(start, section["start"]), min(end, section["end"]), sung] for start, end, sung in blocks
                  if start < section["end"] and end > section["start"]]
        # A bar or so on the other side of the cut is a pickup or a held last word, no part of its own.
        joined: list[list] = []
        for piece in pieces:
            if joined and (piece[2] == joined[-1][2] or piece[1] - piece[0] < MIN_LINE_BARS):
                joined[-1][1] = piece[1]
            elif joined and joined[-1][1] - joined[-1][0] < MIN_LINE_BARS:
                joined[-1][1:] = piece[1:]
            else:
                joined.append(piece)
        for start, end, sung in joined:
            name = section["name"]
            if not sung:
                # Everything before the first words is the intro.
                name = "intro" if start < first_sung else "outro" if end == len(words) else "interlude"
            elif name in ("intro", "outro", "interlude"):
                name = "verse"
            if len(joined) == 1 and name == section["name"]:
                parts.append(section)
            else:
                parts.append({"name": name, "group": groups, "start": start, "end": end})
                groups += 1
    # Within one run of singing, a phrase the chords call a bridge between two choruses is the chorus's own, and a
    # sung part too short for a section is the end of the one before it.
    run_at = {start: number for number, (start, _, sung) in enumerate(blocks) if sung}
    run_starts = [start for start, _, _ in blocks]

    def run(part: dict) -> int | None:
        return run_at.get(run_starts[bisect.bisect_right(run_starts, part["start"]) - 1])

    merged: list[dict] = []
    for i, part in enumerate(parts):
        previous = merged[-1] if merged else None
        together = previous is not None and run(part) is not None and run(part) == run(previous)
        length = part["end"] - part["start"]
        inner_bridge = (together and part["name"] == "bridge" and length <= PHRASE_BARS and previous["name"] == "chorus"
                        and i + 1 < len(parts) and parts[i + 1]["name"] == "chorus" and run(parts[i + 1]) == run(part))
        if inner_bridge or (together and length < MIN_SECTION_BARS and "times" not in previous
                            and part["name"] == "verse"):
            # No longer the same as the part it repeated.
            previous["end"], previous["group"] = part["end"], groups
            groups += 1
            previous.pop("times", None)
            continue
        if (previous is not None and previous["name"] == part["name"] and previous["group"] != part["group"]
                and "times" not in previous and "times" not in part):
            previous["end"] = part["end"]
        else:
            merged.append(dict(part))
    return _number(merged)


def _lyric_sections(labels: list[tuple], words: list[dict[str, float]], line_starts: set[int]) -> list[dict] | None:
    """Sections from where words are sung and which words come back, as a chord sheet's sections start with a
    sung line. Bars with words, between instrumental gaps of GAP_BARS or more, are sung blocks, cut at the bars
    lyric lines start (within MIN_LINE_BARS, one). A line whose words come back after other words or an instrumental gap is the chorus; after the second chorus, words repeated
    back to back only (a vamp), or new words on chords no verse had, are the bridge; other new words are a verse. Lines of one kind side by side are a section, cut in the repeats they are made of (chorus
    sung twice). Bars without words are the intro, outro, or an interlude. None when no words come back: the
    chords alone decide then. Bounded by MAX_UNITS lines; quadratic in them."""
    bars = len(labels)
    merged = _sung_blocks(words)
    # Units: sung blocks cut at their lines, instrumental ones in phrases.
    units: list[list] = []       # [start, end, sung, block]
    for number, (start, end, sung) in enumerate(merged):
        if sung:
            cuts = [start]
            for bar in sorted(b for b in line_starts if start < b < end):
                if bar - cuts[-1] >= MIN_LINE_BARS and end - bar >= MIN_LINE_BARS:
                    cuts.append(bar)
        else:
            cuts = list(range(start, end, PHRASE_BARS))
            if len(cuts) > 1 and end - cuts[-1] < 2:
                cuts.pop()
        units.extend([a, b, sung, number] for a, b in zip(cuts, cuts[1:] + [end]))
    if len(units) > MAX_UNITS:
        return None

    def window(unit, end: int) -> dict[str, float]:
        bag: dict[str, float] = {}
        for bar in range(unit[0], end):
            for word, value in words[bar].items():
                bag[word] = bag.get(word, 0.0) + value
        return bag

    # A line's words with those sung just after it (WINDOW_BARS from its start: captions split lines anywhere),
    # and its own.
    bags = [window(unit, max(unit[1], min(unit[0] + WINDOW_BARS, merged[unit[3]][1]))) if unit[2] else {}
            for unit in units]
    own = [window(unit, unit[1]) if unit[2] else {} for unit in units]
    sung_units = [i for i, unit in enumerate(units) if unit[2]]
    matches = {i: {j for j in sung_units if j != i and abs(units[j][0] - units[i][0]) >= MIN_LINE_BARS
                   and _cosine(bags[i], bags[j]) >= SAME_WORDS}
               for i in sung_units}
    # Text groups for the repeats (chorus twice): lines whose words are nearly the same.
    text_of: dict[int, int] = {}
    for i in sung_units:
        text_of[i] = next((j for j in text_of if text_of[j] == j and _cosine(own[i], own[j]) >= SAME_LINE), i)
    # Words that come back after new words or an instrumental gap; a vamp's lines all come back, side by side.
    apart = [not unit[2] or not matches.get(i) for i, unit in enumerate(units)]
    before = [0] * (len(units) + 1)
    for i, flag in enumerate(apart):
        before[i + 1] = before[i] + flag
    elsewhere = {i: any(before[max(i, j)] - before[min(i, j) + 1] > 0 for j in matches[i]) for i in sung_units}
    choruses = [i for i in sung_units if elsewhere[i]]
    if not choruses:
        return None
    first_chorus = choruses[0]
    # The bridge comes after the second chorus: the words after the first are the second verse.
    bridge_from = next((i for i in choruses if i > first_chorus and any(k not in choruses for k in range(first_chorus, i))),
                       len(units))
    verse_phrases = [labels[units[i][0]:units[i][0] + PHRASE_BARS] for i in sung_units
                     if i < first_chorus and not matches[i]]
    kinds: list[str | None] = []
    for i, unit in enumerate(units):
        if not unit[2]:
            kinds.append(None)
        elif elsewhere[i]:
            kinds.append("chorus")
        elif i > bridge_from and (matches[i] or not any(
                _similarity(labels[unit[0]:unit[0] + PHRASE_BARS], phrase) >= SAME_PHRASE for phrase in verse_phrases)):
            kinds.append("bridge")
        else:
            kinds.append("verse")
    # A line that matches only by the words after it leads into the chorus: it belongs to what it ends.
    for i in range(1, len(units) - 1):
        if (kinds[i] == "chorus" and kinds[i - 1] in ("verse", "bridge") and kinds[i + 1] == "chorus"
                and units[i - 1][3] == units[i][3] == units[i + 1][3]
                and all(_cosine(own[i], own[j]) < SAME_OWN for j in matches[i] if kinds[j] == "chorus")):
            kinds[i] = kinds[i - 1]
    chord_of, _ = _group_phrases([labels[a:a + PHRASE_BARS] for a, _, _, _ in units])
    spans: list[tuple] = []      # (start, end, name, group key)
    i = 0
    while i < len(units):
        j = i + 1
        while j < len(units) and kinds[j] == kinds[i] and units[j][3] == units[i][3]:
            j += 1
        kind = kinds[i]
        if kind is None:
            start, end = units[i][0], units[j - 1][1]
            name = "intro" if start == 0 else "outro" if end == bars else "interlude"
            ids = [chord_of[k] for k in range(i, j)]
        else:
            name = kind
            ids = [text_of[k] if kind != "verse" else chord_of[k] for k in range(i, j)]
        step = _period(ids)
        for k in range(i, j, step):
            key = (name, tuple(ids[:step])) if kind is None else (name,) if kind != "verse" else (name, ids[0])
            spans.append((units[k][0], units[min(k + step, j) - 1][1], name, key))
        i = j
    groups: dict = {}
    sections = [{"name": name, "group": groups.setdefault(key, len(groups)), "start": start, "end": end}
                for start, end, name, key in spans]
    return _fold(sections)


# --- lines of lyrics ------------------------------------------------------------------------------------------------


def _nearest(times: list[float], second: float) -> int:
    """The index of the time in times (ascending) nearest to second."""
    index = bisect.bisect_left(times, second)
    if index == len(times) or (index and second - times[index - 1] <= times[index] - second):
        index -= 1
    return index


def _usable_starts(lyrics, end_seconds: float) -> list[tuple[float, int]]:
    """The lyric lines' starts as (seconds, line index), in time order, only those within the music, and no more
    than MAX_LYRIC_LINES."""
    starts = []
    for index, item in enumerate(lyrics[:MAX_LYRIC_LINES]):
        line = _line(item)
        if line is not None and 0 <= line[0] < end_seconds:
            starts.append((line[0], index))
    starts.sort()
    return starts


def _cut(edges: list[int], count: int, lyrics_at: dict[int, list[int]], longest: int, piece: int):
    """Lines from edges (their starts) up to count: each with the lyric lines that start in it, and a line
    longer than longest, past its lyrics, cut in pieces of piece."""
    lines, line_lyrics = [], []
    edges = sorted({edge for edge in edges if 0 <= edge < count})
    for start, end in zip(edges, edges[1:] + [count]):
        first = True
        while start < end:
            stop = end if end - start <= longest else start + piece
            lines.append([start, stop])
            line_lyrics.append(lyrics_at.get(start, []) if first else [])
            first = False
            start = stop
    return lines, line_lyrics


def _bar_lines(measures, sections: list[dict], lyrics, seconds_at) -> tuple[list[list[int]], list[list[int]]]:
    """Lines of bars that follow the lyrics: a line starts at the bar nearest each lyric line's start (a pickup
    before the bar belongs to it, as a chord sheet writes it), and at each section; lines without words are cut
    in phrases. Each line with the indices of the lyric lines it holds."""
    times = [measure.seconds for measure in measures]
    last = measures[-1]
    lyrics_at: dict[int, list[int]] = {}
    kept = -MIN_LINE_BARS
    for second, index in _usable_starts(lyrics, seconds_at(last.start + last.length)):
        bar = _nearest(times, second)
        # A lyric line sung within MIN_LINE_BARS of the one before joins it (captions split lines anywhere).
        if bar - kept >= MIN_LINE_BARS:
            kept = bar
        lyrics_at.setdefault(kept, []).append(index)
    edges = [0, *lyrics_at, *(section["start"] for section in sections)]
    return _cut(edges, len(measures), lyrics_at, 2 * PHRASE_BARS, PHRASE_BARS)


def _change_lines(changes: list[dict], sections: list[dict], beats, lyrics, seconds_at):
    """The same without bars, in chord changes: a lyric line starting within a chord splits it in two changes of
    the same chord, the line starting with the second (a chord sheet writes the chord again on a new line).
    Changes, sections (renumbered to the new changes), lines, and each line's lyric lines."""
    if not changes:
        return changes, sections, [], []
    beat_starts = [start for start, _, _ in beats]
    beat_times = [seconds_at(start) for start in beat_starts]
    end_seconds = seconds_at(beats[-1][1])
    change_starts = [change["start"] for change in changes]
    splits: dict[int, list[int]] = {}      # grid position -> lyric line indices
    kept = None
    for second, index in _usable_starts(lyrics, end_seconds):
        beat = _nearest(beat_times, second)
        if kept is not None and beat - kept[0] < MIN_LINE_BEATS:
            splits[kept[1]].append(index)
            continue
        position = beat_starts[beat]
        # A change within a beat of the line's start is where it starts.
        at = bisect.bisect_right(change_starts, position) - 1
        nearby = [c for c in (at, at + 1) if 0 <= c < len(changes)
                  and abs(change_starts[c] - position) <= beats[0][1] - beats[0][0]]
        if nearby:
            position = change_starts[min(nearby, key=lambda c: abs(change_starts[c] - position))]
        position = max(position, change_starts[0])
        splits.setdefault(position, []).append(index)
        kept = (beat, position)
    new_changes, old_to_new = [], []
    lyrics_at: dict[int, list[int]] = {}
    for old, change in enumerate(changes):
        following = change_starts[old + 1] if old + 1 < len(changes) else beats[-1][1]
        old_to_new.append(len(new_changes))
        new_changes.append(change)
        if change["start"] in splits:
            lyrics_at[len(new_changes) - 1] = splits[change["start"]]
        inner = sorted(position for position in splits if change["start"] < position < following)
        for position in inner:
            lyrics_at[len(new_changes)] = splits[position]
            new_changes.append({**change, "start": position, "seconds": seconds_at(position)})
    old_to_new.append(len(new_changes))
    new_sections = [{**section, "start": old_to_new[section["start"]], "end": old_to_new[section["end"]]}
                    for section in sections]
    edges = [0, *lyrics_at, *(section["start"] for section in new_sections)]
    lines, line_lyrics = _cut(edges, len(new_changes), lyrics_at, 2 * LINE_CHORDS, LINE_CHORDS)
    return new_changes, new_sections, lines, line_lyrics


# --- the chart ------------------------------------------------------------------------------------------------------


class TooLong(Exception):
    """More beats than MAX_BEATS: no chart."""


def chart(notes, onsets: list[int], step: float, measures, tempos, ticks_per_beat: int, divisions: int,
          fifths: int, mode: str, midi_key: bool, seconds_at, lyrics=None) -> dict:
    """The chord chart of notes (with .pitch, .start, .end in grid steps of step ticks), whose onsets in ticks
    are onsets, on measures (.start, .length, .time, .seconds), in the key (fifths, mode), which the file itself
    gave when midi_key; seconds_at gives a grid step's time. With lyrics, the song's lyric lines as
    (start, end, text) in seconds, the chart's lines follow them, and its sections where they are sung."""
    metered = _metered(onsets, step, tempos)
    beats = _beats(measures, divisions, metered)
    if len(beats) > MAX_BEATS:
        raise TooLong()
    weights, basses, moves = _profiles(notes, beats)
    states = _states(fifths, mode)
    heard = _pool_repeats(weights, beats) if metered else weights
    learned = _learned(weights, basses, beats) if metered else None
    decoded = _decode(heard, basses, beats, states, moves, learned)
    path = _vote(decoded, heard, beats, states) if metered else decoded
    # Where the vote changed a beat's chord, its bass belongs to the chord it replaced (C over the bass of the Am
    # it was): it says nothing about the new chord's own bass.
    basses = [bass if new == old else None for bass, new, old in zip(basses, path, decoded)]
    path = _fill_gaps(_qualities(path, heard, beats, states, learned), GAP_BEATS)

    tonic = tonic_of(fifths, mode)
    totals = [0.0] * 12
    for w in weights:
        for pc in range(12):
            totals[pc] += w[pc]
    key = _key_json(tonic, mode)
    if not midi_key:
        scores = key_scores(totals)
        relative = ((tonic + 9) % 12, "minor") if mode == "major" else ((tonic + 3) % 12, "major")
        if scores[(tonic, mode)] - scores[relative] < RELATIVE_MARGIN:
            key["relative"] = _key_json(*relative)

    labels = _bar_labels(path, beats, measures, states)
    sung = _bar_words(measures, lyrics, seconds_at) if lyrics and metered and measures else None
    sections = _lyric_sections(labels, *sung) if sung is not None else None
    if not sections:
        sections = _refrain_sections(sung[0], _refrains(measures, lyrics, seconds_at)) if sung is not None else None
    if not sections:
        sections = _sections(labels, metered)
        if sung is not None:
            sections = _name_sung(sections, sung[0])
        elif metered:
            sections = _neutral(sections)
    measure_starts = [m.start for m in measures]
    # A section whose own key is clearly another: its chords are spelled in it.
    spellings: list[tuple[int, int, Spelling]] = []
    if not midi_key:
        beat_starts = [start for start, _, _ in beats]
        for section in sections:
            if section["end"] - section["start"] < KEY_CHANGE_BARS:
                continue
            first = bisect.bisect_left(beat_starts, measures[section["start"]].start)
            last = bisect.bisect_left(beat_starts, measures[section["end"] - 1].start + measures[section["end"] - 1].length)
            local = [0.0] * 12
            for w in weights[first:last]:
                for pc in range(12):
                    local[pc] += w[pc]
            scores = key_scores(local)
            own = max(scores, key=lambda k: (scores[k], k[1] == "major", -k[0]))
            if own != (tonic, mode) and scores[own] - scores[(tonic, mode)] >= KEY_CHANGE_MARGIN:
                section["key"] = _key_json(*own)
                spellings.append((first, last, Spelling(fifths_of(*own), own[1])))
    song_spelling = Spelling(fifths, mode)

    firsts = [first for first, _, _ in spellings]

    def spelling_at(t: int) -> Spelling:
        index = bisect.bisect_right(firsts, t) - 1
        if index >= 0 and t < spellings[index][1]:
            return spellings[index][2]
        return song_spelling

    table: list[dict] = []
    index_of: dict[tuple, int] = {}
    changes = []
    t = 0
    while t < len(path):
        end = t + 1
        while end < len(path) and path[end] == path[t]:
            end += 1
        state = path[t]
        chord = None
        if state is not None:
            root, quality, _, _ = states[state]
            bass = _slash(path, basses, t, end, root)
            spelling = spelling_at(t)
            entry = (spelling.name(root), quality, None if bass is None else spelling.name(bass))
            if entry not in index_of:
                code, _, _, simple = CHORDS[quality]
                item = {"root": entry[0], "root_pc": root, "quality": code, "simple": simple}
                if bass is not None:
                    item["bass"], item["bass_pc"] = entry[2], bass
                index_of[entry] = len(table)
                table.append(item)
            chord = index_of[entry]
        start = beats[t][0]
        changes.append({"measure": bisect.bisect_right(measure_starts, start) - 1, "start": start,
                        "seconds": seconds_at(start), "chord": chord})
        t = end

    lines = line_lyrics = None
    if not metered:
        # No bars to follow: lines and sections of the changes themselves, so the chart is still read in phrases.
        tokens = [None if c["chord"] is None else (table[c["chord"]]["root_pc"], table[c["chord"]]["simple"])
                  for c in changes]
        lines, sections = _by_changes(tokens)
        if lyrics:
            changes, sections, lyric_lines, lyric_indices = _change_lines(changes, sections, beats, lyrics,
                                                                          seconds_at)
            if any(lyric_indices):
                lines, line_lyrics = lyric_lines, lyric_indices
    elif lyrics and measures:
        bar_lines, lyric_indices = _bar_lines(measures, sections, lyrics, seconds_at)
        if any(lyric_indices):
            lines, line_lyrics = bar_lines, lyric_indices

    end_tick = max((note.end for note in notes), default=0) * step
    return {
        "metered": metered,
        "key": key,
        "tempo": _tempo(tempos, ticks_per_beat, round(end_tick)) if metered else None,
        "meter": _meter(measures) if metered else None,
        "chords": table,
        "changes": changes,
        "sections": sections,
        # What sections count: bars, or (not metered) chord changes, which lines group.
        "section_unit": "bars" if metered else "changes",
        # Lines: bars (metered) or chord changes, [first, end), as a chord sheet's lines; with lyrics, the lyric
        # lines each holds.
        **({"lines": lines} if lines is not None else {}),
        **({"line_lyrics": line_lyrics} if line_lyrics is not None else {}),
    }
