import hmac
import math
import sqlite3
import logging
import threading
import time

from fastapi import FastAPI
from fastapi import HTTPException
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.requests import ClientDisconnect
from redis import Redis

from app import error_report, maintenance
from app import metrics as app_metrics
from app.auth import server_password_matches, server_password_required
from app.api.routes import transcriptions as transcription_routes
from app.api.routes.transcriptions import (
    enable_transcription_submissions,
    router,
)
from app.api.routes.account import router as account_router
from app.api.routes.announcements import router as announcements_router
from app.api.routes.billing import router as billing_router, server_info
from app.api.routes.developer import router as developer_router
from app.api.routes import sheet_music as sheet_music_routes
from app.api.routes.sheet_music import router as sheet_music_router
from app.api.routes.stripe import router as stripe_router
from app.config import ensure_valid, settings
from app import google_play, stripe_billing, stripe_prices
from app.google_play import sync_products
from app.worker.tasks import (
    ABANDONED_JOB_CHECK_INTERVAL,
    RECONCILE_AFTER,
    WORKER_STOPPED,
    cleanup_stored_jobs,
    fail_abandoned_jobs,
    outsource_stranded_jobs,
    reconcile_billing,
    recover_active_jobs,
    resend_stale_queued,
    settle_node_jobs,
)
from app import backups, cluster, disk, job_storage
from app.backups import run_backup
from app.billing import Billing
from app.leader import Leadership


logger = logging.getLogger(__name__)
# Set at startup. With several API replicas, only the leader runs the
# periodic tasks below; the others wait to take over.
leadership: Leadership | None = None


def wait_for_lead(leader: Leadership | None) -> None:
    if leader is not None:
        leader.wait()


def run_billing_backup() -> None:
    run_backup(Billing())


def backup_billing_database(leader: Leadership | None = None) -> None:
    if settings.database.backups == "provider":
        return
    while True:
        wait_for_lead(leader)
        try:
            run_billing_backup()
        except Exception:
            logger.exception("Could not back up billing database")
        time.sleep(settings.database.backup_interval)


def monitor_backup_health(leader: Leadership | None = None) -> None:
    """Warn when configured off-site backups fail or stop advancing."""
    if not settings.offsite.enabled or settings.database.backups == "provider":
        return
    interval = settings.database.backup_interval
    while True:
        time.sleep(interval)
        wait_for_lead(leader)
        try:
            state = backups.offsite_status(Billing())
            if state is None:
                continue
            if state["error"]:
                logger.error("Off-site backup copying is failing: %s", state["error"])
                continue
            # Measured from the newest local backup, not the clock: a machine
            # that slept made neither, and copies them again when it wakes.
            local = backups.local_backups(settings.database.backup_dir)
            newest = max(local) if local else None
            behind = None if newest is None else newest - (state["succeeded_at"] or 0)
            if behind is not None and behind > interval * 2:
                logger.error(
                    "Off-site backup copying has not succeeded for %.0f seconds of local backups", behind
                )
        except Exception:
            logger.exception("Could not monitor off-site backup health")


def watch_youtube_account(leader: Leadership | None = None) -> None:
    """Check daily, and soon after a start, that the YouTube account still
    signs in (app.youtube_account): the panel shows it, and the first
    failure is an error report."""
    from app import youtube_account

    while True:
        wait_for_lead(leader)
        try:
            youtube_account.check(transcription_routes.redis)
        except Exception:
            logger.exception("Could not check the YouTube account")
        time.sleep(youtube_account.CHECK_INTERVAL)


def watch_abandoned_jobs(leader: Leadership | None = None) -> None:
    """Fail and refund processing jobs whose worker stopped, for example
    after a crash, while the API keeps running, send to RunPod the queued
    jobs no live device can take, and settle the billing of jobs whose end
    was not settled, as when a worker crashed right after."""
    while True:
        time.sleep(ABANDONED_JOB_CHECK_INTERVAL)
        wait_for_lead(leader)
        try:
            fail_abandoned_jobs()
        except Exception:
            logger.exception("Could not check for abandoned jobs")
        try:
            resend_stale_queued()
        except Exception:
            logger.exception("Could not check for long-queued jobs")
        try:
            outsource_stranded_jobs()
        except Exception:
            logger.exception("Could not check for jobs no local device can take")
        try:
            reconcile_billing(min_age=RECONCILE_AFTER)
        except Exception:
            logger.exception("Could not settle the billing of ended jobs")


NODE_REQUESTS_INTERVAL = 2.0


def serve_cluster_nodes(leader: Leadership | None = None) -> None:
    """For a home cluster (app/cluster.py): publish what nodes need, the
    protocol and the settings, and settle the billing and record the
    diagnostics of the jobs nodes ended, which they only name. Without
    invited nodes it only publishes, which costs one write a while."""
    published = 0.0
    while True:
        wait_for_lead(leader)
        redis = transcription_routes.redis
        try:
            if time.monotonic() - published >= cluster.HUB_PUBLISH_INTERVAL:
                cluster.publish_hub(redis)
                published = time.monotonic()
            if cluster.has_nodes(redis):
                settle_node_jobs()
        except Exception:
            logger.exception("Could not serve the cluster's nodes")
        time.sleep(NODE_REQUESTS_INTERVAL)


def recover_after_takeover() -> None:
    """Run by a replica that gains the lead while running: the leader it
    followed crashed, or this replica restarted before the lead it held
    expired, so the startup recovery did not run."""
    recover_active_jobs(WORKER_STOPPED)
    reconcile_billing(min_age=RECONCILE_AFTER)


def clean_stored_jobs(leader: Leadership | None = None) -> None:
    """With job files in a bucket, delete expired jobs' files from it. The
    cleanup service cannot: it has no storage keys."""
    while True:
        wait_for_lead(leader)
        try:
            cleanup_stored_jobs()
        except Exception:
            logger.exception("Could not delete expired jobs' stored files")
        time.sleep(settings.cleanup.interval)


# The first wait after Google could not be reached; it doubles up to the
# usual interval.
VOIDED_PURCHASES_RETRY = 60.0


def sync_voided_purchases(leader: Leadership | None = None) -> None:
    """Take back refunded minutes, at startup and then periodically. Without
    a network, as at startup before the host's is up, it tries again soon."""
    billing = Billing()
    retry = VOIDED_PURCHASES_RETRY
    while True:
        wait_for_lead(leader)
        delay = settings.google_play.voided_purchases_interval
        try:
            google_play.sync_voided_purchases(billing)
            retry = VOIDED_PURCHASES_RETRY
        except Exception as error:
            if google_play.is_network_error(error):
                delay = min(retry, delay)
                retry *= 2
                logger.warning(
                    "Could not reach Google Play to read voided purchases (%s); trying again in %.0f seconds",
                    error,
                    delay,
                )
            else:
                logger.exception("Could not read voided Google Play purchases")
        time.sleep(delay)


# Every replica reads the products: each answers /server-info from its own copy.
PRODUCTS_RETRY = 60.0
PRODUCTS_REFRESH = 60 * 60.0


def keep_products_synced(synced: bool) -> None:
    """Read the Google Play products again, soon after a failed read, as at
    startup before the host's network is up, and then hourly, so products
    changed in Play Console are offered without a restart."""
    retry = PRODUCTS_RETRY
    while True:
        if synced:
            retry = PRODUCTS_RETRY
            delay = PRODUCTS_REFRESH
        else:
            delay = min(retry, PRODUCTS_REFRESH)
            retry *= 2
        time.sleep(delay)
        synced = sync_products()


# How often subscriptions whose period ends are read again: test purchases
# renew every few minutes.
SUBSCRIPTIONS_INTERVAL = 60.0


def refresh_subscriptions(leader: Leadership | None = None) -> None:
    """Start renewed subscriptions' periods, and end those not renewed."""
    billing = Billing()
    while True:
        wait_for_lead(leader)
        try:
            google_play.refresh_subscriptions(billing)
        except Exception as error:
            if google_play.is_network_error(error):
                logger.warning("Could not reach Google Play to read subscriptions (%s)", error)
            else:
                logger.exception("Could not read Google Play subscriptions")
        time.sleep(SUBSCRIPTIONS_INTERVAL)


STRIPE_RETRY = 60.0


def keep_stripe_prices_synced(synced: bool) -> None:
    """On every replica, as keep_products_synced."""
    billing = Billing()
    retry = STRIPE_RETRY
    while True:
        delay = PRODUCTS_REFRESH if synced else min(retry, PRODUCTS_REFRESH)
        retry = STRIPE_RETRY if synced else retry * 2
        time.sleep(delay)
        synced = stripe_billing.sync_catalog(billing)


def sync_stripe(leader: Leadership | None = None) -> None:
    """Make up for webhooks that did not come, start and end periods, and
    cancel what deleted accounts still pay for. Each on its own: one that
    fails does not hold back the others."""
    billing = Billing()
    events_due = prices_due = 0.0
    while True:
        wait_for_lead(leader)
        tasks = [stripe_billing.cancel_deleted_accounts, stripe_billing.refresh_subscriptions]
        if time.monotonic() >= prices_due:
            tasks.append(stripe_prices.refresh_prices)
        if time.monotonic() >= events_due:
            tasks.append(stripe_billing.sync_events)
        for task in tasks:
            try:
                task(billing)
                if task is stripe_billing.sync_events:
                    events_due = time.monotonic() + settings.stripe.sync_interval
                if task is stripe_prices.refresh_prices:
                    prices_due = time.monotonic() + stripe_prices.REFRESH
            except stripe_billing.StripeError as error:
                logger.warning("Stripe: %s failed (%s); it is tried again", task.__name__, error)
            except Exception:
                logger.exception("Stripe: %s failed", task.__name__)
        time.sleep(SUBSCRIPTIONS_INTERVAL)


def voided_purchases_enabled() -> bool:
    return settings.billing.google_play and google_play.is_configured()


app = FastAPI(
    title="Piano Transcription Server",
    version="0.2.0",
)

app.include_router(router, prefix="/api")
app.include_router(billing_router, prefix="/api")
app.include_router(stripe_router, prefix="/api")
app.include_router(account_router, prefix="/api")
app.include_router(announcements_router, prefix="/api")
app.include_router(developer_router, prefix="/api")
app.include_router(sheet_music_router, prefix="/api")
app.add_api_route("/api/server-info", server_info, methods=["GET"], include_in_schema=False)


def finite_json(value):
    """value with NaN and infinities as text: JSON has no such numbers."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: finite_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite_json(item) for item in value]
    return value


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, error: RequestValidationError):
    """FastAPI's own 422, whose detail repeats the input: a body with NaN
    in it could not be answered, and became a 500."""
    return JSONResponse(status_code=422, content={"detail": finite_json(jsonable_encoder(error.errors()))})


@app.exception_handler(ClientDisconnect)
async def client_disconnected(request: Request, error: ClientDisconnect):
    """A client that went away while sending its request body (an app sent to
    the background, a phone off the network) is no fault of the server: logged,
    not reported as an error. The route's own cleanup has run by then. 499, as
    proxies write it; nobody reads the answer."""
    logger.info("The client went away during its request: %s %s", request.method, request.url.path)
    return PlainTextResponse("Client closed the request", status_code=499)


DATABASE_RETRY_SECONDS = 5


async def database_unavailable(request: Request, error: Exception):
    """The billing database cannot be reached (stopped, restarting, its host
    unknown for a moment): the request is answered 503, which apps take as
    "try again" and which keeps what they show, not as a server fault. Logged
    once per request as a warning; the outage itself is reported by the
    background tasks that keep trying."""
    logger.warning("The database is unavailable during %s %s: %s", request.method, request.url.path, type(error).__name__)
    return JSONResponse(
        status_code=503,
        content={"detail": {"message": "The database is unavailable now; try again shortly",
                            "error_code": "database_unavailable"}},
        headers={"Retry-After": str(DATABASE_RETRY_SECONDS)},
    )


app.add_exception_handler(sqlite3.OperationalError, database_unavailable)
try:
    import psycopg
    app.add_exception_handler(psycopg.OperationalError, database_unavailable)
except ImportError:  # only SQLite (legacy installs, tests without PostgreSQL)
    pass


@app.middleware("http")
async def maintenance_headers(request: Request, call_next):
    """Tells every client about a planned restart or shutdown, whatever it
    requested."""
    response = await call_next(request)
    try:
        notice = await run_in_threadpool(maintenance.current, transcription_routes.redis)
    except Exception:
        # /health must keep answering while Redis is down.
        notice = None
    if notice is not None:
        response.headers["X-Server-Maintenance"] = notice.action
        response.headers["X-Server-Maintenance-At"] = str(int(notice.at))
    return response


# Runs before every route and the maintenance headers: without the password,
# nothing else is reached. Only the security headers wrap it.
@app.middleware("http")
async def server_password(request: Request, call_next):
    if server_password_required(request.url.path) and not server_password_matches(request.headers):
        return JSONResponse(
            status_code=401,
            content={"detail": "Server password required"},
            headers={"WWW-Authenticate": 'Basic realm="Piano Transcription Server", charset="UTF-8"'},
        )
    return await call_next(request)


@app.middleware("http")
async def count_requests(request: Request, call_next):
    """For piano_api_requests_in_flight."""
    with app_metrics.in_flight:
        return await call_next(request)


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


# Added after the password check, so its refusals get the headers too.
@app.middleware("http")
async def security_headers(request: Request, call_next):
    """No browser may guess a response's type or frame it. Answers under
    /api hold a user's jobs, balance, and MIDI files, so no cache keeps them."""
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.on_event("startup")
def sync_billing_catalog() -> None:
    ensure_valid("api")
    # Before anything reads or changes billing, and before the next backup.
    problem = backups.replaced_database_problem(Billing(), settings.database.backup_dir)
    if problem:
        raise RuntimeError(problem)
    error_report.install("api")
    # The restart or shutdown a past notice announced has happened.
    maintenance.clear_past(transcription_routes.redis)
    global leadership
    leadership = Leadership(transcription_routes.redis)
    # Taking a lead no one held means no other API replica is running: the
    # server started or restarted. Joining running replicas recovers nothing,
    # because their jobs are not interrupted; the leader's abandoned job
    # watcher still fails those whose worker stopped. A replica that takes
    # the lead later recovers then.
    if leadership.renew():
        recover_active_jobs("Transcription interrupted because the server restarted")
        reconcile_billing()
    else:
        logger.info("Another API replica runs the periodic tasks; this one takes over if it stops")
    leadership.start(on_lead=recover_after_takeover)
    synced = sync_products()
    if settings.billing.google_play and google_play.is_configured():
        threading.Thread(target=keep_products_synced, args=(synced,), daemon=True).start()
    if stripe_billing.is_configured():
        stripe_synced = stripe_billing.sync_catalog(Billing())
        threading.Thread(target=keep_stripe_prices_synced, args=(stripe_synced,), daemon=True).start()
        threading.Thread(target=sync_stripe, args=(leadership,), daemon=True).start()
    enable_transcription_submissions()
    threading.Thread(target=backup_billing_database, args=(leadership,), daemon=True).start()
    threading.Thread(target=monitor_backup_health, args=(leadership,), daemon=True).start()
    threading.Thread(target=watch_youtube_account, args=(leadership,), daemon=True).start()
    threading.Thread(target=watch_abandoned_jobs, args=(leadership,), daemon=True).start()
    # On every replica: each may have a data disk of its own.
    threading.Thread(target=disk.watch, daemon=True).start()
    threading.Thread(target=serve_cluster_nodes, args=(leadership,), daemon=True).start()
    if job_storage.uses_bucket():
        threading.Thread(target=clean_stored_jobs, args=(leadership,), daemon=True).start()
    if voided_purchases_enabled():
        threading.Thread(target=sync_voided_purchases, args=(leadership,), daemon=True).start()
        if settings.billing.subscriptions:
            threading.Thread(target=refresh_subscriptions, args=(leadership,), daemon=True).start()


@app.on_event("shutdown")
def hand_over_lead() -> None:
    if leadership is not None:
        leadership.stop()
    sheet_music_routes.shutdown()


@app.get("/metrics", include_in_schema=False)
def metrics(request: Request):
    """Queue depth and wait for autoscaling, with secrets/metrics_token as a
    Bearer token. Without the secret it does not exist."""
    token = settings.secrets.metrics_token
    if token is None:
        raise HTTPException(status_code=404, detail="Not Found")
    expected = f"Bearer {token.get_secret_value()}"
    if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Metrics token required", headers={"WWW-Authenticate": "Bearer"})
    body = app_metrics.render(app_metrics.collect(transcription_routes.redis))
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def readiness():
    try:
        Redis.from_url(settings.service.redis_url, **settings.service.redis_options()).ping()
    except Exception as error:
        raise HTTPException(status_code=503, detail="Redis is unavailable") from error
    try:
        Billing().check()
    except Exception as error:
        raise HTTPException(status_code=503, detail="The billing database is unavailable") from error

    return {"status": "ready"}