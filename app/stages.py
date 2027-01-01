"""How long each stage of a job took, for one log line at its end.

Only the names below and seconds are kept, in memory: no address, title, or
user, and nothing a crash or a power cut could leave half-written. A stage
outside a job, or in another thread, is not measured.
"""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

Stage = Literal["download", "convert", "model", "tempo", "levels", "store"]

_current = threading.local()


class StageTimes:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.seconds: dict[str, float] = {}

    def summary(self) -> str:
        """Such as `12.1 s: download 3.0, model 7.5, other 1.6`."""
        total = time.monotonic() - self.started
        parts = [f"{name} {seconds:.1f}" for name, seconds in self.seconds.items()]
        parts.append(f"other {max(total - sum(self.seconds.values()), 0.0):.1f}")
        return f"{total:.1f} s: {', '.join(parts)}"


def start() -> StageTimes:
    """Collect the stages this thread runs from now on, until stop."""
    times = _current.times = StageTimes()
    return times


def stop() -> None:
    """The thread's next job starts with nothing of this one."""
    _current.times = None


@contextmanager
def stage(name: Stage) -> Iterator[None]:
    """Add the block's time to the job's stage, also when it fails. Stages
    are not put inside each other: their sum is part of the total."""
    times: StageTimes | None = getattr(_current, "times", None)
    started = time.monotonic()
    try:
        yield
    finally:
        if times is not None:
            times.seconds[name] = times.seconds.get(name, 0.0) + time.monotonic() - started
