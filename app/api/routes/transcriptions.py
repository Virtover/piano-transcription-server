import json
import math
import shutil
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, HttpUrl, StringConstraints
from redis import Redis

from app import clips, disk, job_limits, job_storage, lyrics, maintenance, variants, video_check, video_info
from app.job_storage import StorageUnavailable, delete_job_files
from app.maintenance import NoticeResponse
from app.config import settings
from app.billing import Billing, transcription_cost, InsufficientMinutes
from app.api.routes import sheet_music as sheet_music_routes
from app.api.routes.billing import check_client, check_video, checked_clip, ensure_accepting, ensure_allowed_length
from app.auth import AuthenticatedUser, current_user
from app.media import UnsupportedMedia, probe_audio
from app.outsource import routing
from app.worker.tasks import (
    ENSEMBLE,
    UPLOAD_FILE_NAME,
    cancel_job,
    job_key,
    record_job,
    send_job,
)


# A placeholder for a job being uploaded or checked expires after this, in
# case the API stops before the job is queued.
PLACEHOLDER_TTL = 60 * 60
# Job IDs derived from a user and an Idempotency-Key.
SUBMISSION_NAMESPACE = uuid.UUID("5d0c2f8e-3a51-4f6b-9a8e-7c1b2d4e6f10")
IDEMPOTENCY_KEY_MAX_LENGTH = 200
# Statuses of a submission that has not been queued yet.
PLACEHOLDER_STATUSES = {"preparing", "uploading"}


router = APIRouter(
    prefix="/transcriptions",
    tags=["transcriptions"],
)

redis = Redis.from_url(
    settings.service.redis_url,
    decode_responses=True,
    **settings.service.redis_options(),
)
billing = Billing()
transcription_submissions_enabled = False


def enable_transcription_submissions() -> None:
    global transcription_submissions_enabled
    transcription_submissions_enabled = True


# piano: Transkun, for recordings of a piano; ensemble: dettato, every
# instrument as its own track, plus drums. transcription and arrangement are
# their names from before ensemble jobs replaced piano arrangements, which
# older apps still send; a job's status answers in the words it was asked in.
Mode = Literal["piano", "ensemble", "transcription", "arrangement"]
ENSEMBLE_MODES = ("ensemble", "arrangement")
# Arrangements once had styles; older apps still send one. Accepted and ignored.
Style = Annotated[str, StringConstraints(max_length=32)]
# A result's MIDI files (app.variants): raw, the transcription itself, and an
# ensemble job's piano levels.
Variant = Literal["raw", "full", "advanced", "intermediate", "easy", "beginner"]
assert set(Variant.__args__) == set(variants.ORDER)
VARIANT_UNAVAILABLE = "variant_unavailable"
LYRICS_UNAVAILABLE = "lyrics_unavailable"


class CreateTranscriptionRequest(BaseModel):
    source_url: HttpUrl
    # piano (the default) or ensemble; see Mode.
    mode: Mode = "transcription"
    # Ignored: arrangements once had styles.
    style: Style | None = None
    # Only this part of the video, in seconds from its start; see app.clips.
    # Either may be left out: from the start, or to the end.
    start_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    end_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class CreateTranscriptionResponse(BaseModel):
    job_id: str
    status: str
    minutes: int | None = None


class TranscriptionMetadataResponse(BaseModel):
    title: str
    author: str | None = None
    channel: str | None = None
    channel_id: str | None = None
    channel_url: str | None = None
    upload_date: str | None = None
    duration: float | None = None
    thumbnail: HttpUrl | None = None
    webpage_url: HttpUrl | None = None
    view_count: int | None = None
    like_count: int | None = None


class DeveloperJobDetails(BaseModel):
    """What happened to a job, shown only to a developer's account."""
    duration_seconds: float | None = None
    # What the job would have cost; a developer is never charged.
    cost_minutes: int | None = None
    outsourced: bool = False
    requeue_reason: str | None = None
    queued_at: float | None = None
    created_at: int | None = None
    started_at: int | None = None
    finished_at: int | None = None


class TranscriptionStatusResponse(BaseModel):
    job_id: str
    status: str
    progress: float = Field(ge=0, le=1)
    title: str | None = None
    metadata: TranscriptionMetadataResponse | None = None
    error: str | None = None
    # A stable code for the error, for clients to act on; see docs/api.md.
    error_code: str | None = None
    minutes: int | None = None
    # Where the model runs: local or remote. Absent for jobs queued before
    # outsourcing existed.
    backend: str | None = None
    # The mode as the submission named it (see Mode).
    mode: Mode = "transcription"
    # Always None: arrangements once had styles.
    style: str | None = None
    # The part transcribed, when the request asked for one; end_seconds is
    # None for "to the end".
    start_seconds: float | None = None
    end_seconds: float | None = None
    # A planned server restart or shutdown, if one is pending.
    maintenance: NoticeResponse | None = None
    # The MIDI files GET /{job_id}/midi?variant= returns, once completed: in
    # the order of app.variants.ORDER, raw always last. Empty before then.
    variants: list[str] = []
    # Whether GET /{job_id}/lyrics has the video's lyrics, once completed.
    lyrics: bool = False
    # Only for a developer's account.
    developer: DeveloperJobDetails | None = None


def _number(value: str | None, kind=float):
    try:
        return kind(float(value)) if value else None
    except ValueError:
        return None


def developer_details(job_id: str, job: dict[str, str]) -> DeveloperJobDetails:
    record = billing.read(
        "SELECT created_at, started_at, finished_at FROM job_diagnostics WHERE job_id = ?",
        (job_id,),
    )
    times = dict(record[0]) if record else {}
    return DeveloperJobDetails(
        duration_seconds=_number(job.get("duration")),
        cost_minutes=_number(job.get("full_cost"), int),
        outsourced=job.get("outsourced") == "1",
        requeue_reason=job.get("requeue_reason"),
        queued_at=_number(job.get("queued_at")),
        **times,
    )


def current_user_balance(user_id: str | None) -> int | None:
    if not settings.billing.enabled or not user_id:
        return None
    billing.renew_monthly_minutes(user_id)
    return billing.get_balance(user_id)


def require_job_owner(job: dict[str, str], authenticated_user_id: str | None) -> None:
    if settings.billing.enabled and job.get("user_id") != authenticated_user_id:
        raise HTTPException(status_code=404, detail="Transcription job not found")


def ensure_submissions_enabled() -> None:
    if not transcription_submissions_enabled:
        raise HTTPException(
            status_code=503,
            detail="The transcription server is still starting",
            headers={"Retry-After": "10"},
        )


def ensure_storage_room(need: int = 0) -> None:
    """Refuse a submission while the data disk has less than
    MIN_FREE_DISK_GIB free beside need more bytes (app/disk.py): it fills up
    less, and the jobs it holds can finish. Nothing is reserved or charged."""
    if not disk.room_for(need):
        raise HTTPException(
            status_code=503,
            detail={"message": str(disk.StorageFull()), "error_code": disk.STORAGE_FULL},
            headers={"Retry-After": "300"},
        )


def ensure_no_maintenance_pending() -> None:
    """Refuse a job that would not finish before a planned restart or
    shutdown. Nothing is reserved or charged."""
    notice = maintenance.refusal(redis, routing.estimated_job_seconds(redis))
    if notice is None:
        return
    response = notice.as_response()
    paused = (
        "new transcriptions are paused until it is back"
        if notice.action == "restart"
        else "new transcriptions are paused"
    )
    retry_after = notice.retry_after()
    raise HTTPException(
        status_code=503,
        detail={"message": f"{response.message}; {paused}", "maintenance": response.model_dump()},
        headers={"Retry-After": str(retry_after)} if retry_after is not None else None,
    )


def max_length_seconds(user_id: str | None = None) -> float | None:
    from app.api.routes.billing import max_video_minutes

    minutes = max_video_minutes(user_id)
    return minutes * 60 if minutes else None


class SubmissionExists(Exception):
    """A job with this ID already exists: the same submission was sent again."""


def submission_job_id(user_id: str, idempotency_key: str | None) -> str:
    """A new job ID, or with an Idempotency-Key the same ID every time this
    user sends that key, so a retried submission finds its first job."""
    if idempotency_key is None:
        return str(uuid.uuid4())
    if not 0 < len(idempotency_key) <= IDEMPOTENCY_KEY_MAX_LENGTH or not idempotency_key.isprintable():
        raise HTTPException(
            status_code=422,
            detail=f"Idempotency-Key must be 1 to {IDEMPOTENCY_KEY_MAX_LENGTH} printable characters",
        )
    return str(uuid.uuid5(SUBMISSION_NAMESPACE, f"{user_id}\n{idempotency_key}"))


def earlier_submission(job_id: str, user: AuthenticatedUser | None) -> CreateTranscriptionResponse | None:
    """The response for a submission sent again with the same
    Idempotency-Key: its job, without queuing or charging anything again.
    None when there was no earlier submission, or it failed before queuing."""
    job = redis.hgetall(job_key(job_id))
    if job.get("status") in PLACEHOLDER_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="This submission is still being checked or uploaded; try again shortly",
            headers={"Retry-After": "5"},
        )
    if job:
        return CreateTranscriptionResponse(
            job_id=job_id,
            status=job.get("status", "unknown"),
            minutes=current_user_balance(user.user_id if user else None),
        )
    if billing.job_seen(job_id):
        raise HTTPException(
            status_code=409,
            detail="This submission was already processed and its result has expired; "
            "send a new Idempotency-Key to transcribe it again",
        )
    return None


def hold_place(job_id: str, user_id: str, status: str) -> None:
    """Store a placeholder for a job that is not queued yet and count it
    against the job limits. The placeholder expires if the API stops first.
    Raises SubmissionExists if the job already exists."""
    key = job_key(job_id)
    # A developer tests with many jobs at once; the total still applies.
    # Asked before anything is stored, so a database that cannot be reached
    # leaves no placeholder behind to refuse the retry.
    per_user = not billing.is_developer(user_id)
    # Heavy use of an unlimited plan: one job at a time, never refused for use.
    heavy = per_user and billing.unlimited_heavy_use(user_id)
    # Claimed atomically, so two copies of a submission cannot both queue it.
    if not redis.hsetnx(key, "status", status):
        raise SubmissionExists()
    redis.hset(key, "user_id", user_id)
    redis.expire(key, PLACEHOLDER_TTL)
    try:
        job_limits.acquire(redis, job_id, user_id, job_key, per_user=per_user, heavy_use=heavy)
    except job_limits.TooManyJobs as error:
        redis.delete(key)
        raise HTTPException(status_code=429, detail=str(error), headers={"Retry-After": "60"}) from error


def claim_submission(job_id: str, user: AuthenticatedUser | None, status: str) -> CreateTranscriptionResponse | None:
    """Hold the place of a new submission. Returns the earlier job instead
    when the same submission arrived at the same time."""
    try:
        hold_place(job_id, user.user_id if user else "anonymous", status)
    except SubmissionExists:
        # The same submission arrived twice at once.
        earlier = earlier_submission(job_id, user)
        if earlier is None:
            raise HTTPException(
                status_code=409,
                detail="This submission is being sent twice at once; try again shortly",
                headers={"Retry-After": "5"},
            ) from None
        return earlier
    return None


IDEMPOTENCY_KEY = Header(
    default=None,
    alias="Idempotency-Key",
    description="A unique ID the client chooses for this submission and sends again when retrying it. "
    "A retry then returns the first job instead of queuing and charging a second one.",
)


def give_back_place(job_id: str, user_id: str) -> None:
    redis.delete(job_key(job_id))
    job_limits.release(redis, job_id, user_id)


def ensure_minimum_balance(user: AuthenticatedUser | None) -> None:
    """Refuse a user who could not pay for even the shortest job, before
    their upload is read."""
    if user is None or billing.is_developer(user.user_id):
        return
    billing.renew_monthly_minutes(user.user_id, user.email)
    required = transcription_cost(0)
    if billing.get_balance(user.user_id) < required:
        raise HTTPException(
            status_code=402,
            detail={
                "message": "Insufficient transcription minutes",
                "error_code": "insufficient_minutes",
                "required_minutes": required,
            },
        )


# Its value from before ensemble jobs replaced piano arrangements: apps act on it.
ENSEMBLE_UNAVAILABLE = "arrangement_unavailable"


def mode_fields(mode: str, style: str | None = None) -> dict[str, str]:
    """The job fields of a submission's mode, after checking that it can
    run. An ensemble job (stored as an arrangement) needs WORKER_ENSEMBLE,
    and somewhere to run: a live worker that takes them, or RunPod. Without
    any live worker it is queued, as a transcription is, for when one
    starts. style is ignored. mode_name keeps the submission's own word for
    the mode, which its status answers with."""
    if mode not in ENSEMBLE_MODES:
        return {"mode_name": mode} if mode == "piano" else {}
    if not settings.worker.ensemble:
        raise HTTPException(
            status_code=409,
            detail={"message": "Ensemble transcriptions are off on this server", "error_code": ENSEMBLE_UNAVAILABLE},
        )
    if not routing.outsourcing_enabled():
        live, taking = routing.ensemble_workers(redis)
        if live and not taking:
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "No worker of this server has room for ensemble transcriptions",
                    "error_code": ENSEMBLE_UNAVAILABLE,
                },
            )
    return {"mode": ENSEMBLE, "mode_name": mode}


def clip_job(duration: float, clip: clips.Clip | None, fields: dict[str, str]) -> tuple[float, dict[str, str]]:
    """The duration a job is charged for and transcribes, and its fields,
    with a clip: only the clip's length, and where it lies."""
    if clip is None:
        return duration, fields
    return clip.length(duration), {**fields, **clip.fields(), "source_duration": str(duration)}


def current_notice() -> NoticeResponse | None:
    notice = maintenance.current(redis)
    return notice.as_response() if notice else None


def queue_job(
    job_id: str,
    user: AuthenticatedUser | None,
    duration: float,
    fields: dict[str, str],
    arguments: tuple[Any, ...] = (),
    options: dict[str, Any] | None = None,
    backend: routing.Backend | None = None,
) -> CreateTranscriptionResponse:
    """Reserve the job's cost, store it as queued, choose the local or
    remote backend unless one is given, and hand it to that backend's queue."""
    ensure_no_maintenance_pending()
    ensure_storage_room()
    current_user = user.user_id if user else "anonymous"
    email = user.email if user else None
    cost = transcription_cost(duration)
    if email:
        billing.renew_monthly_minutes(current_user, email)
    current_user_balance(current_user)
    try:
        current_balance = billing.reserve(current_user, job_id, cost, email)
    except InsufficientMinutes as error:
        raise HTTPException(
            status_code=402,
            detail={
                "message": "Insufficient transcription minutes",
                "error_code": "insufficient_minutes",
                "required_minutes": cost,
            },
        ) from error

    redis.hset(
        job_key(job_id),
        mapping={
            "status": "queued",
            # For the oldest-wait metric.
            "queued_at": str(time.time()),
            "progress": "0.0",
            "user_id": current_user,
            "duration": str(duration),
            "full_cost": str(cost),
            **fields,
        },
    )
    # Queued jobs do not expire; an upload placeholder had a TTL.
    redis.persist(job_key(job_id))
    if backend is None:
        # From the stored job, which an administrator's requeue keeps.
        ensemble = redis.hget(job_key(job_id), "mode") == ENSEMBLE
        # Heavy use of an unlimited plan never runs up the provider's bill.
        outsource = not billing.unlimited_heavy_use(current_user)
        backend = routing.choose_backend(redis, job_id, ensemble, outsource=outsource)
        local_only = not outsource
    else:
        routing.mark_active(redis, backend, job_id)
        # An administrator's choice: never moved to RunPod (tasks.may_outsource).
        local_only = backend == "local"
    redis.hset(job_key(job_id), mapping={"backend": backend, "local_only": "1" if local_only else ""})

    try:
        send_job(job_id, backend, *arguments, **(options or {}))
    except Exception as error:
        routing.mark_finished(redis, backend, job_id)
        redis.delete(job_key(job_id))
        billing.release(job_id)
        raise HTTPException(
            status_code=503,
            detail="The transcription worker is unavailable",
        ) from error
    record_job(job_id)

    return CreateTranscriptionResponse(
        job_id=job_id,
        status="queued",
        minutes=current_balance,
    )


@router.post(
    "",
    response_model=CreateTranscriptionResponse,
    status_code=202,
)
def create_transcription(
    request: CreateTranscriptionRequest,
    connection: Request,
    user: AuthenticatedUser | None = Depends(current_user),
    idempotency_key: str | None = IDEMPOTENCY_KEY,
):
    ensure_submissions_enabled()
    user_id = user.user_id if user else "anonymous"
    job_id = submission_job_id(user_id, idempotency_key)
    # A retry gets its job even if new submissions are refused meanwhile.
    if idempotency_key is not None and (earlier := earlier_submission(job_id, user)) is not None:
        return earlier
    ensure_no_maintenance_pending()
    modes = mode_fields(request.mode, request.style)
    ensure_accepting(user_id, link=True, source_url=str(request.source_url))
    # The place is held during the video check too, which runs yt-dlp.
    earlier = claim_submission(job_id, user, "preparing")
    if earlier is not None:
        return earlier
    try:
        return submit_link(
            job_id,
            str(request.source_url),
            user,
            fields=modes,
            clip=(request.start_seconds, request.end_seconds),
            client=check_client(connection, user),
        )
    except BaseException:
        give_back_place(job_id, user_id)
        delete_job_files(job_id)
        raise


STORAGE_UNAVAILABLE = "Job storage is unavailable; try again shortly"


def keep_job_file(job_id: str, path: Path) -> None:
    """Keep a file of the job for whichever worker takes it."""
    try:
        job_storage.storage().save(job_id, path)
    except StorageUnavailable as error:
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from error


def submit_link(
    job_id: str,
    source_url: str,
    user: AuthenticatedUser | None,
    backend: routing.Backend | None = None,
    fields: dict[str, str] | None = None,
    clip: tuple[float | None, float | None] = (None, None),
    client: str | None = None,
) -> CreateTranscriptionResponse:
    """Check a video link and queue it, for a job whose place is held, with
    fields such as its mode, and only the clip's part of it if one is given.
    client, the sender's (check_client), counts the link if it fails."""
    video = check_video(source_url, user.user_id if user else None, client)
    # Checked against the video's length before anything is saved.
    duration, fields = clip_job(video.duration, checked_clip(*clip, video.duration), fields or {})
    # The worker downloads with this info instead of asking the site again;
    # not with a node's answer, which holds only the length and metadata.
    if not video.info.get(video_check.DELEGATED_MARK):
        folder = job_storage.storage().workspace(job_id)
        try:
            keep_job_file(job_id, video_info.save_video_info(folder, video.info, video.checked_at))
        finally:
            # Freed before the job is queued, so it cannot remove what a
            # worker on this machine fetched.
            job_storage.storage().release(folder)
    fields = {**fields, "source_url": source_url}
    # The caption track the worker's download writes for the lyrics.
    track = lyrics.track_of(video.info, bool(video.info.get(video_check.DELEGATED_MARK)))
    if settings.worker.lyrics and track is not None:
        fields[lyrics.JOB_FIELD] = track.field()
    # Clients see the title while the job waits; the download updates it.
    metadata = video_info.video_metadata(video.info, source_url)
    if metadata["title"]:
        fields.update(title=metadata["title"], metadata=json.dumps(metadata))
    return queue_job(job_id, user, duration, fields, (source_url,), backend=backend)


def title_from_filename(filename: str) -> str:
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(character for character in name if character.isprintable()).strip()
    title = name.rsplit(".", 1)[0].strip() if "." in name[1:] else name
    return title[:200] or "Uploaded file"


@router.post(
    "/upload",
    response_model=CreateTranscriptionResponse,
    status_code=202,
)
async def upload_transcription(
    request: Request,
    filename: str = Query(
        min_length=1,
        max_length=255,
        description="Original file name; used as the transcription title.",
    ),
    mode: Mode = Query("transcription", description="piano (the default), or ensemble: every instrument as its own track."),
    style: str | None = Query(None, max_length=32, description="Ignored; arrangements once had styles."),
    start_seconds: float | None = Query(
        None, ge=0, allow_inf_nan=False, description="Transcribe only from here, in seconds from the start."
    ),
    end_seconds: float | None = Query(
        None, gt=0, allow_inf_nan=False, description="Transcribe only up to here, in seconds from the start."
    ),
    user: AuthenticatedUser | None = Depends(current_user),
    idempotency_key: str | None = IDEMPOTENCY_KEY,
):
    """Transcribe an audio or video file sent as the raw request body, or
    only a part of it."""
    ensure_submissions_enabled()
    user_id = user.user_id if user else "anonymous"
    job_id = submission_job_id(user_id, idempotency_key)
    # Answered before the body is read: a retried upload is not stored twice.
    if idempotency_key is not None:
        earlier = await run_in_threadpool(earlier_submission, job_id, user)
        if earlier is not None:
            return earlier
    ensure_no_maintenance_pending()
    modes = await run_in_threadpool(mode_fields, mode, style)
    await run_in_threadpool(ensure_accepting, user.user_id if user else "anonymous", False)

    size_limit = (
        int(settings.limits.max_upload_size_mb * 1024**2)
        if settings.limits.max_upload_size_mb is not None
        else None
    )
    too_large = HTTPException(
        status_code=413,
        detail=f"The file exceeds the {settings.limits.max_upload_size_mb:g} MB upload limit"
        if settings.limits.max_upload_size_mb is not None
        else "The uploaded file exceeds the configured limit",
    )
    content_length = request.headers.get("content-length", "")
    if size_limit is not None and content_length.isdigit() and int(content_length) > size_limit:
        raise too_large
    # Before the body is read: an upload that would fill the disk is refused whole.
    ensure_storage_room(int(content_length) if content_length.isdigit() else 0)
    await run_in_threadpool(ensure_minimum_balance, user)

    job_dir = job_storage.storage().workspace(job_id)
    upload_path = job_dir / UPLOAD_FILE_NAME
    title = title_from_filename(filename)

    # The placeholder keeps the cleanup service from removing the directory
    # during the upload, and counts the upload against the job limits.
    earlier = await run_in_threadpool(claim_submission, job_id, user, "uploading")
    if earlier is not None:
        return earlier
    try:
        job_dir.mkdir(parents=True, exist_ok=True)
        size = 0
        with upload_path.open("wb") as file:
            async for chunk in request.stream():
                size += len(chunk)
                if size_limit is not None and size > size_limit:
                    raise too_large
                file.write(chunk)
        if size == 0:
            raise HTTPException(status_code=422, detail="The uploaded file is empty")

        try:
            # Measured by decoding, not read from the header, which can understate it.
            uploader = user.user_id if user else None
            duration = await run_in_threadpool(probe_audio, upload_path, True, max_length_seconds(uploader))
        except UnsupportedMedia as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        ensure_allowed_length(duration, uploader)
        duration, fields = clip_job(
            duration,
            checked_clip(start_seconds, end_seconds, duration),
            {**modes, "source": "upload", "title": title, "upload_title": title},
        )
        await run_in_threadpool(keep_job_file, job_id, upload_path)
        # Before the job is queued, as for a link.
        job_storage.storage().release(job_dir)

        return await run_in_threadpool(
            queue_job,
            job_id,
            user,
            duration,
            fields,
            (),
            {"upload_title": title},
        )
    except BaseException:
        give_back_place(job_id, user_id)
        shutil.rmtree(job_dir, ignore_errors=True)
        await run_in_threadpool(delete_job_files, job_id)
        raise


@router.get(
    "/{job_id}",
    response_model=TranscriptionStatusResponse,
)
def get_transcription(
    job_id: str,
    user: AuthenticatedUser | None = Depends(current_user),
):
    job = redis.hgetall(job_key(job_id))

    if not job:
        raise HTTPException(
            status_code=404,
            detail="Transcription job not found",
        )
    require_job_owner(job, user.user_id if user else None)

    try:
        progress = float(job.get("progress", 0))
    except ValueError:
        progress = 0

    metadata = None
    if job.get("metadata"):
        try:
            metadata = TranscriptionMetadataResponse(**json.loads(job["metadata"]))
        except (TypeError, ValueError):
            metadata = None

    return TranscriptionStatusResponse(
        job_id=job_id,
        status=job.get("status", "unknown"),
        progress=max(0, min(1, progress)),
        title=job.get("title"),
        metadata=metadata,
        error=job.get("error"),
        error_code=job.get("error_code"),
        minutes=current_user_balance(job.get("user_id")),
        backend=job.get("backend"),
        mode=job_mode_name(job),
        style=None,
        **clip_times(job),
        maintenance=current_notice(),
        variants=variants.job_variants(job) if job.get("status") == "completed" else [],
        lyrics=has_lyrics(job),
        developer=developer_details(job_id, job) if billing.is_developer(job.get("user_id")) else None,
    )


@router.delete(
    "/{job_id}",
    response_model=CreateTranscriptionResponse,
)
def cancel_transcription(
    job_id: str,
    user: AuthenticatedUser | None = Depends(current_user),
):
    job = redis.hgetall(job_key(job_id))
    if not job:
        raise HTTPException(
            status_code=404,
            detail="Transcription job not found",
        )
    require_job_owner(job, user.user_id if user else None)

    status = cancel_job(job_id)
    if status is None:
        raise HTTPException(
            status_code=404,
            detail="Transcription job not found",
        )
    if status not in {"queued", "processing", "cancelled"}:
        raise HTTPException(
            status_code=409,
            detail="Transcription is not running",
        )
    return CreateTranscriptionResponse(
        job_id=job_id,
        status="cancelled",
        minutes=current_user_balance(job.get("user_id")),
    )


@router.get("/{job_id}/midi")
def get_midi(
    job_id: str,
    variant: Variant | None = Query(
        None,
        description="Which MIDI file: raw (the transcription itself), or a piano version full, advanced, "
        "intermediate, easy, or beginner. By default full for an ensemble job, raw for a piano job.",
    ),
    user: AuthenticatedUser | None = Depends(current_user),
):
    job = redis.hgetall(job_key(job_id))

    if not job:
        raise HTTPException(
            status_code=404,
            detail="Transcription job not found",
        )
    require_job_owner(job, user.user_id if user else None)

    if job.get("status") != "completed":
        raise HTTPException(
            status_code=409,
            detail="Transcription is not completed",
        )

    path = job.get("result")

    if not path:
        raise HTTPException(
            status_code=500,
            detail="Result path missing",
        )

    ensemble = job.get("mode") == ENSEMBLE
    variant = variant or variants.default_variant(job, ensemble)
    if variant not in variants.job_variants(job):
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"This transcription has no {variant} version",
                "error_code": VARIANT_UNAVAILABLE,
            },
        )
    filename = result_filename(job, variant)
    name = variants.file_name(variant)

    key = job_storage.s3_key(path)
    if key is not None:
        # Only the job's own result: a worker, which may write jobs, cannot
        # point a user at another object of the bucket.
        if key != job_storage.S3JobStorage.key(job_id, job_storage.RESULT_FILE_NAME):
            raise HTTPException(status_code=500, detail="Invalid result path")
        try:
            bucket, key = job_storage.stored_result(path)
            # A level is kept beside the result, under its fixed name.
            key = job_storage.S3JobStorage.key(job_id, name)
            # The API sends the file, as with job files on one machine: from
            # the hub's bucket, which only the hub and its nodes reach, and
            # with RESULT_DOWNLOAD=api.
            if not bucket.links or settings.limits.result_download == "api":
                body = bucket.read_result(key)
                if body is None:
                    raise HTTPException(status_code=404, detail="MIDI result is no longer available")
                return Response(
                    body,
                    media_type="audio/midi",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                )
            # A signed link to the bucket: the file does not pass through the API.
            if not bucket.result_exists(key):
                raise HTTPException(status_code=404, detail="MIDI result is no longer available")
            return RedirectResponse(bucket.result_link(key, filename), status_code=307)
        except StorageUnavailable as error:
            raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from error

    result_path = Path(path)
    # The job's own folder, not anywhere under the data volume.
    data_root = job_storage.job_dir(job_id).resolve()

    try:
        result_path.resolve().relative_to(data_root)
    except ValueError as error:
        raise HTTPException(
            status_code=500,
            detail="Invalid result path",
        ) from error
    # A level is kept beside the result, under its fixed name.
    result_path = result_path.parent / name

    if not result_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="MIDI result is no longer available",
        )

    return FileResponse(
        result_path,
        media_type="audio/midi",
        filename=filename,
    )


@router.get("/{job_id}/sheet-music")
async def get_sheet_music(
    request: Request,
    job_id: str,
    variant: Variant | None = Query(
        None,
        description="Which level, as for the MIDI file; by default the job's default download.",
    ),
    format: Literal["json", "musicxml"] = Query("json", description="json: the score to draw; musicxml: a file."),
    user: AuthenticatedUser | None = Depends(current_user),
):
    """Sheet music of one of a finished job's MIDI files, for its owner: made
    from the file the job stored, outside the user's sheet music limits
    (sheet_music_routes.job_sheet_music), so a new song's levels come with it."""
    job = await run_in_threadpool(redis.hgetall, job_key(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Transcription job not found")
    require_job_owner(job, user.user_id if user else None)
    if job.get("status") != "completed":
        raise HTTPException(status_code=409, detail="Transcription is not completed")
    variant = variant or variants.default_variant(job, job.get("mode") == ENSEMBLE)
    if variant not in variants.job_variants(job):
        raise HTTPException(
            status_code=404,
            detail={"message": f"This transcription has no {variant} version", "error_code": VARIANT_UNAVAILABLE},
        )
    try:
        return await sheet_music_routes.job_sheet_music(
            request, job_id, lambda: variant_bytes(job_id, job, variant), job.get("title") or None,
            format == "musicxml", (lambda: chart_lyrics(job_id, job)) if has_lyrics(job) else None,
        )
    except StorageUnavailable as error:
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from error


def has_lyrics(job: dict[str, str]) -> bool:
    return job.get("status") == "completed" and job.get(lyrics.STORED_FIELD) == "1"


@router.get("/{job_id}/lyrics")
def get_lyrics(
    job_id: str,
    user: AuthenticatedUser | None = Depends(current_user),
):
    """The lyrics of a finished video link's job, from the video's captions
    (app.lyrics), for its owner only: they are the uploader's text."""
    job = redis.hgetall(job_key(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Transcription job not found")
    require_job_owner(job, user.user_id if user else None)
    if job.get("status") != "completed":
        raise HTTPException(status_code=409, detail="Transcription is not completed")
    missing = HTTPException(
        status_code=404,
        detail={"message": "This transcription has no lyrics", "error_code": LYRICS_UNAVAILABLE},
    )
    if not has_lyrics(job):
        raise missing
    try:
        data = stored_file_bytes(job_id, job, variants.LYRICS_FILE_NAME, lyrics.MAX_LYRICS_BYTES)
    except StorageUnavailable as error:
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE) from error
    document = lyrics.read_lyrics(data) if data is not None else None
    if document is None:
        raise missing
    return document


def chart_lyrics(job_id: str, job: dict[str, str]) -> list[tuple[float, float, str]] | None:
    """A job's lyric lines as (start, end, text), in the stored order (the lyrics' own indices), for its chord
    chart; None without lyrics. A line that is not one keeps its place as (NaN, NaN, "")."""
    data = stored_file_bytes(job_id, job, variants.LYRICS_FILE_NAME, lyrics.MAX_LYRICS_BYTES)
    document = lyrics.read_lyrics(data) if data is not None else None
    if document is None:
        return None
    lines = []
    for line in document["lines"][:lyrics.MAX_LINES]:
        line = line if isinstance(line, dict) else {}
        start, end, text = line.get("start"), line.get("end"), line.get("text")
        number = (int, float)
        if not isinstance(start, number) or isinstance(start, bool):
            start = math.nan
        if not isinstance(end, number) or isinstance(end, bool):
            end = start
        lines.append((float(start), float(end), text[:lyrics.MAX_LINE_CHARS] if isinstance(text, str) else ""))
    return lines


def stored_file_bytes(job_id: str, job: dict[str, str], name: str, limit: int) -> bytes | None:
    """A file kept beside the job's result, found as get_midi finds it: only
    the job's own; None when it is gone or larger than limit."""
    path = job.get("result")
    if not path:
        raise HTTPException(status_code=500, detail="Result path missing")
    key = job_storage.s3_key(path)
    if key is not None:
        if key != job_storage.S3JobStorage.key(job_id, job_storage.RESULT_FILE_NAME):
            raise HTTPException(status_code=500, detail="Invalid result path")
        bucket, _ = job_storage.stored_result(path)
        body = bucket.read_result(job_storage.S3JobStorage.key(job_id, name))
        return body if body is not None and len(body) <= limit else None
    result_path = Path(path)
    try:
        result_path.resolve().relative_to(job_storage.job_dir(job_id).resolve())
    except ValueError as error:
        raise HTTPException(status_code=500, detail="Invalid result path") from error
    file = result_path.parent / name
    try:
        if file.stat().st_size > limit:
            return None
        return file.read_bytes()
    except OSError:
        return None


def variant_bytes(job_id: str, job: dict[str, str], variant: str) -> bytes:
    """A variant's bytes, found as get_midi finds it: only the job's own file,
    beside its result. A file larger than sheet music takes is never read."""
    path = job.get("result")
    if not path:
        raise HTTPException(status_code=500, detail="Result path missing")
    name = variants.file_name(variant)
    key = job_storage.s3_key(path)
    if key is not None:
        if key != job_storage.S3JobStorage.key(job_id, job_storage.RESULT_FILE_NAME):
            raise HTTPException(status_code=500, detail="Invalid result path")
        bucket, _ = job_storage.stored_result(path)
        body = bucket.read_result(job_storage.S3JobStorage.key(job_id, name))
        if body is None:
            raise HTTPException(status_code=404, detail="MIDI result is no longer available")
        return body
    result_path = Path(path)
    try:
        result_path.resolve().relative_to(job_storage.job_dir(job_id).resolve())
    except ValueError as error:
        raise HTTPException(status_code=500, detail="Invalid result path") from error
    file = result_path.parent / name
    try:
        size = file.stat().st_size
    except OSError:
        raise HTTPException(status_code=404, detail="MIDI result is no longer available") from None
    limit = sheet_music_routes.sheet_music.MAX_MIDI_BYTES
    if size > limit:
        raise sheet_music_routes.sheet_music.SheetMusicError(f"The MIDI file is larger than {limit // 1024} KB")
    return file.read_bytes()


def clip_times(job: dict[str, str]) -> dict[str, float | None]:
    clip = clips.stored_clip(job)
    return {} if clip is None else {"start_seconds": clip.start, "end_seconds": clip.end}


def job_mode_name(job: dict[str, str]) -> str:
    """The job's mode in the submission's words: piano or ensemble, or, for
    jobs submitted with the older names or before mode_name was stored,
    transcription or arrangement."""
    name = job.get("mode_name")
    if job.get("mode") == ENSEMBLE:
        return name if name in ENSEMBLE_MODES else "arrangement"
    return name if name == "piano" else "transcription"


def result_filename(job: dict[str, str], variant: str = variants.RAW) -> str:
    """<mode>-<variant>.mid, such as ensemble-full.mid or piano-easy.mid;
    a piano job's raw result keeps its name from before levels, <mode>.mid.
    Only the server's fixed words."""
    if job.get("mode") != ENSEMBLE and variant == variants.RAW:
        return f"{job_mode_name(job)}.mid"
    return f"{job_mode_name(job)}-{variant}.mid"