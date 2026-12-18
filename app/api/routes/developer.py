"""What a developer's account sees of the server: the live state of its
queues and workers, for testing the app against it. Accounts become a
developer's in the admin web page or with `python -m app.admin user <who>
developer on`. Nothing here names another user, a path, or a host."""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from redis import Redis

from app import controls, developer_ads, job_limits, maintenance, metrics
from app.auth import AuthenticatedUser, current_user
from app.billing import Billing
from app.config import settings
from app.maintenance import NoticeResponse
from app.outsource import routing
from app.worker.tasks import job_key

router = APIRouter(prefix="/developer", tags=["developer"])
redis = Redis.from_url(settings.service.redis_url, decode_responses=True, **settings.service.redis_options())
billing = Billing()


class Workers(BaseModel):
    count: int
    capacity: int
    # Workers that take ensemble jobs.
    ensemble: int
    # The same, by its name from when ensemble jobs were piano arrangements,
    # which older apps read.
    arranging: int
    average_job_seconds: float | None = None


class Backend(BaseModel):
    waiting: int
    running: int
    oldest_wait_seconds: float


class ServerStateResponse(BaseModel):
    # Jobs waiting or running, against MAX_ACTIVE_JOBS.
    active_jobs: int
    max_active_jobs: int | None = None
    # local: this server's GPUs; remote: RunPod, when outsourcing is on.
    backends: dict[str, Backend]
    outsourcing: bool
    workers: Workers | None = None
    # Whether ensemble jobs are on (WORKER_ENSEMBLE).
    ensemble: bool
    # The same, for older apps.
    arrangement: bool
    paused: bool
    links_off: bool
    maintenance: NoticeResponse | None = None


def require_developer(user: AuthenticatedUser | None = Depends(current_user)) -> AuthenticatedUser:
    if user is None or not billing.is_developer(user.user_id):
        raise HTTPException(status_code=403, detail="Only for developer accounts")
    return user


@router.get("/server", response_model=ServerStateResponse)
def server_state(user: AuthenticatedUser = Depends(require_developer)) -> ServerStateResponse:
    active = sum(
        1
        for job_id in redis.smembers(job_limits.ALL_JOBS_KEY)
        if redis.hget(job_key(job_id), "status") in job_limits.ACTIVE_STATUSES
    )
    workers = routing.local_workers(redis)
    capacity, average = routing.local_capacity(redis)
    notice = maintenance.current(redis)
    return ServerStateResponse(
        active_jobs=active,
        max_active_jobs=settings.limits.max_active_jobs,
        backends=metrics.job_queues(redis),
        outsourcing=routing.outsourcing_enabled(),
        workers=Workers(
            count=len(workers),
            capacity=capacity,
            ensemble=sum(1 for worker in workers if worker["ensemble"]),
            arranging=sum(1 for worker in workers if worker["ensemble"]),
            average_job_seconds=average if any(worker["average_job_seconds"] for worker in workers) else None,
        ) if workers else None,
        ensemble=settings.worker.ensemble,
        arrangement=settings.worker.ensemble,
        paused=controls.paused(redis) is not None,
        links_off=controls.links_off(redis) is not None,
        maintenance=notice.as_response() if notice else None,
    )


class DeveloperAd(BaseModel):
    id: str
    product: str
    headline: str
    body: str
    cta: str
    # One of developer_ads.FONTS; random lets the app choose.
    font: str
    # Two #rrggbb colours for the banner, or None for random ones.
    colors: list[str] | None = None
    # One of developer_ads.ARTS: the app's own drawing, when there are no images.
    art: str
    # Image IDs, shown in turn; each from GET /api/developer/ads/images/{id}.
    images: list[str]


class DeveloperAdsResponse(BaseModel):
    version: int = 1
    ads: list[DeveloperAd]


@router.get("/ads", response_model=DeveloperAdsResponse)
def developer_ad_list(user: AuthenticatedUser = Depends(require_developer)) -> DeveloperAdsResponse:
    """The made-up ads a developer's app shows when idle, besides its own;
    stored from the admin web page (app.admin.ads)."""
    found = []
    for row in billing.developer_ads():
        item = developer_ads.from_row(row)
        # One no longer valid is left out; the admin listing shows it.
        if item is not None:
            found.append(DeveloperAd(**{name: item[name] for name in ("id", *developer_ads.CONTENT_FIELDS)}))
    return DeveloperAdsResponse(ads=found)


class AdToShow(BaseModel):
    # New for every request, so an app shows each once.
    id: str
    # stored: ad is an ID from GET /api/developer/ads, read afresh; app: one
    # of the app's own, by its drawing (developer_ads.APP_ADS).
    source: str
    ad: str


class AdToShowResponse(BaseModel):
    show: AdToShow | None = None


@router.get("/ads/show", response_model=AdToShowResponse)
def developer_ad_to_show(user: AuthenticatedUser = Depends(require_developer)) -> AdToShowResponse:
    """The ad an administrator asks developers' apps to show now, if any
    (app.admin.ads.show). Apps ask every few seconds while open."""
    show = controls.developer_ad_to_show(redis)
    return AdToShowResponse(show=AdToShow(**show) if show else None)


@router.get("/ads/images/{image_id}")
def developer_ad_image(image_id: str, user: AuthenticatedUser = Depends(require_developer)) -> Response:
    try:
        developer_ads.check_image_id(image_id)
    except developer_ads.InvalidAd:
        raise HTTPException(status_code=404, detail="No such image") from None
    found = billing.developer_ad_image(image_id)
    if found is None:
        raise HTTPException(status_code=404, detail="No such image")
    # Named by its SHA-256, so it never changes: the app keeps it.
    return Response(
        found[1],
        media_type=developer_ads.image_type(found[1]),
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            # Opened in a browser, it is only ever an image: no script, no plugin, no page.
            "Content-Security-Policy": "default-src 'none'; img-src 'self'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )
