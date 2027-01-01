import pytest

# Needs the worker dependencies (requirements.worker.txt).
torch = pytest.importorskip("torch")
library = pytest.importorskip("transkun.CRF.NeuralSemiCRFInterval")
semicrf = pytest.importorskip("app.transcription.semicrf")


def scores(frames, pitches, seed, shift=0.0, whole=False):
    generator = torch.Generator().manual_seed(seed)
    score = torch.randn(frames, frames, pitches, generator=generator) * 3 + shift
    noise = torch.randn(max(frames - 1, 0), pitches, generator=generator)
    return (score.round(), noise.round()) if whole else (score, noise)


@pytest.mark.parametrize("frames", [2, 3, 50, 200])
@pytest.mark.parametrize("shift", [-6.0, 0.0, 2.0])
@pytest.mark.parametrize("whole", [False, True])  # whole numbers: many ties
def test_the_same_notes_as_the_library(frames, shift, whole):
    score, noise = scores(frames, 12, seed=frames, shift=shift, whole=whole)
    starts = [(index * 7) % frames for index in range(12)]

    assert semicrf.decode_backward(score, noise) == library.viterbiBackward(score, noise, None)
    assert semicrf.decode_backward(score, noise, starts) == library.viterbiBackward(score, noise, starts)


@pytest.mark.skipif(not torch.cuda.is_available(), reason="needs a GPU")
def test_the_same_notes_as_the_library_on_the_gpu():
    score, noise = (part.cuda() for part in scores(691, 90, seed=1, shift=-4.0))

    assert semicrf.decode_backward(score, noise) == library.viterbiBackward(score, noise, None)


def test_a_single_frame():
    score = torch.tensor([[[1.0, -1.0]]])

    assert semicrf.decode_backward(score, torch.zeros(0, 2)) == [[(0, 0)], []]


def test_the_models_decode_with_it_and_keep_the_library_for_forward():
    semicrf.install()
    score, noise = scores(40, 5, seed=3)
    crf = library.NeuralSemiCRFInterval(score, noise)

    assert library.NeuralSemiCRFInterval.decode is semicrf._decode
    assert crf.decode(forcedStartPos=[0] * 5, forward=False) == library.viterbiBackward(score, noise, [0] * 5)
    assert crf.decode(forward=True) == library.viterbi(score, noise, None)
