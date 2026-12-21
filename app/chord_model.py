"""A small learned model of which chord each beat holds, for app.chords.

A two-layer bidirectional GRU over the song's beats: each beat's pitch-class shares, its bass, whether a new bass is
struck, its place in the bar, and how loud it is, to a log-probability for each chord (root x the qualities of
chords.CHORDS) and for no chord. Trained (scripts/train_chord_model.py) on POP909 (MIT-licensed piano arrangements of
909 pop songs, with beat and chord labels) and on this project's own evaluation songs, transposed to every key.

Runs in numpy only, a beat at a time: linear in the beats, memory of a few floats per beat and chord. The weights
are a file beside this module, checked by their SHA-256 when loaded; without it (or a wrong one) the chords are
chosen as before, by templates alone."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

WEIGHTS = Path(__file__).with_name("chord_model.npz")
WEIGHTS_SHA256 = "3c4e8cb2f2941e3d620f27755e94e130eefd4ccd67816a92acc0cd2b4e710171"
QUALITIES = 10                      # len(chords.CHORDS)
NONE = 12 * QUALITIES               # the class of no chord
FEATURES = 31
PLACES = (0.5, 1.0, 2.0)            # chords.CHANGE_BAR, CHANGE_HALF, CHANGE_BEAT
# Log-probabilities are rounded to this many decimals, so tiny differences between CPUs' arithmetic cannot change
# a chart.
DECIMALS = 3

_weights: dict[str, np.ndarray] | None = None
_loaded = False


def features(raw: np.ndarray, bass: np.ndarray, moves: np.ndarray, change: np.ndarray, shift: int = 0) -> np.ndarray:
    """(beats, FEATURES): pitch-class shares, bass one-hot (12 and none), struck bass (unused: 0), place in the bar
    one-hot (bar, half, beat, other), loudness against the song's median. shift transposes (for training)."""
    n = len(raw)
    raw = np.roll(np.asarray(raw, dtype=np.float64).reshape(n, 12), shift, axis=1)
    total = raw.sum(axis=1, keepdims=True)
    share = np.where(total > 0, raw / np.where(total > 0, total, 1.0), 0.0)
    sounding = total[:, 0] > 0
    level = np.log1p(total[:, 0] / (np.median(total[sounding, 0]) if sounding.any() else 1.0))
    basses = np.zeros((n, 13))
    basses[np.arange(n), np.where(bass >= 0, (bass + shift) % 12, 12)] = 1.0
    place = np.zeros((n, 4))
    for k, value in enumerate(PLACES):
        place[np.isclose(change, value), k] = 1.0
    place[place.sum(axis=1) == 0, 3] = 1.0
    struck = np.zeros((n, 1))       # trained without it: the evaluation songs did not record it
    return np.concatenate([share, basses, struck, place, level[:, None]], axis=1).astype(np.float32)


def _load() -> dict[str, np.ndarray] | None:
    global _weights, _loaded
    if _loaded:
        return _weights
    _loaded = True
    try:
        data = WEIGHTS.read_bytes()
        if WEIGHTS_SHA256 and hashlib.sha256(data).hexdigest() != WEIGHTS_SHA256:
            log.warning("chord model %s has another digest than expected: not used", WEIGHTS.name)
            return None
        import io
        with np.load(io.BytesIO(data), allow_pickle=False) as archive:
            _weights = {name: archive[name] for name in archive.files}
    except (OSError, ValueError, KeyError) as error:
        log.warning("chord model not loaded: %s", error)
        _weights = None
    return _weights


def available() -> bool:
    return _load() is not None


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-x))


def _direction(w: dict[str, np.ndarray], x: np.ndarray, layer: int, reverse: bool) -> np.ndarray:
    suffix = f"_l{layer}" + ("_reverse" if reverse else "")
    w_ih, w_hh = w["gru__weight_ih" + suffix], w["gru__weight_hh" + suffix]
    b_ih, b_hh = w["gru__bias_ih" + suffix], w["gru__bias_hh" + suffix]
    size = w_hh.shape[1]
    gates_in = x @ w_ih.T + b_ih
    h = np.zeros(size, dtype=np.float32)
    out = np.empty((len(x), size), dtype=np.float32)
    for t in (range(len(x) - 1, -1, -1) if reverse else range(len(x))):
        g = w_hh @ h + b_hh
        r = _sigmoid(gates_in[t, :size] + g[:size])
        z = _sigmoid(gates_in[t, size:2 * size] + g[size:2 * size])
        candidate = np.tanh(gates_in[t, 2 * size:] + r * g[2 * size:])
        h = (1.0 - z) * candidate + z * h
        out[t] = h
    return out


def log_probabilities(x: np.ndarray) -> np.ndarray | None:
    """(beats, NONE + 1) log-probabilities of each chord class at each beat, or None without the model."""
    w = _load()
    if w is None:
        return None
    if not len(x):
        return np.zeros((0, NONE + 1))
    h = np.maximum(0.0, x @ w["inp__weight"].T + w["inp__bias"])
    for layer in range(2):
        h = np.concatenate([_direction(w, h, layer, False), _direction(w, h, layer, True)], axis=1)
    z = (h @ w["out__weight"].T + w["out__bias"]).astype(np.float64)
    z -= z.max(axis=1, keepdims=True)
    return np.round(z - np.log(np.exp(z).sum(axis=1, keepdims=True)), DECIMALS)
