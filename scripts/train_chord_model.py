"""Train app/chord_model.npz, the learned chord model of app.chords. Needs PyTorch (CPU is enough), not in the
server's images; run it in a venv of its own.

    python scripts/train_chord_model.py pop909 POP909_DIR pop.npz            # POP909's songs as the chart sees them
    python scripts/train_chord_model.py pop909 POP909_DIR pop-noisy.npz --noise
    python scripts/train_chord_model.py songs SHEETS RESULTS songs.npz       # chord_eval's songs, labels from their sheets
    python scripts/train_chord_model.py train app/chord_model.npz pop.npz pop-noisy.npz songs.npz --songs-weight 5
    python scripts/train_chord_model.py train model.npz ... --without-fold K  # four-fold test: then chord_eval score

POP909 (github.com/music-x-lab/POP909-Dataset, MIT): each song's MIDI goes through sheet_music.generate, and the beats
app.chords decodes get POP909's chord at their middle. --noise drops, moves, and adds notes as transcriptions do.
SHEETS, RESULTS: as for chord_eval score; each beat gets its aligned sheet chord, none off the sheet.
train: a 2-layer bidirectional GRU (app.chord_model), songs transposed at random every epoch; the songs' beats
without a sheet chord are left out of the loss. Set WEIGHTS_SHA256 in app/chord_model.py to the new file's digest."""

from __future__ import annotations

import argparse
import bisect
import io
import json
import os
import random
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import chord_model  # noqa: E402

NAMES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
QMAP = {"maj": "", "min": "m", "7": "7", "maj7": "maj7", "min7": "m7", "sus4": "sus4", "sus2": "sus2", "dim": "dim",
        "maj6": "", "min6": "m", "hdim7": "dim", "sus4(b7)": "sus4", "dim7": "dim", "minmaj7": "m", "aug": "",
        "maj(9)": "add9", "min(9)": "madd9", "9": "7", "min9": "m7", "maj9": "maj7"}
SONG_OFFSET = 10000      # the songs' ids, apart from POP909's


def _capture():
    """Patches app.chords to keep the beats, raw weights, and basses of the chart being made."""
    from app import chords
    captured: dict = {}
    profiles, decode = chords._profiles, chords._decode

    def spy_profiles(notes, beats):
        out = profiles(notes, beats)
        captured["raw"], captured["bass"] = out[0], out[1]
        return out

    def spy_decode(weights, basses, beats, states, moves=None, learned=None):
        captured["beats"] = list(beats)
        return decode(weights, basses, beats, states, moves, learned)
    chords._profiles, chords._decode = spy_profiles, spy_decode
    return captured


def _parse_chord(text: str):
    if text == "N" or ":" not in text:
        return None
    root, rest = text.split(":", 1)
    if root[0] not in NAMES:
        return None
    pc = NAMES[root[0]] + sum(1 if c == "#" else -1 if c == "b" else 0 for c in root[1:])
    quality = QMAP.get(rest.split("/")[0])
    return None if quality is None else (pc % 12, quality)


def _noisy(data: bytes, seed: int) -> bytes:
    import mido
    rnd = random.Random(seed)
    mid = mido.MidiFile(file=io.BytesIO(data))
    out = mido.MidiFile(ticks_per_beat=mid.ticks_per_beat)
    for track in mid.tracks:
        timed, now = [], 0
        for msg in track:
            now += msg.time
            if msg.type == "note_on" and msg.velocity > 0:
                if rnd.random() < 0.08:
                    continue
                at = max(0, now + int(rnd.gauss(0, mid.ticks_per_beat * 0.03)))
                timed.append((at, msg))
                if rnd.random() < 0.04:
                    ghost = msg.copy(note=min(127, max(0, msg.note + rnd.choice((12, -12, 7)))))
                    timed += [(at, ghost), (at + mid.ticks_per_beat // 4, ghost.copy(velocity=0))]
            else:
                timed.append((now, msg))
        timed.sort(key=lambda item: item[0])
        new, last = mido.MidiTrack(), 0
        for at, msg in timed:
            new.append(msg.copy(time=at - last))
            last = at
        out.tracks.append(new)
    buffer = io.BytesIO()
    out.save(file=buffer)
    return buffer.getvalue()


def _pop909_song(job):
    folder, noise = job
    import mido
    from app import chords, sheet_music
    captured = _capture()
    qualities = [code for code, *_ in chords.CHORDS]
    song = folder.name
    data = (folder / f"{song}.mid").read_bytes()
    if noise:
        data = _noisy(data, int(song))
    try:
        score = sheet_music.generate(data)
    except Exception:
        return None
    if not score.chart or not score.chart.get("metered") or "beats" not in captured:
        return None
    mid = mido.MidiFile(file=io.BytesIO(data))
    tempos, now = [], 0
    for msg in mido.merge_tracks(mid.tracks):
        now += msg.time
        if msg.type == "set_tempo":
            tempos.append((now, msg.tempo))
    tempos = tempos or [(0, 500000)]
    scale = mid.ticks_per_beat / sheet_music.DIVISIONS

    def seconds(tick: float) -> float:
        total, last, tempo = 0.0, 0, 500000
        for at, value in tempos:
            if at > tick:
                break
            total += (at - last) * tempo / mid.ticks_per_beat / 1e6
            last, tempo = at, value
        return total + (tick - last) * tempo / mid.ticks_per_beat / 1e6
    spans = []
    for line in (folder / "chord_midi.txt").read_text().splitlines():
        parts = line.split()
        if len(parts) >= 3:
            spans.append((float(parts[0]), float(parts[1]), _parse_chord(parts[2])))
    starts = [span[0] for span in spans]
    beats = captured["beats"]
    root, quality = np.full(len(beats), -1), np.full(len(beats), -1)
    for t, (start, end, _) in enumerate(beats):
        middle = seconds((start + end) / 2 * scale)
        i = bisect.bisect_right(starts, middle) - 1
        if 0 <= i and spans[i][0] <= middle < spans[i][1] and spans[i][2]:
            root[t], quality[t] = spans[i][2][0], qualities.index(spans[i][2][1])
    return {"song": int(song), "raw": np.asarray(captured["raw"], dtype=np.float32),
            "bass": np.array([-1 if b is None else b for b in captured["bass"]]),
            "change": np.array([b[2] for b in beats], dtype=np.float32), "root": root, "qual": quality}


def _save(path: str, rows: list[dict]) -> None:
    keys = ("raw", "bass", "change", "root", "qual")
    out = {key: np.concatenate([row[key] for row in rows]) for key in keys}
    out["song"] = np.concatenate([np.full(len(row["root"]), row["song"]) for row in rows])
    np.savez_compressed(path, **out)
    print(len(rows), "songs,", len(out["root"]), "beats,", f"{(out['root'] >= 0).mean():.2f} labelled")


def command_pop909(args) -> None:
    folders = sorted(p for p in Path(args.folder).iterdir() if p.is_dir() and p.name.isdigit())
    with ProcessPoolExecutor(args.processes) as pool:
        rows = [r for r in pool.map(_pop909_song, [(f, args.noise) for f in folders], chunksize=4) if r]
    _save(args.out, rows)


def command_songs(args) -> None:
    from app import chords, sheet_music
    from scripts import chord_eval as ce
    captured = _capture()
    qualities = [code for code, *_ in chords.CHORDS]
    rows = []
    for index, song in enumerate(json.loads(Path(args.sheets).read_text(encoding="utf-8"))):
        folder = Path(args.results) / song["id"]
        lyric_lines = ce._lyric_lines(folder)
        for number, name in enumerate(("piano-raw", "ensemble-full")):
            path = folder / f"{name}.mid"
            if not path.is_file():
                continue
            captured.clear()
            score = sheet_music.generate(path.read_bytes(), lyrics=lyric_lines or None)
            if not score.chart or not score.chart.get("metered") or "beats" not in captured:
                continue
            labels, beat_starts, _ = ce.chart_beats(score)
            alignment = ce.align(labels, song, sung=ce.chart_sung(score, beat_starts, lyric_lines))
            slots = ce.sheet_slots(song)[0]
            root, quality = np.full(len(labels), -1), np.full(len(labels), -1)
            for t, frame in enumerate(alignment["path"]):
                if frame < len(alignment["frames"]) and slots[alignment["frames"][frame]] is not None:
                    chord = slots[alignment["frames"][frame]]
                    root[alignment["first"] + t] = (chord["root"] + alignment["shift"]) % 12
                    quality[alignment["first"] + t] = qualities.index(chord["quality"])
            # The fixture's index, so --without-fold K leaves out the songs chord_eval holds out as fold K.
            rows.append({"song": SONG_OFFSET + index * 2 + number, "raw": np.asarray(captured["raw"], dtype=np.float32),
                         "bass": np.array([-1 if b is None else b for b in captured["bass"]]),
                         "change": np.array([b[2] for b in captured["beats"]], dtype=np.float32),
                         "root": root, "qual": quality})
            print(song["id"], name, flush=True)
    _save(args.out, rows)


def command_train(args) -> None:
    import torch
    from torch import nn
    torch.manual_seed(args.seed)
    random.seed(args.seed)
    torch.set_num_threads(args.threads)
    songs = []
    for path in args.data:
        data = np.load(path)
        for song in np.unique(data["song"]):
            mask = data["song"] == song
            own = song >= SONG_OFFSET
            if own and args.without_fold is not None and ((song - SONG_OFFSET) // 2) % 4 == args.without_fold:
                continue
            item = (int(song), data["raw"][mask], data["bass"][mask], data["change"][mask], data["root"][mask], data["qual"][mask])
            songs += [item] * (args.songs_weight if own else 1)
    pop = sorted({s[0] for s in songs if s[0] < SONG_OFFSET})
    held = set(pop[::10])

    class Model(nn.Module):
        def __init__(self):
            super().__init__()
            self.inp = nn.Linear(chord_model.FEATURES, args.hidden)
            self.gru = nn.GRU(args.hidden, args.hidden, num_layers=2, batch_first=True, bidirectional=True)
            self.out = nn.Linear(2 * args.hidden, chord_model.NONE + 1)

        def forward(self, x):
            h, _ = self.gru(torch.relu(self.inp(x)))
            return self.out(h)

    def example(song, shift):
        number, raw, bass, change, root, quality = song
        x = chord_model.features(raw, bass, np.zeros(len(raw), dtype=bool), change, shift)
        y = np.where(root >= 0, ((root + shift) % 12) * chord_model.QUALITIES + np.maximum(quality, 0), chord_model.NONE)
        if number >= SONG_OFFSET:
            y = np.where(root >= 0, y, -100)     # off the sheet: unknown, not "no chord"
        return x, y
    model = Model().to(args.device)
    optimizer = torch.optim.Adam(model.parameters(), lr=2e-3)
    loss_of = nn.CrossEntropyLoss()
    train = [s for s in songs if s[0] not in held]
    for epoch in range(args.epochs):
        model.train()
        pieces = []
        for song in train:
            x, y = example(song, random.randrange(12))
            pieces += [(x[k:k + 128], y[k:k + 128]) for k in range(0, len(x), 128)]
        random.shuffle(pieces)
        total = 0.0
        for b in range(0, len(pieces), 32):
            batch = pieces[b:b + 32]
            length = max(len(x) for x, _ in batch)
            xs = np.zeros((len(batch), length, chord_model.FEATURES), np.float32)
            ys = np.full((len(batch), length), -100)
            for j, (x, y) in enumerate(batch):
                xs[j, :len(x)], ys[j, :len(y)] = x, y
            loss = loss_of(model(torch.from_numpy(xs).to(args.device)).reshape(-1, chord_model.NONE + 1),
                           torch.from_numpy(ys).to(args.device).reshape(-1))
            optimizer.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            total += loss.item()
        print(f"epoch {epoch}: loss {total / max(1, len(pieces) / 32):.3f}", flush=True)
    state = {key.replace(".", "__"): value.detach().cpu().numpy() for key, value in model.state_dict().items()}
    np.savez(args.out, **state)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    pop = commands.add_parser("pop909")
    pop.add_argument("folder")
    pop.add_argument("out")
    pop.add_argument("--noise", action="store_true")
    pop.add_argument("--processes", type=int, default=os.cpu_count() or 4)
    own = commands.add_parser("songs")
    own.add_argument("sheets")
    own.add_argument("results")
    own.add_argument("out")
    train = commands.add_parser("train")
    train.add_argument("out")
    train.add_argument("data", nargs="+")
    train.add_argument("--hidden", type=int, default=64)
    train.add_argument("--epochs", type=int, default=20)
    train.add_argument("--songs-weight", type=int, default=5)
    train.add_argument("--without-fold", type=int)
    train.add_argument("--threads", type=int, default=4)
    train.add_argument("--device", default="cpu", help="cpu or cuda")
    train.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    {"pop909": command_pop909, "songs": command_songs, "train": command_train}[args.command](args)


if __name__ == "__main__":
    main()
