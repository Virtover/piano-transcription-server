"""Fetching and converting audio. No torch import, so the remote dispatcher
can use it without GPU libraries."""

import json
import logging
import os
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app import video_sites
from app.clips import Clip
from app.lyrics import CaptionTrack, make_lyrics, remove_caption_files
from app.errors import SourceError, UserFacingError
from app.transcription.cancellation import TranscriptionCancelled
from app.transcription.device import cpu_thread_count
from app.media import UPLOAD_INPUT_OPTIONS, probe_audio
from app.stages import stage
from app.url_safety import YT_DLP_SAFETY_OPTIONS, ensure_safe_source_url
from app.video_info import (  # noqa: F401  (format_upload_date is re-exported)
    VIDEO_INFO_FILE_NAME,
    format_upload_date,
    saved_video_info,
    video_metadata,
)


logger = logging.getLogger(__name__)


ProgressCallback = Callable[[float], None]
MetadataCallback = Callable[[dict[str, Any]], None]
CancellationCallback = Callable[[], bool]


AUDIO_FILE_SUFFIXES = {
    ".aac",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
}
# Audio is converted up to the paid duration plus this, so a file or video
# whose stated length is too short cannot be transcribed for longer.
DURATION_TOLERANCE = 5.0
# yt-dlp stops a download above this size. A long video in the "best"
# fallback format is large, so this only stops runaway downloads.
MAX_DOWNLOAD_SIZE = "4G"
# Partial files yt-dlp leaves while it downloads.
PARTIAL_SUFFIXES = {".part", ".ytdl", ".temp"}
# How long a worker waits for its turn to download from a video site. It
# stops waiting sooner if the job is cancelled.
SITE_WAIT = 60 * 60


@dataclass
class DownloadedAudio:
    path: Path
    metadata: dict[str, Any]
    # The sample rate of the source before its conversion to 44.1 kHz, for
    # models that read high frequencies (the ensemble drums need >= 40 kHz);
    # None when it could not be read.
    source_rate: int | None = None


def source_sample_rate(path: Path, upload: bool = False) -> int | None:
    """The sample rate of path's first audio stream, or None. An upload is
    read only by the demuxers of the formats uploads may have."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                *(UPLOAD_INPUT_OPTIONS if upload else ["-protocol_whitelist", "file"]),
                "-select_streams", "a:0", "-show_entries", "stream=sample_rate", "-of", "csv=p=0",
                "--", str(path),
            ],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        )
        rate = int(result.stdout.strip().split(",")[0].split()[0])
    except (subprocess.SubprocessError, OSError, ValueError, IndexError):
        return None
    return rate if 0 < rate <= 1_000_000 else None


def ffmpeg_thread_count() -> int:
    return cpu_thread_count()


def download_audio(
    source_url: str,
    output_dir: Path,
    cancellation_callback: CancellationCallback | None = None,
    max_seconds: float | None = None,
    clip: Clip | None = None,
    captions: CaptionTrack | None = None,
) -> DownloadedAudio:
    """Download with the info the API saved when it checked the video, so
    the site is asked once per job, and once more with the YouTube account
    if it refuses (video_sites.ask). Without recent info, or if its links no
    longer work, yt-dlp asks the site once more: never after the site
    refused this server, or said the video cannot be read. With captions,
    the same run writes that track beside the audio (app.lyrics)."""
    safe_url = ensure_safe_source_url(str(source_url))
    site = video_sites.site_of(safe_url)
    info_path = saved_video_info(output_dir)

    result = None
    if info_path is not None:
        try:
            result = download_from_site(
                site, ["--load-info-json", str(info_path)], output_dir, cancellation_callback, paced=False,
                captions=captions, account_source=["--", safe_url],
            )
        except SourceError as error:
            # Only an unexplained failure, such as expired audio links.
            if error.code != SourceError.code:
                raise
            logger.warning("Download from the saved video info failed, asking the site again: %s", error)
            info_path.unlink(missing_ok=True)
            remove_downloads(output_dir)
    if result is None:
        # A track the first run wrote is not downloaded again.
        result = download_from_site(site, ["--", safe_url], output_dir, cancellation_callback, captions=captions)

    json_lines = [
        line
        for line in result.stdout.splitlines()
        if line.strip()
    ]

    if not json_lines:
        raise UserFacingError(
            "yt-dlp did not return video metadata"
        )

    try:
        info = json.loads(json_lines[-1])
    except json.JSONDecodeError as error:
        raise UserFacingError(
            "yt-dlp returned invalid video metadata"
        ) from error

    title = info.get("title")

    if not title:
        raise UserFacingError(
            "yt-dlp did not return a video title"
        )

    downloaded_path = None

    for path in sorted(output_dir.glob("download.*")):
        if path.suffix.lower() not in PARTIAL_SUFFIXES:
            downloaded_path = path
            break

    if downloaded_path is None:
        raise UserFacingError(
            "yt-dlp did not produce an audio file"
        )

    source_rate = source_sample_rate(downloaded_path)
    wav_path = convert_to_wav(
        downloaded_path,
        output_dir,
        cancellation_callback,
        max_seconds,
        clip=clip,
    )

    downloaded_path.unlink()
    if captions is not None:
        write_lyrics(output_dir, captions, clip, max_seconds)

    return DownloadedAudio(
        path=wav_path,
        metadata=video_metadata(info, source_url),
        source_rate=source_rate,
    )


@stage("download")
def download_from_site(
    site: str,
    source: list[str],
    output_dir: Path,
    cancellation_callback: CancellationCallback | None = None,
    paced: bool = True,
    captions: CaptionTrack | None = None,
    account_source: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """run_yt_dlp once site may be contacted, in one of its download places;
    see app.video_sites. Its failures become SourceErrors that say what went
    wrong. account_source replaces source for the request with the YouTube
    account: saved info was read without it.

    captions, a track to write beside the audio, adds one request to the
    site within the same run, its place, and its breaker: the run is then
    paced as one that reads the site's pages. While the site is recovering
    from a refusal, the run asks for the audio only. A failed caption is a
    warning that never fails the run and is not asked for again; a rate
    limit in it opens the breaker (video_sites.caption_failure)."""
    if captions is not None and video_sites.recovering(site):
        captions = None
    paced = paced or captions is not None
    with video_sites.access(site, SITE_WAIT, paced=paced, download=True, cancelled=cancellation_callback):
        def run(account_options: list[str]) -> subprocess.CompletedProcess[str]:
            if not account_options:
                return run_yt_dlp(source, output_dir, cancellation_callback, captions=captions)
            remove_downloads(output_dir)
            return run_yt_dlp([*account_options, *(account_source or source)], output_dir, cancellation_callback,
                              captions=captions)

        result, account_used = video_sites.ask(site, run, SITE_WAIT, cancellation_callback)
        if captions is not None:
            video_sites.caption_failure(site, result.stderr, account_used)
        return result


def run_yt_dlp(
    source: list[str],
    output_dir: Path,
    cancellation_callback: CancellationCallback | None = None,
    captions: CaptionTrack | None = None,
) -> subprocess.CompletedProcess[str]:
    """Download source, a URL or saved info, to output_dir/download.*, and
    with captions that track to output_dir/captions.<language>.vtt."""
    return run_process(
        [
            "yt-dlp",
            *YT_DLP_SAFETY_OPTIONS,
            *video_sites.YT_DLP_SITE_OPTIONS,
            "--format",
            "bestaudio/best",
            "--retries",
            "2",
            "--fragment-retries",
            "3",
            "--retry-sleep",
            "http:exp=2:30",
            "--retry-sleep",
            "fragment:exp=1:10",
            "--max-filesize",
            MAX_DOWNLOAD_SIZE,
            # Conversion is left to convert_to_wav, which never lets ffmpeg
            # open anything but the downloaded file.
            "--print-json",
            "-o",
            str(output_dir / "download.%(ext)s"),
            *(captions.yt_dlp_options(output_dir) if captions is not None else []),
            *source,
        ],
        cancellation_callback=cancellation_callback,
    )


def write_lyrics(output_dir: Path, captions: CaptionTrack, clip: Clip | None, max_seconds: float | None) -> None:
    """lyrics.json from the track the download wrote, if it did; a failure
    is logged, never raised: the job goes on without lyrics."""
    try:
        if make_lyrics(output_dir, captions, clip, max_seconds) is None:
            logger.info("No lyrics from the %s captions", captions.field())
    except Exception:
        logger.warning("Lyrics could not be made from the %s captions", captions.field(), exc_info=True)


def remove_downloads(output_dir: Path) -> None:
    for path in output_dir.glob("download.*"):
        path.unlink(missing_ok=True)


@stage("convert")
def convert_to_wav(
    input_path: Path,
    output_dir: Path,
    cancellation_callback: CancellationCallback | None = None,
    max_seconds: float | None = None,
    upload: bool = False,
    clip: Clip | None = None,
) -> Path:
    """Convert to 44.1 kHz mono WAV, stopping DURATION_TOLERANCE past
    max_seconds, the duration the job was charged for. With a clip, only
    its part: from its start, max_seconds long, and exactly that long when
    it has an end, which the API checked against the audio's length. An
    upload may only be read by the demuxers of the formats uploads may
    have; a download can be in any format a site serves."""
    wav_path = output_dir / "audio.wav"

    ffmpeg_threads = ffmpeg_thread_count()
    ffmpeg_command = [
        "ffmpeg",
        "-y",
        "-nostdin",
        # Uploaded files are untrusted: never let ffmpeg open URLs.
        *(UPLOAD_INPUT_OPTIONS if upload else ["-protocol_whitelist", "file"]),
        # Before -i: ffmpeg seeks in the input, and the output starts at 0.
        *(["-ss", f"{clip.start:.3f}"] if clip is not None and clip.start > 0 else []),
        "-i",
        str(input_path),
        "-vn",
        "-ar",
        "44100",
        "-ac",
        "1",
    ]
    if ffmpeg_threads is not None:
        ffmpeg_command.extend(["-threads", str(ffmpeg_threads)])
    if max_seconds is not None:
        tolerance = 0.0 if clip is not None and clip.end is not None else DURATION_TOLERANCE
        ffmpeg_command.extend(["-t", f"{max_seconds + tolerance:.3f}"])
    ffmpeg_command.append(str(wav_path))

    run_process(
        ffmpeg_command,
        cancellation_callback=cancellation_callback,
    )
    return wav_path


def prepare_upload(
    upload_path: Path,
    title: str | None,
    output_dir: Path,
    cancellation_callback: CancellationCallback | None = None,
    max_seconds: float | None = None,
    clip: Clip | None = None,
) -> DownloadedAudio:
    # The format is checked again here because the worker runs ffmpeg on the
    # file. The API already measured its length; conversion stops there.
    duration = probe_audio(upload_path, measure=False)
    if clip is not None:
        duration = clip.length(duration)
    if max_seconds is not None:
        duration = min(duration, max_seconds)
    wav_path = convert_to_wav(
        upload_path,
        output_dir,
        cancellation_callback,
        max_seconds,
        upload=True,
        clip=clip,
    )
    # The upload is kept until the job ends, so a job moved between local
    # and remote can be converted again.
    return DownloadedAudio(
        path=wav_path,
        metadata={
            "title": title or "Uploaded file",
            "duration": duration,
        },
        source_rate=source_sample_rate(upload_path, upload=True),
    )


def remove_audio_files(output_dir: Path, keep_upload: bool = False) -> None:
    """Delete downloaded and converted audio. With keep_upload, the user's
    uploaded file, or the saved video info, stays for another attempt."""
    if not output_dir.is_dir():
        return
    for path in output_dir.iterdir():
        if not path.is_file():
            continue
        if path.name.startswith("upload."):
            if not keep_upload:
                path.unlink(missing_ok=True)
        elif path.name.startswith("download.") or path.suffix.lower() in AUDIO_FILE_SUFFIXES:
            path.unlink(missing_ok=True)
        elif path.name == VIDEO_INFO_FILE_NAME and not keep_upload:
            path.unlink(missing_ok=True)
    if not keep_upload:
        remove_caption_files(output_dir)


def run_process(
    command: list[str],
    cancellation_callback: CancellationCallback | None = None,
) -> subprocess.CompletedProcess[str]:
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=os.name != "nt",
    )

    while True:
        if cancellation_callback and cancellation_callback():
            if os.name == "nt":
                process.terminate()
            else:
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    process.kill()
                else:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            raise TranscriptionCancelled()

        try:
            stdout, stderr = process.communicate(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            continue

    if process.returncode:
        raise subprocess.CalledProcessError(
            process.returncode,
            command,
            output=stdout,
            stderr=stderr,
        )

    return subprocess.CompletedProcess(
        command,
        process.returncode,
        stdout,
        stderr,
    )


@stage("convert")
def convert_to_flac(
    wav_path: Path,
    output_dir: Path,
    cancellation_callback: CancellationCallback | None = None,
) -> Path:
    """Losslessly compress the converted WAV for upload to remote storage."""
    flac_path = output_dir / "audio.flac"
    command = [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-protocol_whitelist",
        "file",
        "-i",
        str(wav_path),
        "-c:a",
        "flac",
        "-compression_level",
        "5",
        str(flac_path),
    ]
    run_process(command, cancellation_callback=cancellation_callback)
    return flac_path


def fetch_audio(
    output_dir: Path,
    source_url: str | None = None,
    upload_path: Path | None = None,
    upload_title: str | None = None,
    progress_callback: ProgressCallback | None = None,
    metadata_callback: MetadataCallback | None = None,
    cancellation_callback: CancellationCallback | None = None,
    max_seconds: float | None = None,
    clip: Clip | None = None,
    captions: CaptionTrack | None = None,
) -> DownloadedAudio:
    """Download source_url, or convert upload_path, to 44.1 kHz mono WAV,
    at most about max_seconds long: the duration the job was charged for.
    With clip, only that part of it. With captions, a source_url's download
    also writes that caption track (app.lyrics).

    Progress: 0.05 before the download starts.
    """
    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    if cancellation_callback and cancellation_callback():
        raise TranscriptionCancelled()

    if progress_callback:
        progress_callback(0.05)

    if upload_path is not None:
        downloaded = prepare_upload(
            upload_path,
            upload_title,
            output_dir,
            cancellation_callback=cancellation_callback,
            max_seconds=max_seconds,
            clip=clip,
        )
    else:
        downloaded = download_audio(
            source_url,
            output_dir,
            cancellation_callback=cancellation_callback,
            max_seconds=max_seconds,
            clip=clip,
            captions=captions,
        )

    if metadata_callback:
        metadata_callback(downloaded.metadata)
    return downloaded


def check_midi(midi_path: Path) -> Path:
    if not midi_path.exists():
        raise UserFacingError(
            "Piano transcription did not "
            "produce a MIDI file"
        )

    if midi_path.stat().st_size == 0:
        raise UserFacingError(
            "Piano transcription produced "
            "an empty MIDI file"
        )
    with midi_path.open("rb") as file:
        if file.read(4) != b"MThd":
            raise UserFacingError("Piano transcription produced an invalid MIDI file")
    return midi_path
