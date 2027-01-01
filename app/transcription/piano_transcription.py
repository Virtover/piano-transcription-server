import gc
import logging
import math
import os
import queue
import threading
import time
from concurrent.futures import Future
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import moduleconf
import numpy as np
import pkg_resources
import pydub
import soxr
import torch
import torch.nn.functional as F

from app.transcription.cancellation import TranscriptionCancelled
from transkun.Data import writeMidi
from transkun.ModelTransformer import (
    makeFrame,
    resolveOverlapping,
)

from app.transcription.batching import (
    fail,
    is_cancelled,
    report_progress,
    resolve,
    run_splitting_on_out_of_memory,
    wait_for,
)
from app.config import settings
from app.stages import stage
from app.transcription.budget import DeviceBudget, StepCancelled, device_budget
from app.transcription.semicrf import install as install_decoder
from app.transcription.tempo import add_tempo_map, preload_tracker
from app.transcription.device import (
    ensemble_fits,
    cpu_batch_size,
    cpu_budget_gib,
    cpu_thread_count,
    cuda_job_capacities,
    launcher_capacities,
    gpu_batch_size,
    gpu_budget_gib,
    usable_memory,
)


logger = logging.getLogger(__name__)

# The same notes as the library's own decoding, sooner.
install_decoder()

# How long a batch size lowered after running out of GPU memory stays lowered.
LOWERED_BATCH_SECONDS = 10 * 60

# How often a waiting batch looks whether the jobs it waits for still come.
ARRIVAL_POLL_SECONDS = 0.05


ProgressCallback = Callable[[float], None]
CancellationCallback = Callable[[], bool]


def configure_cpu_threads() -> None:
    torch.set_num_threads(cpu_thread_count())


@dataclass
class _BatchRequest:
    audio: np.ndarray
    progress_callback: ProgressCallback | None
    cancellation_callback: CancellationCallback | None
    result: Future
    # Highest progress reported, so a retried request never goes backwards.
    reported_progress: float = 0.0


def read_audio(
    path: Path,
) -> tuple[int, np.ndarray]:
    audio = pydub.AudioSegment.from_file(path)

    samples = np.array(
        audio.get_array_of_samples()
    )

    samples = samples.reshape(
        -1,
        audio.channels,
    )

    samples = (
        np.float32(samples)
        / 2**15
    )

    return audio.frame_rate, samples


def load_model(device: str):
    weight_path = pkg_resources.resource_filename(
        "transkun",
        "pretrained/2.0.pt",
    )

    conf_path = pkg_resources.resource_filename(
        "transkun",
        "pretrained/2.0.conf",
    )

    conf_manager = moduleconf.parseFromFile(
        conf_path
    )

    TransKun = conf_manager[
        "Model"
    ].module.TransKun

    conf = conf_manager[
        "Model"
    ].config

    checkpoint = torch.load(
        weight_path,
        map_location=device,
    )

    model = TransKun(
        conf=conf,
    ).to(device)

    if "best_state_dict" in checkpoint:
        model.load_state_dict(
            checkpoint["best_state_dict"],
            strict=False,
        )
    else:
        model.load_state_dict(
            checkpoint["state_dict"],
            strict=False,
        )

    model.eval()

    return model


# Usable GPU index -> the most jobs it holds, from its total VRAM, read once
# before this process loads a model, like the launcher does.
_cuda_capacities: dict[int, int] | None = None
# GPU index -> total VRAM in bytes, for the device budget and the room for jobs.
_cuda_total_memory: dict[int, int] = {}
# The first job and the preload at start select a device at the same time;
# one measures while the other waits, so that no measurement counts a model
# the other has begun to load.
_cuda_capacities_lock = threading.Lock()


def select_device() -> str:
    global _cuda_capacities

    # Decide once which GPUs have capacity, from their total VRAM: how much
    # other programs leave at any moment decides when a job takes a place
    # (app.worker.places), never whether the worker uses the GPU.
    with _cuda_capacities_lock:
        if _cuda_capacities is None:
            # The launcher measured before any process of the worker held
            # a CUDA context; measuring here would count this one's.
            measured = [
                capacity for capacity in launcher_capacities() or []
                if capacity[0] < torch.cuda.device_count()
            ] or cuda_job_capacities() or []
            _cuda_total_memory.update({index: total for index, _, _, total in measured})
            _cuda_capacities = {
                device_index: capacity
                for device_index, capacity, _, _ in measured
                if capacity > 0
            }

    if not _cuda_capacities:
        return "cpu"
    if len(_cuda_capacities) == 1:
        return f"cuda:{next(iter(_cuda_capacities))}"

    # Jobs share a worker process, so choose a device for each job instead of
    # relying on CUDA's default device 0.
    device_index = max(
        _cuda_capacities,
        key=lambda index: torch.cuda.mem_get_info(index)[0],
    )
    return f"cuda:{device_index}"


def gpu_totals() -> dict[int, int]:
    """GPU index -> total VRAM in bytes of the GPUs this worker uses."""
    select_device()
    with _cuda_capacities_lock:
        return {index: _cuda_total_memory[index] for index in _cuda_capacities or {} if index in _cuda_total_memory}


def batch_size_for_device(device: str) -> int:
    """WORKER_BATCH_SIZE resolved for one device: on a GPU, `auto` is the
    most jobs it holds, and a fixed value is lowered to that."""
    if not device.startswith("cuda:"):
        return cpu_batch_size()
    capacity = (_cuda_capacities or {}).get(int(device.split(":", 1)[1]), 1)
    size, warning = gpu_batch_size(capacity)
    if warning:
        logger.warning("%s: %s", device, warning)
    return size


def budget_for_device(device: str) -> DeviceBudget:
    """The memory budget every model step on device shares: on a GPU, its
    total VRAM less its context and the reserves, as the jobs that hold
    places never use more than other programs leave; on the CPU, available
    RAM, one step at a time."""

    def total() -> float:
        if not device.startswith("cuda:"):
            return cpu_budget_gib()
        return gpu_budget_gib(usable_memory(_cuda_total_memory.get(int(device.split(":", 1)[1]), 0)))

    return device_budget(device, total)


def ensemble_offered(device: str) -> bool:
    """Whether ensemble jobs run on device: the feature is on, and on a
    GPU, one ensemble job fits in its budget when no other program uses
    it. The launcher decides the same, from the same measurement, to consume
    the ensemble queue."""
    if not settings.worker.ensemble:
        return False
    if not device.startswith("cuda:"):
        return True
    return ensemble_fits(usable_memory(_cuda_total_memory.get(int(device.split(":", 1)[1]), 0)))


def is_cuda_out_of_memory(error: BaseException) -> bool:
    return isinstance(error, torch.cuda.OutOfMemoryError)


def audio_for_model(model, sample_rate: int, audio: np.ndarray) -> np.ndarray:
    """Resample audio (samples x channels, float32) to the model's rate."""
    if sample_rate != model.fs:
        audio = soxr.resample(audio, sample_rate, model.fs)
    return audio


def write_midi(
    events: list,
    output_path: Path,
    audio: np.ndarray | None = None,
    sample_rate: int | None = None,
    device: str = "cpu",
) -> None:
    """Write the MIDI file atomically, with the tempo map of audio when it
    is given."""
    write_midi_file(lambda path: writeMidi(events).write(str(path)), output_path, audio, sample_rate, device)


def write_midi_file(
    write: Callable[[Path], None],
    output_path: Path,
    audio: np.ndarray | None = None,
    sample_rate: int | None = None,
    device: str = "cpu",
) -> None:
    """Write a MIDI file atomically with write(path), then give it the
    tempo map of audio when it is given: a crash or a full disk leaves no
    partial file at output_path."""
    partial_path = output_path.with_name(f".{output_path.name}.partial")
    try:
        write(partial_path)
        if audio is not None:
            add_tempo_map(partial_path, audio, sample_rate, device)
        with partial_path.open("rb") as file:
            os.fsync(file.fileno())
        os.replace(partial_path, output_path)
        directory_fd = os.open(output_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        partial_path.unlink(missing_ok=True)


def _transcribe_audio_batch(
    model,
    requests: list[_BatchRequest],
    budget: DeviceBudget,
    job_memory_gib: float,
) -> None:
    device = next(model.parameters()).device
    step_in_second = model.segmentHopSizeInSecond
    segment_size_in_second = model.segmentSizeInSecond
    pad_time_begin = segment_size_in_second - step_in_second
    segment_size = math.ceil(segment_size_in_second * model.fs)
    step_size = math.ceil(
        step_in_second * model.fs / model.hopSize
    ) * model.hopSize
    start_frame_idx = math.floor(
        pad_time_begin * model.fs / model.hopSize
    )

    states = []
    for request in requests:
        try:
            # The full audio stays in CPU memory; only the current segment is
            # moved to the device, so VRAM per job does not grow with length.
            x = torch.from_numpy(request.audio)
            x = x.transpose(-1, -2)
            x = F.pad(
                x,
                (
                    math.ceil(pad_time_begin * model.fs),
                    math.ceil(pad_time_begin * model.fs),
                ),
            )
            n_sample = x.shape[-1]
            states.append(
                {
                    "request": request,
                    "x": x,
                    "n_sample": n_sample,
                    "segment_count": math.ceil(n_sample / step_size),
                    "segment_index": 0,
                    "events": defaultdict(list),
                    "start_pos": [
                        start_frame_idx
                    ] * len(model.targetMIDIPitch),
                }
            )
        except Exception as error:
            fail(request, error)

    while states:
        active = []
        frames = []
        forced_start_positions = []

        for state in states:
            request = state["request"]
            if is_cancelled(request):
                fail(request, TranscriptionCancelled())
                continue

            segment_index = state["segment_index"] + 1
            if not report_progress(
                request,
                (segment_index - 1) / state["segment_count"],
            ):
                continue

            i = state["segment_index"] * step_size
            j = min(i + segment_size, state["n_sample"])
            cur_slice = state["x"][:, i:j].to(device)
            if cur_slice.shape[-1] < segment_size:
                cur_slice = F.pad(
                    cur_slice,
                    (0, segment_size - cur_slice.shape[-1]),
                )

            frames.append(
                makeFrame(
                    cur_slice,
                    model.hopSize,
                    model.windowSize,
                )
            )
            forced_start_positions.extend(state["start_pos"])
            active.append(state)

        if not active:
            states = []
            continue

        try:
            # Its memory, shared with the other models' steps on the device.
            with budget.use(
                len(active) * job_memory_gib,
                lambda: all(is_cancelled(state["request"]) for state in active),
            ):
                with torch.no_grad():
                    batch_events, last_positions = model.transcribeFrames(
                        torch.stack(frames),
                        forcedStartPos=forced_start_positions,
                        velocityCriteron="hamming",
                        onsetBound=None,
                        lastFrameIdx=round(segment_size / model.hopSize),
                    )
        except StepCancelled:
            # Every request of the step was cancelled while it waited; the
            # next round fails them.
            continue
        except Exception as error:
            # Out of memory is retried by the batcher with smaller batches,
            # so it must not resolve any request here.
            if is_cuda_out_of_memory(error):
                raise
            for state in active:
                fail(state["request"], error)
            return

        next_states = []
        last_position_index = 0
        for state, cur_events in zip(active, batch_events):
            request = state["request"]
            segment_index = state["segment_index"] + 1
            begin_time = (
                state["segment_index"] * step_size / model.fs
                - pad_time_begin
            )
            for event in cur_events:
                event.start = max(event.start + begin_time, 0)
                event.end = max(event.end + begin_time, event.start)
                pitch = event.pitch
                events = state["events"][pitch]
                if events and event.start < events[-1].end:
                    if event.hasOnset:
                        events[-1] = event
                    else:
                        events[-1].hasOffset = event.hasOffset
                        events[-1].end = max(event.end, events[-1].end)
                elif event.hasOnset:
                    events.append(event)

            symbol_count = len(model.targetMIDIPitch)
            state["start_pos"] = [
                max(
                    position - int(step_size / model.hopSize),
                    0,
                )
                for position in last_positions[
                    last_position_index:last_position_index + symbol_count
                ]
            ]
            last_position_index += symbol_count
            state["segment_index"] = segment_index
            if not report_progress(
                request,
                segment_index / state["segment_count"],
            ):
                continue

            if segment_index < state["segment_count"]:
                next_states.append(state)
            else:
                for events in state["events"].values():
                    if events:
                        events[-1].hasOffset = True
                events_all = [
                    event
                    for events in state["events"].values()
                    for event in events
                    if event.hasOffset
                ]
                resolve(request, resolveOverlapping(events_all))

        states = next_states


class _Arrival:
    """A job that will soon submit its audio. Ended once, by its submission
    or when the job stops before it."""

    def __init__(self, batcher: "_GpuBatcher"):
        self.batcher = batcher
        self.ended = False

    def end(self) -> None:
        with self.batcher.arrivals_lock:
            if not self.ended:
                self.ended = True
                self.batcher.arrivals -= 1


class _GpuBatcher:
    def __init__(self, device: str):
        self.device = device
        self.model = load_model(device)
        self.requests: queue.Queue[_BatchRequest] = queue.Queue()
        self.batch_size = self.full_batch_size = batch_size_for_device(device)
        # When an out-of-memory error lowered the batch size, as another
        # program took VRAM in the middle of a batch.
        self.lowered_at: float | None = None
        self.budget = budget_for_device(device)
        worker = settings.worker
        self.job_memory_gib = worker.memory_per_job_gib if device.startswith("cuda:") else worker.cpu_memory_per_job_gib
        self.timeout = settings.worker.batch_timeout
        # Jobs reading their audio now: only for them does a batch wait.
        self.arrivals = 0
        self.arrivals_lock = threading.Lock()
        logger.info("%s: batch size %d", device, self.batch_size)
        self.thread = threading.Thread(
            target=self._run,
            name=f"transcription-batcher-{device}",
            daemon=True,
        )
        self.thread.start()

    def expect(self) -> _Arrival:
        """Say that a job is about to submit: a batch that starts meanwhile
        waits for it, at most WORKER_BATCH_TIMEOUT."""
        with self.arrivals_lock:
            self.arrivals += 1
        return _Arrival(self)

    def submit(
        self,
        audio: np.ndarray,
        progress_callback: ProgressCallback | None,
        cancellation_callback: CancellationCallback | None,
        arrival: _Arrival | None = None,
    ) -> list:
        result = Future()
        self.requests.put(
            _BatchRequest(
                audio=audio,
                progress_callback=progress_callback,
                cancellation_callback=cancellation_callback,
                result=result,
            )
        )
        if arrival is not None:
            # After the put: the batch must find the request once it stops waiting.
            arrival.end()
        return wait_for(result, self.thread)

    def _run(self) -> None:
        while True:
            batch = [self.requests.get()]
            self._restore_batch_size()
            end_time = time.monotonic() + self.timeout
            while len(batch) < self.batch_size:
                # Read before the queue: a request put in between is then found.
                awaited = self.arrivals > 0
                remaining = end_time - time.monotonic()
                try:
                    if awaited and remaining > 0:
                        batch.append(self.requests.get(timeout=min(remaining, ARRIVAL_POLL_SECONDS)))
                    else:
                        batch.append(self.requests.get_nowait())
                except queue.Empty:
                    if not awaited or remaining <= 0:
                        break
            logger.info("%s: running a batch of %d", self.device, len(batch))
            try:
                run_splitting_on_out_of_memory(
                    batch,
                    lambda requests: _transcribe_audio_batch(self.model, requests, self.budget, self.job_memory_gib),
                    is_cuda_out_of_memory,
                    self._free_memory,
                    self._lower_batch_size,
                )
            except Exception as error:
                for request in batch:
                    fail(request, error)
            finally:
                batch.clear()
                self._free_memory()

    def _free_memory(self) -> None:
        gc.collect()
        if self.device.startswith("cuda:"):
            torch.cuda.empty_cache()

    def _lower_batch_size(self, size: int) -> None:
        self.lowered_at = time.monotonic()
        if size < self.batch_size:
            logger.warning(
                "%s ran out of memory; batch size lowered from %d to %d for %d minutes",
                self.device,
                self.batch_size,
                size,
                LOWERED_BATCH_SECONDS // 60,
            )
            self.batch_size = size

    def _restore_batch_size(self) -> None:
        """The full batch size again, once LOWERED_BATCH_SECONDS passed
        without running out of memory: what fits is decided by the places,
        from the VRAM other programs leave now."""
        if self.lowered_at is None or time.monotonic() - self.lowered_at < LOWERED_BATCH_SECONDS:
            return
        self.lowered_at = None
        if self.batch_size < self.full_batch_size:
            logger.info("%s: batch size back to %d", self.device, self.full_batch_size)
            self.batch_size = self.full_batch_size


_gpu_batchers: dict[str, _GpuBatcher] = {}
_gpu_batchers_lock = threading.Lock()


def get_batcher(device: str) -> _GpuBatcher:
    """The process-wide batcher for a device; it loads the model on first use.
    Local jobs and the remote handler both submit their requests here."""
    with _gpu_batchers_lock:
        batcher = _gpu_batchers.get(device)
        # A batcher whose thread ended is replaced, so the worker recovers.
        if batcher is None or not batcher.thread.is_alive():
            batcher = _GpuBatcher(device)
            _gpu_batchers[device] = batcher
        return batcher


def preload() -> None:
    """Load the model, and the beat tracker, on the device jobs will use, so
    that the first job does not wait for them."""
    device = select_device()
    if device == "cpu":
        configure_cpu_threads()
    get_batcher(device)
    preload_tracker(device)


def transcribe_piano(
    audio_path: Path,
    output_path: Path,
    progress_callback: ProgressCallback | None = None,
    cancellation_callback: CancellationCallback | None = None,
    model_done_callback: Callable[[], None] | None = None,
):
    """
    Transcribe one WAV file to MIDI. model_done_callback is called once
    Transkun is done with it, before the tempo map and the MIDI file.

    Progress range:

        0.07 - 0.10   model loading
        0.10 - 0.15   audio loading
        0.15 - 0.95   Transkun segment processing
        0.95 - 1.00   beat tracking and MIDI writing
    """

    device = select_device()

    if cancellation_callback and cancellation_callback():
        raise TranscriptionCancelled()

    if progress_callback:
        progress_callback(0.07)

    if device == "cpu":
        configure_cpu_threads()

    batcher = get_batcher(device)
    model = batcher.model

    if cancellation_callback and cancellation_callback():
        raise TranscriptionCancelled()

    if progress_callback:
        progress_callback(0.10)

    def report_progress(
        segment_progress: float,
    ):
        progress = (
            0.15
            + 0.80 * segment_progress
        )

        if progress_callback:
            progress_callback(
                max(
                    0.15,
                    min(progress, 0.95),
                )
            )

    arrival = batcher.expect()
    try:
        sample_rate, audio = read_audio(
            audio_path
        )

        if cancellation_callback and cancellation_callback():
            raise TranscriptionCancelled()

        audio = audio_for_model(model, sample_rate, audio)

        if progress_callback:
            progress_callback(0.15)

        with stage("model"):
            events = batcher.submit(
                audio=audio,
                progress_callback=report_progress,
                cancellation_callback=cancellation_callback,
                arrival=arrival,
            )
    finally:
        # Also when the job failed or was cancelled before it submitted.
        arrival.end()
    if model_done_callback:
        model_done_callback()

    if progress_callback:
        progress_callback(0.96)

    # Beat tracking on the job's GPU, in memory its job capacity reserves.
    with stage("tempo"):
        write_midi(events, output_path, audio, model.fs, device)

    if progress_callback:
        progress_callback(1.0)