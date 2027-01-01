import threading

import pytest

from app import stages


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(stages.time, "monotonic", lambda: now[0])
    yield now
    stages.stop()


def test_the_line_adds_up_repeated_stages_and_the_rest(clock):
    times = stages.start()
    for _ in range(2):
        with stages.stage("download"):
            clock[0] += 1.5
    with stages.stage("model"):
        clock[0] += 5
    clock[0] += 0.5

    assert times.summary() == "8.5 s: download 3.0, model 5.0, other 0.5"


def test_a_failing_stage_is_measured_and_its_error_goes_on(clock):
    times = stages.start()
    with pytest.raises(ValueError):
        with stages.stage("convert"):
            clock[0] += 2
            raise ValueError("broken")

    assert times.seconds == {"convert": 2.0}


def test_nothing_is_measured_outside_a_job_or_in_another_thread(clock):
    with stages.stage("model"):
        clock[0] += 1
    times = stages.start()

    def other():
        with stages.stage("model"):
            pass

    thread = threading.Thread(target=other)
    thread.start()
    thread.join()
    stages.stop()
    with stages.stage("store"):
        clock[0] += 1

    assert times.seconds == {}
