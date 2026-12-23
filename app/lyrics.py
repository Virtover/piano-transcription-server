"""Lyrics from a video's captions: the uploader's own when there are any,
else the site's automatic ones. The API chooses the track when it checks
the video (choose_track) and stores the choice with the job; the worker's
yt-dlp run that downloads the audio writes that one track beside it, and
make_lyrics turns it into timed lines, cut to the job's clip, kept beside
the result as lyrics.json. No request to the site is made for captions
alone, and a caption that cannot be had never fails or delays a job.

Captions are the uploader's (or the site's) text: they are served only to
the job's owner, as the MIDI is. No app.config import: this reads only what
it is given."""

import html
import json
import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.clips import Clip
from app.variants import LYRICS_FILE_NAME, write_atomically


logger = logging.getLogger(__name__)

# The job field holding the chosen track, as CaptionTrack.field() writes it.
JOB_FIELD = "captions"
# The job field set to "1" once the job's lyrics are stored.
STORED_FIELD = "lyrics"
# yt-dlp writes the track as captions.<language>.vtt in the job's folder.
CAPTIONS_PREFIX = "captions."
CAPTIONS_FORMAT = "vtt"
# Bounds for a site's file, which is untrusted: an hour of YouTube's
# automatic captions, the most verbose kind, is about 1.5 MB.
MAX_CAPTION_BYTES = 4 * 1024 * 1024
MAX_CUES = 50_000
# Bounds for what is kept and served.
MAX_LINES = 3000
MAX_LINE_CHARS = 200
MAX_TIME = 24 * 60 * 60.0
# The stored file is at most about MAX_LINES * (MAX_LINE_CHARS * 6 + 50) bytes
# with every character escaped; the API refuses a larger one.
MAX_LYRICS_BYTES = 4 * 1024 * 1024
# How many of the chosen track's format entries the saved info keeps.
MAX_TRACK_ENTRIES = 2
# A language code as sites give them: en, en-US, pt-BR, zh-Hans, en-orig.
LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{1,8}){0,3}")
ORIGINAL_SUFFIX = "-orig"

_TIMING = re.compile(
    r"^\s*((?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{1,3})\s+-->\s+((?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{1,3})(?:\s|$)"
)
_TAG = re.compile(r"<[^<>]{0,200}>")
_BRACKETED = re.compile(r"\[[^\[\]]{0,60}\]")
# A caption that is only a note in round brackets on what is heard, no words sung: (upbeat music), (audience cheering).
_SOUND_NOTE = re.compile(
    r"\((?:(?:upbeat|soft|gentle|calm|slow|fast|quiet|loud|dramatic|cheerful|sad|bright|light|mellow|lively|intense"
    r"|instrumental|piano|guitar|orchestral|electronic|acoustic|rock|pop|jazz|folk|audience|crowd|intro|outro) ){0,3}"
    r"(?:music|instrumental|interlude|applause|applauding|applauds|cheering|cheers|laughter)"
    r"(?: (?:music|solo|break|playing|plays|continues|stops|fades))?\)", re.IGNORECASE)
_MUSIC = "♪♫♬♩🎵🎶"
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁠-⁯﻿]")


@dataclass(frozen=True)
class CaptionTrack:
    """A video's caption track: its language code as the site lists it, and
    whether it is the site's automatic one rather than the uploader's."""
    language: str
    automatic: bool = False

    def field(self) -> str:
        return f"{'automatic' if self.automatic else 'manual'}:{self.language}"

    @classmethod
    def parse(cls, value: Any) -> "CaptionTrack | None":
        """The track a job field or a node's answer names, or None for
        anything else."""
        if not isinstance(value, str) or len(value) > 64:
            return None
        kind, _, language = value.partition(":")
        if kind not in ("manual", "automatic") or not LANGUAGE.fullmatch(language):
            return None
        return cls(language, kind == "automatic")

    @property
    def shown_language(self) -> str:
        """The language for clients: YouTube's automatic track of the spoken
        language is listed as <code>-orig."""
        language = self.language
        if language.endswith(ORIGINAL_SUFFIX) and len(language) > len(ORIGINAL_SUFFIX):
            language = language[: -len(ORIGINAL_SUFFIX)]
        return language

    def yt_dlp_options(self, output_dir: Path) -> list[str]:
        """What makes yt-dlp write this one track, and nothing else, beside
        the audio. Its failure is a warning (--ignore-errors): a failed
        caption never fails the download."""
        return [
            "--write-auto-subs" if self.automatic else "--write-subs",
            "--sub-langs",
            # A regular expression to yt-dlp, matched whole.
            re.escape(self.language),
            "--sub-format",
            CAPTIONS_FORMAT,
            "--ignore-errors",
            "-o",
            f"subtitle:{output_dir / 'captions.%(ext)s'}",
        ]

    def file(self, output_dir: Path) -> Path:
        return output_dir / f"{CAPTIONS_PREFIX}{self.language}.{CAPTIONS_FORMAT}"


def _vtt_tracks(tracks: Any) -> dict[str, list[dict[str, Any]]]:
    """A site's tracks by language, only the valid languages with a VTT format."""
    if not isinstance(tracks, dict):
        return {}
    kept = {}
    for language, entries in tracks.items():
        if not isinstance(language, str) or not LANGUAGE.fullmatch(language) or not isinstance(entries, list):
            continue
        vtt = [entry for entry in entries
               if isinstance(entry, dict) and entry.get("ext") == CAPTIONS_FORMAT and isinstance(entry.get("url"), str)]
        if vtt:
            kept[language] = vtt
    return kept


def _base(language: str) -> str:
    return re.split(r"[-_]", language, maxsplit=1)[0].lower()


def choose_track(info: dict[str, Any]) -> CaptionTrack | None:
    """The track to take lyrics from, from yt-dlp's info, in the language
    sung: the video's own, else the one its only original automatic track
    (on YouTube, <language>-orig) was recognised in. The uploader's track
    in that language, else the automatic one. An uploader's track in
    another language is a translation, not the words sung: never chosen
    while the sung language is known, and with it unknown only when it is
    the uploader's only track. Deterministic for the same info."""
    language = info.get("language") if isinstance(info.get("language"), str) else None
    manual = _vtt_tracks(info.get("subtitles"))
    automatic = _vtt_tracks(info.get("automatic_captions"))
    originals = sorted(name for name in automatic if name.endswith(ORIGINAL_SUFFIX))
    sung = language or (originals[0][:-len(ORIGINAL_SUFFIX)] if len(originals) == 1 else None)
    if sung is None:
        return CaptionTrack(next(iter(manual))) if len(manual) == 1 else None
    names = sorted(manual)
    exact = [name for name in names if name.lower() == sung.lower()]
    same = [name for name in names if _base(name) == _base(sung)]
    if exact or same:
        return CaptionTrack((exact + same)[0])
    for name in (sung + ORIGINAL_SUFFIX, sung):
        if name in automatic:
            return CaptionTrack(name, automatic=True)
    return None


def slim_tracks(info: dict[str, Any]) -> dict[str, Any]:
    """The caption fields to keep in the saved info: the chosen track's VTT
    entries only, under the field it came from, so a download from the
    saved info can write it, and the file stays small."""
    track = choose_track(info)
    if track is None:
        return {}
    source = "automatic_captions" if track.automatic else "subtitles"
    return {source: {track.language: _vtt_tracks(info.get(source))[track.language][:MAX_TRACK_ENTRIES]}}


def track_of(info: dict[str, Any], delegated: bool) -> CaptionTrack | None:
    """The track for a checked video: from its info, or the one a node named
    in its answer (video_check.parse_answer keeps only a valid one)."""
    if delegated:
        return CaptionTrack.parse(info.get("caption_track"))
    return choose_track(info)


# --- Parsing ------------------------------------------------------------------------------

def _seconds(stamp: str) -> float:
    """A cue time in seconds; ValueError for one that is no time, such as 00:99.000."""
    parts = stamp.replace(",", ".").split(":")
    seconds = float(parts[-1])
    minutes = int(parts[-2])
    if seconds >= 60 or (len(parts) == 3 and minutes >= 60):
        raise ValueError(stamp)
    return seconds + minutes * 60 + (int(parts[0]) * 3600 if len(parts) == 3 else 0)


def clean_text(text: str) -> str:
    """A caption line as plain text: no tags or inline timestamps, entities
    decoded, no control characters, music symbols, bracketed notes such as
    [Music], or speaker marks (>>), spaces collapsed, at most MAX_LINE_CHARS;
    nothing for a note such as (upbeat music)."""
    text = _TAG.sub("", text)
    text = html.unescape(text)
    text = _CONTROL.sub("", text)
    text = _BRACKETED.sub(" ", text)
    text = text.replace(">>", " ")
    text = " ".join(text.split())
    text = text.strip(_MUSIC + " -–—#*")
    if _SOUND_NOTE.fullmatch(text):
        return ""
    text = " ".join(text.split())
    if len(text) > MAX_LINE_CHARS:
        cut = text[:MAX_LINE_CHARS]
        text = cut.rsplit(" ", 1)[0] if " " in cut[MAX_LINE_CHARS // 2:] else cut
    # A line of no letter or digit, such as "..." or a lone symbol, is no lyric.
    return text if any(character.isalnum() for character in text) else ""


def _cues(text: str):
    """(start, end, text lines) of each cue of a WebVTT file, at most MAX_CUES."""
    count = 0
    lines = text.split("\n")
    index = 0
    while index < len(lines) and count < MAX_CUES:
        match = _TIMING.match(lines[index])
        index += 1
        if not match:
            continue
        try:
            start, end = _seconds(match.group(1)), _seconds(match.group(2))
        except ValueError:
            continue
        body = []
        # Only an empty line ends a cue: YouTube's automatic cues begin with " ".
        while index < len(lines) and lines[index] != "" and not _TIMING.match(lines[index]):
            body.append(lines[index])
            index += 1
        count += 1
        if not (0 <= start <= MAX_TIME) or not (0 <= end <= MAX_TIME):
            continue
        yield start, max(start, end), body


def parse_vtt(data: bytes, automatic: bool = False) -> list[dict[str, Any]]:
    """Timed lines [{start, end, text}] in seconds from a WebVTT file, in
    order of start. The uploader's cues become a line each; automatic
    captions, which roll (each line shown again under the next), become a
    line per distinct line, from its first showing to its last. Empty, a
    file that is no WebVTT, or one larger than MAX_CAPTION_BYTES gives []."""
    if len(data) > MAX_CAPTION_BYTES:
        return []
    text = data.decode("utf-8", errors="replace").lstrip("﻿")
    if not text.lstrip().startswith("WEBVTT"):
        return []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    result: list[dict[str, Any]] = []
    for start, end, body in _cues(text):
        shown = [clean_text(line) for line in body]
        shown = [line for line in shown if line]
        if not automatic and shown:
            shown = [clean_text(" ".join(shown))]
        for line in shown:
            # Rolling or repeated: the same line as one of the last two, shown
            # again without a gap, only lasts longer.
            previous = next((item for item in result[-2:][::-1]
                             if item["text"] == line and start - item["end"] <= 0.05), None)
            if previous is not None:
                previous["end"] = max(previous["end"], end)
                continue
            if len(result) >= MAX_LINES:
                break
            result.append({"start": start, "end": end, "text": line})
    result.sort(key=lambda item: item["start"])
    return [{"start": round(item["start"], 3), "end": round(item["end"], 3), "text": item["text"]}
            for item in result]


def cut_to_clip(lines: list[dict[str, Any]], clip: Clip | None,
                max_seconds: float | None = None) -> list[dict[str, Any]]:
    """The lines within the job's part, timed from its start as the MIDI is,
    and within the max_seconds transcribed."""
    start = clip.start if clip is not None else 0.0
    end = clip.end if clip is not None else None
    if max_seconds is not None:
        end = start + max_seconds if end is None else min(end, start + max_seconds)
    kept = []
    for line in lines:
        if line["end"] <= start or (end is not None and line["start"] >= end):
            continue
        line_end = line["end"] if end is None else min(line["end"], end)
        kept.append({
            "start": round(max(line["start"], start) - start, 3),
            "end": round(line_end - start, 3),
            "text": line["text"],
        })
    return kept


def lyrics_document(track: CaptionTrack, lines: list[dict[str, Any]]) -> dict[str, Any]:
    return {"source": "captions", "automatic": track.automatic, "language": track.shown_language, "lines": lines}


def remove_caption_files(folder: Path) -> None:
    for path in folder.glob(CAPTIONS_PREFIX + "*"):
        path.unlink(missing_ok=True)


def make_lyrics(folder: Path, track: CaptionTrack, clip: Clip | None = None,
                max_seconds: float | None = None) -> Path | None:
    """lyrics.json in folder from the track yt-dlp wrote there, cut to the
    clip, written atomically; None when the track is missing or holds no
    lyrics. The caption files are removed either way."""
    try:
        path = track.file(folder)
        try:
            if not path.is_file() or path.stat().st_size > MAX_CAPTION_BYTES:
                return None
            data = path.read_bytes()[: MAX_CAPTION_BYTES + 1]
        except OSError:
            return None
        lines = cut_to_clip(parse_vtt(data, track.automatic), clip, max_seconds)
        if not lines:
            return None
        target = folder / LYRICS_FILE_NAME
        write_atomically(target, json.dumps(lyrics_document(track, lines), ensure_ascii=False).encode())
        return target
    finally:
        remove_caption_files(folder)


def chart_line(start: Any, end: Any, text: Any) -> tuple[float, float, str]:
    """A lyric line for the chord chart as (start, end, text), from untrusted values: (NaN, NaN, "") where the
    start is no time, so the lines after it keep their indices."""
    def seconds(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= MAX_TIME:
            return None
        return float(value)

    if (first := seconds(start)) is None:
        return math.nan, math.nan, ""
    last = seconds(end)
    return first, first if last is None else last, text[:MAX_LINE_CHARS] if isinstance(text, str) else ""


def read_lyrics(data: bytes) -> dict[str, Any] | None:
    """A stored lyrics file, or None if it is not one (too large, or no
    such document)."""
    if len(data) > MAX_LYRICS_BYTES:
        return None
    try:
        document = json.loads(data)
    except ValueError:
        return None
    if not isinstance(document, dict) or not isinstance(document.get("lines"), list):
        return None
    return document
