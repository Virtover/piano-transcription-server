"""Local transcription: fetch audio, then run the model on this machine."""

from pathlib import Path
from typing import Callable

from app.clips import Clip
from app.lyrics import CaptionTrack

from app.transcription.audio import (  # noqa: F401  (re-exported)
    AUDIO_FILE_SUFFIXES,
    CancellationCallback,
    DownloadedAudio,
    MetadataCallback,
    ProgressCallback,
    check_midi,
    convert_to_wav,
    download_audio,
    fetch_audio,
    format_upload_date,
    prepare_upload,
    remove_audio_files,
    run_process,
)


def transcribe_source(
    source_url: str | None,
    output_dir: Path,
    progress_callback: ProgressCallback | None = None,
    metadata_callback: MetadataCallback | None = None,
    cancellation_callback: CancellationCallback | None = None,
    upload_path: Path | None = None,
    upload_title: str | None = None,
    max_seconds: float | None = None,
    ensemble: bool = False,
    model_done_callback: Callable[[], None] | None = None,
    clip: Clip | None = None,
    captions: CaptionTrack | None = None,
) -> Path:
    """Transcribe source_url, or upload_path when it is given, at most about
    max_seconds of it: the duration the job was charged for. With clip,
    only that part of it, max_seconds long. With ensemble, transcribe
    every instrument (dettato) instead of the piano (Transkun).
    model_done_callback is called once the model step has ended. With
    captions, a source_url's download also makes the job's lyrics."""
    from app.transcription.piano_transcription import transcribe_piano

    try:
        downloaded = fetch_audio(
            output_dir,
            source_url=source_url,
            upload_path=upload_path,
            upload_title=upload_title,
            progress_callback=progress_callback,
            metadata_callback=metadata_callback,
            cancellation_callback=cancellation_callback,
            max_seconds=max_seconds,
            clip=clip,
            captions=captions,
        )

        midi_path = output_dir / "transcription.mid"

        if ensemble:
            from app.transcription.ensemble_transcription import transcribe_ensemble_file

            transcribe_ensemble_file(
                audio_path=downloaded.path,
                output_path=midi_path,
                source_rate=downloaded.source_rate,
                progress_callback=progress_callback,
                cancellation_callback=cancellation_callback,
                model_done_callback=model_done_callback,
            )
        else:
            transcribe_piano(
                audio_path=downloaded.path,
                output_path=midi_path,
                progress_callback=progress_callback,
                cancellation_callback=cancellation_callback,
                model_done_callback=model_done_callback,
            )

        check_midi(midi_path)

        if progress_callback:
            progress_callback(1.0)

        return midi_path
    finally:
        # The job lifecycle removes the upload once the job ends.
        remove_audio_files(output_dir, keep_upload=True)
