"""Transkun's decoding of notes from its scores, without its slow last step.

Transkun finds the best path of non-overlapping notes for each pitch with a
Viterbi pass, then follows it back by reading one number at a time from a
tensor, tens of thousands of times for each 16-second segment: about as long
as its network takes on a GPU. Here the pass is the library's own, operation
for operation, and the path is followed in plain lists. The notes are the same
(tests/test_semicrf.py compares them with the library's).
"""

import torch

from transkun.CRF import NeuralSemiCRFInterval


@torch.jit.script
def _best_choices(score: torch.Tensor, noise_score: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    """The pass of transkun's viterbiBackward. For each frame but the last,
    from the last to the first, and each pitch: -1 to skip to the next frame,
    or how many frames after the next one the best note from here ends. And
    for each pitch and frame, whether a note of that one frame is there."""
    frames = score.shape[0]
    best = torch.zeros(frames, score.shape[2], device=score.device)
    choices = []
    by_start = score.transpose(0, 1).contiguous()
    best[frames - 1] = score[frames - 1, frames - 1, :] * (score[frames - 1, frames - 1, :] > 0)
    for i in range(1, frames):
        options = torch.cat(
            [
                best[frames - i:frames - i + 1, :] + noise_score[frames - i - 1, :],
                best[frames - i:, :] + by_start[frames - i - 1, frames - i:, :],
            ],
            dim=0,
        )
        value, choice = options.max(dim=0)
        choices.append(choice - 1)
        single = score[frames - i - 1, frames - i - 1, :]
        best[frames - i - 1] = value + single * (single > 0)
    if len(choices) == 0:
        stacked = torch.zeros(0, score.shape[2], dtype=torch.long, device=score.device)
    else:
        stacked = torch.stack(choices, dim=0)
    return stacked, torch.diagonal(score, dim1=0, dim2=1) > 0


def follow(choices: list[list[int]], singles: list[list[bool]], starts: list[int]) -> list[list[tuple[int, int]]]:
    """The notes of each pitch, as (first frame, last frame), from the frame
    in starts on. choices holds a list per pitch, from the first frame to the
    last but one."""
    paths = []
    for choice, single, frame in zip(choices, singles, starts, strict=True):
        last = len(choice)
        path = []
        while frame < last:
            if single[frame]:
                path.append((frame, frame))
            ahead = choice[frame]
            if ahead < 0:
                frame += 1
            else:
                end = frame + ahead + 1
                path.append((frame, end))
                frame = end
        if single[last]:
            path.append((last, last))
        paths.append(path)
    return paths


def decode_backward(
    score: torch.Tensor, noise_score: torch.Tensor, starts: list[int] | None = None,
) -> list[list[tuple[int, int]]]:
    """What transkun's viterbiBackward returns."""
    choices, singles = _best_choices(score, noise_score)
    return follow(
        choices.flip(0).T.tolist(),
        singles.tolist(),
        [0] * score.shape[2] if starts is None else starts,
    )


def _decode(self, forcedStartPos=None, forward=False):
    if forward:
        return _library_decode(self, forcedStartPos=forcedStartPos, forward=True)
    return decode_backward(self.score, self.noiseScore, forcedStartPos)


_library_decode = NeuralSemiCRFInterval.decode


def install() -> None:
    """Make transkun's models decode with this module."""
    NeuralSemiCRFInterval.decode = _decode
