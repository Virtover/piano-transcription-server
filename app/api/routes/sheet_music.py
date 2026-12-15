"""Sheet music of a MIDI file the app sends: the score it draws, or a
MusicXML file to export. Nothing is stored and nothing is charged; the
work is bounded by app.sheet_music's limits, done in child processes so it
never holds up the API's other requests, SLOTS at a time, and limited per
user: one at a time and USER_LIMIT in USER_WINDOW. The app makes the
sheet music of its whole library in the background, every level of every
song, once per device: such requests have a budget of their own and hold
at most SLOTS - 1 slots, so sheet music opened now always has one.

A finished job's own levels have theirs too (GET /transcriptions/{id}/sheet-music,
job_sheet_music): the app fetches them as it downloads the song, outside the
user's limits, so a new song never waits behind a library being filled. They
are bounded by the job instead: JOB_LIMIT in JOB_WINDOW, on the background slots."""

import asyncio
import gzip
import hashlib
import logging
import multiprocessing
import re
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from redis import Redis

from app import sheet_music
from app.auth import AuthenticatedUser, current_user
from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sheet-music", tags=["sheet music"])
redis = Redis.from_url(settings.service.redis_url, decode_responses=True, **settings.service.redis_options())

# Generations at once in each API process; more wait for none and get 503.
SLOTS = 2
BUSY_RETRY_AFTER = 5
# Each child makes this many and is replaced, so nothing it kept lasts.
TASKS_PER_CHILD = 50
# A user's own: one at a time, and this many in USER_WINDOW seconds (every
# level of a few songs, opened and exported).
USER_LIMIT = 60
USER_WINDOW = 600
# Background requests: this many in USER_WINDOW (a library of 500 levels in
# under three hours), and this many of the SLOTS at once.
BACKGROUND_LIMIT = 30
BACKGROUND_SLOTS = SLOTS - 1
BACKGROUND_RETRY_AFTER = 30
# A job's own levels: every level in both formats, a few times over (a second
# device, a reinstall), in a day; each is one of the user's paid transcriptions.
JOB_LIMIT = 4 * 2 * 6
JOB_WINDOW = 86_400
JOB_KEY = "sheet_music:job:"
# Longer than any generation; the mark of one under way outlives an API that stopped.
USER_BUSY_SECONDS = 120
USER_KEY = "sheet_music:user:"
# Smaller answers are sent as they are.
GZIP_MIN_BYTES = 1024
slots = threading.BoundedSemaphore(SLOTS)
background_slots = threading.BoundedSemaphore(BACKGROUND_SLOTS)
_pool: ProcessPoolExecutor | None = None
_pool_lock = threading.Lock()


class Busy(Exception):
    pass


def pool() -> ProcessPoolExecutor:
    """The children, started on first use. spawn: a fork would copy the API's threads and connections."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(
                max_workers=SLOTS,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=sheet_music.limit_process,
                max_tasks_per_child=TASKS_PER_CHILD,
            )
        return _pool


def _replace_pool(broken: ProcessPoolExecutor) -> None:
    global _pool
    with _pool_lock:
        if _pool is broken:
            _pool = None
    broken.shutdown(wait=False, cancel_futures=True)


def shutdown() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.shutdown(wait=False, cancel_futures=True)
            _pool = None


async def generate(data: bytes, title: str | None, musicxml: bool, background: bool = False,
                   lyric_starts: list[float] | None = None) -> bytes:
    """The answer's body, made in a child while holding a slot; in the background, also one of BACKGROUND_SLOTS."""
    if background and not background_slots.acquire(blocking=False):
        raise Busy()
    if not slots.acquire(blocking=False):
        if background:
            background_slots.release()
        raise Busy()
    try:
        # A child that ends (past its CPU or memory limits) breaks the pool for every file in it at the time: each
        # gets one more try on a new pool, so only the file that ends its child again is refused.
        for _ in range(2):
            children = pool()
            try:
                return await asyncio.wrap_future(children.submit(sheet_music.render, data, title, musicxml, lyric_starts))
            except BrokenProcessPool:
                _replace_pool(children)
        logger.warning("A sheet music child ended at its limits on a %d-byte file", len(data))
        raise sheet_music.SheetMusicError("This MIDI file is too complex to make sheet music of")
    finally:
        slots.release()
        if background:
            background_slots.release()


def _user_keys(user: AuthenticatedUser, background: bool = False) -> tuple[str, str]:
    """The keys of user's generation under way, and of their count in this window (background ones apart)."""
    digest = hashlib.sha256(user.user_id.encode()).hexdigest()[:24]
    return USER_KEY + "busy:" + digest, USER_KEY + ("background:" if background else "count:") + digest


def start_for_user(user: AuthenticatedUser | None, background: bool = False) -> str | None:
    """Counts a generation for user; the key that marks it under way, to release. Raises 429 past the user's limits."""
    if user is None:
        # Billing off: a private server with no users to tell apart.
        return None
    busy, count_key = _user_keys(user, background)
    count = redis.incr(count_key)
    if count == 1 or redis.ttl(count_key) < 0:
        redis.expire(count_key, USER_WINDOW)
    if count > (BACKGROUND_LIMIT if background else USER_LIMIT):
        raise HTTPException(
            status_code=429,
            detail={"message": "Too much sheet music made lately; try again later", "error_code": "sheet_music_limit"},
            headers={"Retry-After": str(max(1, redis.ttl(count_key)))},
        )
    if not redis.set(busy, "1", nx=True, ex=USER_BUSY_SECONDS):
        # Not counted: it was never made.
        redis.decr(count_key)
        raise HTTPException(
            status_code=429,
            detail={"message": "Sheet music is already being made for you; try again in a moment",
                    "error_code": "sheet_music_busy"},
            headers={"Retry-After": str(BUSY_RETRY_AFTER)},
        )
    return busy


def file_name(title: str) -> str:
    """A safe name for the exported file: letters, digits, and a few marks."""
    name = re.sub(r"[^\w\- ]+", "", title, flags=re.ASCII).strip()[:80]
    return (name or "sheet-music") + ".musicxml"


def start_for_job(job_id: str) -> None:
    """Counts a generation of a job's own levels. Raises 429 past JOB_LIMIT."""
    key = JOB_KEY + job_id
    count = redis.incr(key)
    if count == 1 or redis.ttl(key) < 0:
        redis.expire(key, JOB_WINDOW)
    if count > JOB_LIMIT:
        raise HTTPException(
            status_code=429,
            detail={"message": "This song's sheet music was made too often lately; try again later",
                    "error_code": "sheet_music_limit"},
            headers={"Retry-After": str(max(1, redis.ttl(key)))},
        )


async def job_sheet_music(request: Request, job_id: str, data_reader, title: str | None, musicxml: bool,
                          lyrics_reader=None) -> Response:
    """The answer for a job's own level: counted against the job, made on the
    background slots, never the user's limits. data_reader gives the level's
    bytes (in a thread); it may raise SheetMusicError for a file too large.
    lyrics_reader, if any, gives the start in seconds of each line of the
    job's lyrics (in a thread), which the chord chart's lines follow; it is
    extra, and a fault in it only leaves them out."""
    await run_in_threadpool(start_for_job, job_id)
    try:
        data = await run_in_threadpool(data_reader)
        if len(data) > sheet_music.MAX_MIDI_BYTES:
            raise sheet_music.SheetMusicError(f"The MIDI file is larger than {sheet_music.MAX_MIDI_BYTES // 1024} KB")
        lyric_starts = None
        if lyrics_reader is not None and not musicxml:
            try:
                lyric_starts = await run_in_threadpool(lyrics_reader)
            except Exception:
                logger.warning("No lyrics for the chord chart of job %s", job_id, exc_info=True)
        content = await generate(data, title, musicxml, background=True, lyric_starts=lyric_starts)
    except Busy:
        # Not counted: it was never made, and the app comes back.
        await run_in_threadpool(redis.decr, JOB_KEY + job_id)
        raise HTTPException(
            status_code=503,
            detail="Sheet music is being made for others; try again in a moment",
            headers={"Retry-After": str(BACKGROUND_RETRY_AFTER)},
        ) from None
    except sheet_music.SheetMusicError as error:
        raise HTTPException(status_code=422, detail={"message": str(error), "error_code": error.code}) from error
    return await answer(request, content, title, musicxml)


async def answer(request: Request, content: bytes, title: str | None, musicxml: bool) -> Response:
    """The response: the file's type and name, gzip-compressed when the client takes it."""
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


@router.post("")
async def create_sheet_music(
    request: Request,
    title: str | None = Query(None, max_length=sheet_music.TITLE_LIMIT, description="Written on the score."),
    format: Literal["json", "musicxml"] = Query("json", description="json: the score to draw; musicxml: a file."),
    background: bool = Query(False, description="Made ahead of need, such as for a whole library: its own budget."),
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
    busy = await run_in_threadpool(start_for_user, user, background)
    try:
        content = await generate(bytes(body), title, musicxml, background)
    except Busy:
        if busy is not None:
            # Not counted: it was never made, and the app retries.
            await run_in_threadpool(redis.decr, _user_keys(user, background)[1])
        raise HTTPException(
            status_code=503,
            detail="Sheet music is being made for others; try again in a moment",
            headers={"Retry-After": str(BACKGROUND_RETRY_AFTER if background else BUSY_RETRY_AFTER)},
        ) from None
    except sheet_music.SheetMusicError as error:
        raise HTTPException(status_code=422, detail={"message": str(error), "error_code": error.code}) from error
    finally:
        if busy is not None:
            await run_in_threadpool(redis.delete, busy)
    return await answer(request, content, title, musicxml)
