"""Sheet music of a MIDI file the app sends: the score it draws, or a
MusicXML file to export. Nothing is stored and nothing is charged; the
work is bounded by app.sheet_music's limits and by SLOTS at a time."""

import gzip
import json
import re
import threading
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool

from app import sheet_music
from app.auth import AuthenticatedUser, current_user

router = APIRouter(prefix="/sheet-music", tags=["sheet music"])

# Generations at once in each API process; more wait for none and get 503.
SLOTS = 2
BUSY_RETRY_AFTER = 5
# Smaller answers are sent as they are.
GZIP_MIN_BYTES = 1024
slots = threading.BoundedSemaphore(SLOTS)


class Busy(Exception):
    pass


def generate(data: bytes, title: str | None, musicxml: bool) -> bytes:
    """The answer's body, made while holding a slot."""
    if not slots.acquire(blocking=False):
        raise Busy()
    try:
        score = sheet_music.generate(data, title)
        if musicxml:
            return sheet_music.to_musicxml(score)
        return json.dumps(score.as_json(), separators=(",", ":"), ensure_ascii=False).encode()
    finally:
        slots.release()


def file_name(title: str) -> str:
    """A safe name for the exported file: letters, digits, and a few marks."""
    name = re.sub(r"[^\w\- ]+", "", title, flags=re.ASCII).strip()[:80]
    return (name or "sheet-music") + ".musicxml"


@router.post("")
async def create_sheet_music(
    request: Request,
    title: str | None = Query(None, max_length=sheet_music.TITLE_LIMIT, description="Written on the score."),
    format: Literal["json", "musicxml"] = Query("json", description="json: the score to draw; musicxml: a file."),
    user: AuthenticatedUser | None = Depends(current_user),
):
    """Sheet music of the MIDI file sent as the raw request body."""
    too_large = HTTPException(
        status_code=413,
        detail={"message": f"The MIDI file is larger than {sheet_music.MAX_MIDI_BYTES // 1024} KB",
                "error_code": sheet_music.SheetMusicError.code},
    )
    content_length = request.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > sheet_music.MAX_MIDI_BYTES:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > sheet_music.MAX_MIDI_BYTES:
            raise too_large
    musicxml = format == "musicxml"
    try:
        content = await run_in_threadpool(generate, bytes(body), title, musicxml)
    except Busy:
        raise HTTPException(
            status_code=503,
            detail="Sheet music is being made for others; try again in a moment",
            headers={"Retry-After": str(BUSY_RETRY_AFTER)},
        ) from None
    except sheet_music.SheetMusicError as error:
        raise HTTPException(status_code=422, detail={"message": str(error), "error_code": error.code}) from error
    headers = {}
    if musicxml:
        media_type = "application/vnd.recordare.musicxml+xml"
        headers["Content-Disposition"] = f'attachment; filename="{file_name(sheet_music.clean_title(title))}"'
    else:
        media_type = "application/json"
    if len(content) >= GZIP_MIN_BYTES and "gzip" in request.headers.get("accept-encoding", "").lower():
        content = await run_in_threadpool(gzip.compress, content, 6)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
    return Response(content=content, media_type=media_type, headers=headers)
