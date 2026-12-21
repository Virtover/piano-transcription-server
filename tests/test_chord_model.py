import hashlib

import numpy as np
import pytest

from app import chord_model, chords


@pytest.fixture
def fresh(monkeypatch):
    """chord_model as if not loaded yet."""
    monkeypatch.setattr(chord_model, "_loaded", False)
    monkeypatch.setattr(chord_model, "_weights", None)


def beats_of(tones_per_beat, bass=None):
    raw = np.zeros((len(tones_per_beat), 12))
    for t, tones in enumerate(tones_per_beat):
        raw[t, list(tones)] = 1.0
    basses = np.array([-1 if bass is None else bass[t] for t in range(len(tones_per_beat))])
    change = np.array([chords.CHANGE_BAR if t % 4 == 0 else chords.CHANGE_BEAT for t in range(len(tones_per_beat))])
    return chord_model.features(raw, basses, np.zeros(len(raw), dtype=bool), change)


def test_the_weights_are_the_ones_tested():
    assert hashlib.sha256(chord_model.WEIGHTS.read_bytes()).hexdigest() == chord_model.WEIGHTS_SHA256
    assert chord_model.available()


def test_clear_triads_are_read_as_themselves_in_every_key():
    for root in range(12):
        major = [((root + i) % 12 for i in (0, 4, 7))] * 8
        minor = [((root + i) % 12 for i in (0, 3, 7))] * 8
        for tones, quality in ((major, ""), (minor, "m")):
            x = beats_of([tuple(t) for t in tones], bass=[root] * 8)
            best = chord_model.log_probabilities(x).argmax(axis=1)
            expected = root * chord_model.QUALITIES + [code for code, *_ in chords.CHORDS].index(quality)
            assert (best == expected).mean() >= 0.75


def test_probabilities_are_normal_and_silence_has_no_chord():
    x = beats_of([()] * 8 + [(0, 4, 7)] * 8)
    lp = chord_model.log_probabilities(x)
    assert lp.shape == (16, chord_model.NONE + 1)
    assert np.allclose(np.exp(lp).sum(axis=1), 1.0, atol=0.02)
    assert chord_model.log_probabilities(np.zeros((0, chord_model.FEATURES), np.float32)).shape == (0, chord_model.NONE + 1)


def test_without_its_weights_the_chords_come_from_the_templates(fresh, monkeypatch, tmp_path):
    missing = tmp_path / "none.npz"
    monkeypatch.setattr(chord_model, "WEIGHTS", missing)
    assert chord_model.log_probabilities(beats_of([(0, 4, 7)])) is None and not chord_model.available()


def test_a_file_with_another_digest_is_not_used(fresh, monkeypatch, tmp_path):
    other = tmp_path / "other.npz"
    other.write_bytes(chord_model.WEIGHTS.read_bytes() + b"\0")
    monkeypatch.setattr(chord_model, "WEIGHTS", other)
    assert not chord_model.available()
