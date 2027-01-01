"""`python -m app.config check --online`: test each configured service with
the real credentials, so a wrong key fails here instead of on a user's job.

Each check returns a Result with a hint for the most likely fix. Checks never
print secrets, presigned URLs, or raw provider responses.
"""

import re
import uuid
from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Literal

import requests

Status = Literal["ok", "warn", "fail", "skip"]

REQUEST_TIMEOUT = 15
CLIENT_ID_PATTERN = re.compile(r"^\d+-[a-z0-9]+\.apps\.googleusercontent\.com$")
TEST_BODY = b"piano-transcription-server online check\n"


@dataclass(frozen=True)
class Result:
    name: str
    status: Status
    detail: str
    hint: str | None = None
    # The feature of app/features.py it checks; None for the server's own
    # services, such as Redis. run_checks fills it in.
    feature: str | None = None


# --- Storage ----------------------------------------------------------------

STORAGE_HINTS = {
    "InvalidAccessKeyId": "The access key ID is wrong. Rewrite secrets/storage_access_key, or create a new R2 API token.",
    "SignatureDoesNotMatch": "The secret access key does not match the access key ID. Rewrite secrets/storage_secret_key.",
    "Unauthorized": "The storage keys are wrong. Rewrite both key files, or create a new R2 API token.",
    "AccessDenied": (
        "The token cannot write to this bucket. Check STORAGE_BUCKET: R2 also says this for a bucket the token "
        "is not applied to. Otherwise the token needs Object Read & Write, applied to this bucket."
    ),
    "NoSuchBucket": (
        "No bucket with this name at this endpoint. Check STORAGE_BUCKET; a bucket in the EU "
        "jurisdiction is only visible through the .eu. endpoint, and other buckets only without it."
    ),
}


def _error_code(error: Exception) -> str | None:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        return response.get("Error", {}).get("Code")
    return None


def _storage_failure(step: str, error: Exception, name: str = "Storage") -> Result:
    code = _error_code(error)
    if code:
        return Result(name, "fail", f"{step}: {code}", STORAGE_HINTS.get(code))
    hint = None
    if "Endpoint" in type(error).__name__ or "Connect" in type(error).__name__:
        hint = "The endpoint cannot be reached. Check STORAGE_ENDPOINT."
    return Result(name, "fail", f"{step}: {type(error).__name__}", hint)


def check_storage(config, storage_factory: Callable | None = None, http=requests) -> Result:
    """Upload a small object, download it through a presigned URL like the
    remote handler does, and delete it."""
    from app.outsource.storage import S3Storage

    try:
        storage = (storage_factory or S3Storage.from_settings)(config)
    except Exception as error:
        return Result("Storage", "fail", str(error))

    key = f"online-check/{uuid.uuid4().hex}.txt"
    try:
        storage.client.put_object(Bucket=storage.bucket, Key=key, Body=TEST_BODY)
    except Exception as error:
        return _storage_failure("Upload", error)

    try:
        try:
            url = storage.presigned_url(key, 300)
            response = http.get(url, timeout=REQUEST_TIMEOUT)
        except Exception as error:
            return Result("Storage", "fail", f"Signed download: {type(error).__name__}")
        if response.status_code != 200 or response.content != TEST_BODY:
            return Result(
                "Storage",
                "fail",
                f"Signed download: HTTP {response.status_code}",
                "Signed links are rejected. If the R2 token has client IP address filtering, remove it: "
                "RunPod downloads through these links from its own addresses.",
            )
    finally:
        try:
            storage.client.delete_object(Bucket=storage.bucket, Key=key)
            deleted = None
        except Exception as error:
            deleted = error
    if deleted is not None:
        return _storage_failure("Delete", deleted)
    return Result("Storage", "ok", f"upload, signed download, and delete work in bucket {storage.bucket}")


# --- RunPod -----------------------------------------------------------------

RUNPOD_HINTS = {
    401: "The API key is wrong. Create a new key and rewrite secrets/runpod_api_key.",
    403: "The API key has no access to this endpoint. Give it access to the endpoint, or create a new restricted key.",
    404: "No endpoint with this ID. Check RUNPOD_ENDPOINT_ID.",
}


def check_runpod(config, provider_factory: Callable | None = None) -> list[Result]:
    from app.outsource.provider import RemoteFailed
    from app.outsource.runpod import RunPodProvider

    try:
        provider = (provider_factory or RunPodProvider.from_settings)(config)
    except RemoteFailed as error:
        return [Result("RunPod", "fail", str(error))]

    if provider.local:
        try:
            provider.session.request("GET", provider.base_url, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as error:
            return [Result("RunPod", "fail", f"Local test server unreachable: {type(error).__name__}")]
        return [Result("RunPod", "ok", "local test server reachable")]

    try:
        response = provider._request("GET", "health", REQUEST_TIMEOUT)
    except RemoteFailed as error:
        return [Result("RunPod", "fail", str(error))]
    if not response.ok:
        return [
            Result(
                "RunPod",
                "fail",
                f"Endpoint health: HTTP {response.status_code}",
                RUNPOD_HINTS.get(response.status_code),
            )
        ]
    try:
        workers = response.json().get("workers", {})
        detail = ", ".join(f"{count} {state}" for state, count in workers.items() if count) or "no workers running"
    except (ValueError, AttributeError):
        detail = "reachable"
    results = [Result("RunPod", "ok", f"endpoint {provider.endpoint_id}: {detail}")]
    results.extend(check_endpoint_settings(config, provider))
    return results


def _version(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in str(value).split("."))
    except ValueError:
        return (0,)


def check_endpoint_settings(config, provider) -> list[Result]:
    """Compare the endpoint's settings with `python -m app.config requirements`."""
    from app.outsource.provider import RemoteFailed
    from app.requirements import (
        IDLE_TIMEOUT_SECONDS,
        RUNPOD_CUDA_VERSION,
        execution_timeout_minutes,
        jobs_per_gpu,
    )

    name = "RunPod settings"
    try:
        endpoint = provider.endpoint_settings()
    except RemoteFailed as error:
        if "unreachable" in str(error):
            # No answer at all: the key was never asked about.
            hint = ("RunPod's management API did not answer from this server: check its connection to the "
                    "internet, then test again. Jobs use another address, which the RunPod line above tested.")
        elif provider.has_read_key:
            hint = (
                "The key in secrets/runpod_read_api_key was rejected. It needs read access to the "
                "account (permission Read Only), not only to the endpoint."
            )
        else:
            hint = (
                "Restricted keys, like the one that runs jobs, cannot read endpoint settings. To check "
                "them, and to use OUTSOURCE_MAX_CONCURRENCY=auto, save a key with read access to the "
                "account (permission Read Only) as secrets/runpod_read_api_key. Jobs run either way."
            )
        return [Result(name, "warn", f"cannot read the endpoint's settings: {error}", hint)]

    results = []
    # RunPod's v2 endpoint object: image and env inline, workers, gpu, and
    # scaling nested, the timeout in milliseconds.
    image = endpoint.get("image")
    results.append(
        Result(name, "ok", f"image {image}")
        if image
        else Result(name, "warn", "the endpoint reports no image", "Check the endpoint's container image.")
    )

    env = endpoint.get("env") or {}
    expected = config.storage.endpoint
    # The handler also reads the deprecated name, which older endpoints have.
    names = [name for name in ("STORAGE_ENDPOINT", "OUTSOURCE_STORAGE_ENDPOINT") if name in env]
    if not isinstance(endpoint.get("env"), dict):
        results.append(
            Result(
                name,
                "warn",
                "RunPod does not report the endpoint's environment variables, so STORAGE_ENDPOINT cannot be checked",
                f"Make sure the endpoint's environment variable STORAGE_ENDPOINT is {expected}. Without it, every "
                "job fails with \"STORAGE_ENDPOINT is not configured on the handler\".",
            )
        )
    elif len(names) == 2:
        results.append(
            Result(
                name,
                "fail",
                "the endpoint sets both STORAGE_ENDPOINT and OUTSOURCE_STORAGE_ENDPOINT",
                "Remove OUTSOURCE_STORAGE_ENDPOINT from the endpoint's environment variables; "
                "the handler refuses to start with both.",
            )
        )
    elif (env.get(names[0]) if names else None) != expected:
        results.append(
            Result(
                name,
                "fail",
                f"{names[0] if names else 'STORAGE_ENDPOINT'} on the endpoint "
                + ("differs from .env" if names else "is missing"),
                f"Set the endpoint's environment variable STORAGE_ENDPOINT to {expected}; "
                "the handler refuses downloads from any other host.",
            )
        )

    minimum = _version(RUNPOD_CUDA_VERSION)
    gpu = endpoint.get("gpu") or {}
    allowed = gpu.get("allowedCudaVersions") or []
    min_cuda = gpu.get("minCudaVersion")
    if not ((min_cuda and _version(min_cuda) >= minimum) or (allowed and all(_version(v) >= minimum for v in allowed))):
        results.append(
            Result(
                name,
                "warn",
                "hosts with CUDA older than " + RUNPOD_CUDA_VERSION + " are allowed",
                f"Allow only CUDA {RUNPOD_CUDA_VERSION} and newer: jobs fail at start on older drivers.",
            )
        )

    timeout_ms = endpoint.get("timeout")
    required_minutes = execution_timeout_minutes(config)
    if not timeout_ms or timeout_ms < required_minutes * 60_000:
        shown = f"{timeout_ms / 60_000:g} min" if timeout_ms else "not set"
        results.append(
            Result(
                name,
                "warn",
                f"execution timeout {shown}, needs at least {required_minutes} min",
                "Raise the endpoint's execution timeout, or RunPod stops jobs the server still waits for.",
            )
        )

    workers = endpoint.get("workers") or {}
    if (workers.get("min") or 0) > 0:
        results.append(
            Result(
                name,
                "warn",
                f"{workers['min']} workers always on",
                "Always-on workers are billed while idle. Use 0 unless cold starts are unacceptable.",
            )
        )
    workers_max = workers.get("max") or 0
    per_worker = max(1, jobs_per_gpu(16, config))
    if config.outsource.max_concurrency and workers_max * per_worker < config.outsource.max_concurrency:
        results.append(
            Result(
                name,
                "warn",
                f"max workers {workers_max} run about {workers_max * per_worker} jobs, "
                f"fewer than OUTSOURCE_MAX_CONCURRENCY={config.outsource.max_concurrency}",
                "Raise the endpoint's max workers, or lower OUTSOURCE_MAX_CONCURRENCY.",
            )
        )
    elif config.outsource.max_concurrency is None:
        results.append(Result(name, "ok", f"max workers {workers_max} (OUTSOURCE_MAX_CONCURRENCY=auto)"))

    scaling = (endpoint.get("scaling") or {}).get("type")
    if scaling != "REQUEST_COUNT":
        results.append(
            Result(
                name,
                "warn",
                f"scaling by {str(scaling or 'unknown').lower().replace('_', ' ')}",
                f"Scale by request count, about {per_worker} per worker: each worker batches that many requests.",
            )
        )

    # Only queue-delay scaling has one in v2; request count scales workers down itself.
    idle = workers.get("idleTimeout")
    if idle and idle > 6 * IDLE_TIMEOUT_SECONDS:
        results.append(
            Result(
                name,
                "warn",
                f"idle timeout {idle} s",
                f"Idle workers are billed; about {IDLE_TIMEOUT_SECONDS} s is enough.",
            )
        )

    if len(results) == 1:
        results.append(Result(name, "ok", "match the requirements"))
    return results


# --- Google -----------------------------------------------------------------

def check_client_ids(config) -> Result:
    client_ids = [client_id.strip() for client_id in config.auth.client_ids if client_id.strip()]
    invalid = [client_id for client_id in client_ids if not CLIENT_ID_PATTERN.match(client_id)]
    if invalid:
        return Result(
            "Google sign-in",
            "fail",
            f"{len(invalid)} of {len(client_ids)} client IDs are malformed: {', '.join(invalid)}",
            "Client IDs look like 123456789-abc123.apps.googleusercontent.com. Copy them from the "
            "Google Cloud console, and do not use the client secret.",
        )
    return Result(
        "Google sign-in",
        "ok",
        f"{len(client_ids)} client IDs well formed (Google can only confirm them with a signed-in user's token)",
    )


# Each write permission the server uses, probed on an ID no object has.
STRIPE_WRITE_PROBES = (
    ("Customers", "/v1/customers/cus_writeaccesscheck"),
    ("Checkout Sessions", "/v1/checkout/sessions/cs_writeaccesscheck/expire"),
    ("Subscriptions", "/v1/subscriptions/sub_writeaccesscheck"),
    ("Subscriptions (schedules)", "/v1/subscription_schedules/sub_sched_writeaccesscheck/release"),
    ("Prices", "/v1/prices/price_writeaccesscheck"),
    ("Customer portal", "/v1/billing_portal/configurations/bpc_writeaccesscheck"),
)


def check_stripe(config, request: Callable | None = None) -> Result:
    from app import stripe_billing

    request = request or stripe_billing.request
    key = stripe_billing.api_key(config) or ""
    mode = "live" if stripe_billing.live_key(key) else "test"
    for what, path, parameters in (
        ("prices", "/v1/prices", {"limit": 1}),
        ("events", "/v1/events", {"limit": 1}),
        ("customers", "/v1/customers", {"limit": 1}),
        ("checkout sessions", "/v1/checkout/sessions", {"limit": 1}),
        ("subscriptions", "/v1/subscriptions", {"limit": 1}),
        ("subscription schedules", "/v1/subscription_schedules", {"limit": 1}),
        ("invoices", "/v1/invoices", {"limit": 1}),
        ("invoice payments", "/v1/invoice_payments", {"limit": 1}),
        ("payment intents", "/v1/payment_intents", {"limit": 1}),
        ("charges", "/v1/charges", {"limit": 1}),
        ("disputes", "/v1/disputes", {"limit": 1}),
        ("the customer portal", "/v1/billing_portal/configurations", {"limit": 1}),
    ):
        try:
            request("GET", path, parameters, config=config)
        except Exception as error:
            status = getattr(error, "status", None)
            hint = {
                401: "Stripe rejected the API key. Create a new restricted key.",
                403: f"The restricted key may not read {what}; give it the access requirements lists.",
            }.get(status)
            return Result("Stripe", "fail", f"Reading {what}: {error}", hint)
    # Writes to objects that do not exist change nothing: Stripe checks the key's
    # permissions first (403 more_permissions_required), then finds no object (404).
    for permission, path in STRIPE_WRITE_PROBES:
        try:
            request("POST", path, {}, config=config)
        except Exception as error:
            if getattr(error, "code", None) == "resource_missing":
                continue
            if getattr(error, "status", None) == 403:
                return Result("Stripe", "fail", f"The restricted key may not write {permission}",
                              f"Give it Write access to {permission}, as requirements lists.")
            return Result("Stripe", "fail", f"Checking write access to {permission}: {error}")
        return Result("Stripe", "fail", f"Checking write access to {permission}: Stripe found {path}",
                      "That object should not exist; report this.")
    try:
        catalog = stripe_billing.read_catalog(config)
    except Exception as error:
        return Result("Stripe", "fail", f"Reading the prices: {error}")
    missing = [
        product_id for product_id in (*config.billing.products, *config.billing.subscriptions)
        if product_id not in catalog.packs and product_id not in catalog.plans
    ]
    if missing:
        return Result("Stripe", "warn", f"No active {mode} price with the lookup key: {', '.join(missing)}",
                      "These are not offered. Give each a price, one-time for a product and recurring for a plan.")
    plan_products = len({stripe for stripe, ours in catalog.by_stripe_product.items() if ours in catalog.plans})
    if plan_products < len(catalog.plans):
        return Result("Stripe", "warn", "Two plans are prices of the same Stripe product",
                      "Give each plan a product of its own, or users cannot change between them.")
    return Result("Stripe", "ok", f"{mode} mode, {len(catalog.packs)} products and {len(catalog.plans)} plans")


PLAY_HINTS = {
    401: "Google rejected the service account. Its key may be deleted or disabled: create a new JSON key.",
    403: (
        "The service account lacks Play Console permissions for this app, or they have not applied yet: "
        "new permissions can take up to 24 hours. Check the account under Play Console > Users and permissions."
    ),
    404: "No app with this package name in the service account's Play developer account. Check GOOGLE_PLAY_PACKAGE_NAME.",
}


def check_google_play(config, service_factory: Callable | None = None) -> Result:
    from app.google_play import android_publisher, list_product_ids

    try:
        service = (service_factory or android_publisher)(config)
        products = list_product_ids(service, config.google_play.package_name)
    except Exception as error:
        status = getattr(getattr(error, "resp", None), "status", None)
        if status is not None:
            return Result("Google Play", "fail", f"Listing products: HTTP {status}", PLAY_HINTS.get(int(status)))
        hint = None
        if "RefreshError" in type(error).__name__:
            hint = "The service account key was rejected. Create a new JSON key for the service account."
        if "Google Play Android Developer API" in str(error) or "has not been used" in str(error):
            hint = "Enable the Google Play Android Developer API in the service account's Google Cloud project."
        return Result("Google Play", "fail", f"Listing products: {type(error).__name__}", hint)

    try:
        service.purchases().voidedpurchases().list(
            packageName=config.google_play.package_name, maxResults=1
        ).execute()
    except Exception as error:
        status = getattr(getattr(error, "resp", None), "status", None)
        return Result(
            "Google Play",
            "fail",
            f"Reading voided purchases: {f'HTTP {status}' if status is not None else type(error).__name__}",
            "The service account cannot read refunds and chargebacks, so refunded minutes are never taken back. "
            "It needs access to this app's orders and financial data; new permissions can take up to 24 hours.",
        )

    if config.billing.subscriptions:
        from app.google_play import list_subscriptions

        try:
            plans = list_subscriptions(service, config.google_play.package_name)
        except Exception as error:
            status = getattr(getattr(error, "resp", None), "status", None)
            return Result(
                "Google Play",
                "fail",
                f"Listing subscriptions: {f'HTTP {status}' if status is not None else type(error).__name__}",
                PLAY_HINTS.get(int(status)) if status is not None else None,
            )
        unavailable = [
            product_id
            for product_id, plan in config.billing.subscriptions.items()
            if not plans.get(product_id) or (plan.base_plan is not None and plan.base_plan not in plans[product_id])
        ]
        if unavailable:
            return Result(
                "Google Play",
                "warn",
                f"subscriptions configured but without that active base plan in Play Console: {', '.join(unavailable)}",
                "Create the subscription and activate its base plan in Play Console, or correct BILLING_SUBSCRIPTIONS. "
                "They are not offered to users.",
            )

    configured = set(config.billing.products)
    missing = sorted(configured - products)
    unused = sorted(products - configured)
    if missing:
        return Result(
            "Google Play",
            "warn",
            f"{len(products)} products in Play Console; configured but missing there: {', '.join(missing)}",
            "Create and activate these products in Play Console, or remove them from BILLING_PRODUCTS. "
            "Missing products are not offered to users.",
        )
    if unused:
        return Result(
            "Google Play",
            "warn",
            f"products in Play Console but not in BILLING_PRODUCTS: {', '.join(unused)}",
            "Add them to BILLING_PRODUCTS with their minutes, or users cannot buy them.",
        )
    return Result("Google Play", "ok", f"{len(products)} products, all configured")


# --- Cloudflare Tunnel ------------------------------------------------------

# cloudflared's readiness endpoint, on the Compose network (docker-compose.yml).
TUNNEL_READY_URL = "http://cloudflared:20241/ready"


def check_tunnel(config, http=requests) -> list[Result]:
    try:
        response = http.get(TUNNEL_READY_URL, timeout=REQUEST_TIMEOUT)
        connections = response.json().get("readyConnections", 0)
    except Exception as error:
        return [Result(
            "Cloudflare Tunnel",
            "fail",
            f"cloudflared cannot be reached: {type(error).__name__}",
            "Start the stack with COMPOSE_PROFILES=cloudflare in .env, and run this check with "
            "`docker compose run`, which joins the stack's network.",
        )]
    if response.status_code != 200 or not connections:
        return [Result(
            "Cloudflare Tunnel",
            "fail",
            "cloudflared is not connected to Cloudflare",
            "See `docker compose logs cloudflared`. If Cloudflare refuses the tunnel, the token in "
            "secrets/cloudflare/tunnel_token is wrong or its tunnel was deleted: write the token again, then "
            "`docker compose up -d cloudflared`.",
        )]
    results = [Result("Cloudflare Tunnel", "ok", f"connected to Cloudflare ({connections} connections)")]
    results.append(check_public_address(config, http))
    return results


def check_public_address(config, http=requests) -> Result:
    """The public hostname reaches this API, and only with the password if
    one is set."""
    hostname = config.tunnel.hostname
    if not hostname:
        return Result(
            "Public address",
            "warn",
            "CLOUDFLARE_TUNNEL_HOSTNAME is not set, so the public address was not checked",
            "Set it to the tunnel's public hostname, such as piano.example.com.",
        )
    base = f"https://{hostname}"
    try:
        health = http.get(f"{base}/health", timeout=REQUEST_TIMEOUT)
    except Exception as error:
        return Result(
            "Public address",
            "fail",
            f"{base}/health: {type(error).__name__}",
            "Check that the hostname is spelled right and that its DNS record exists.",
        )
    try:
        # A page from Cloudflare or another server is not this API's JSON.
        reached = health.status_code == 200 and health.json().get("status") == "ok"
    except (ValueError, AttributeError):
        reached = False
    if not reached:
        return Result(
            "Public address",
            "fail",
            f"{base}/health: HTTP {health.status_code}, not this server",
            "Route the tunnel's public hostname to the service http://api:8000 (cloudflared reaches the API by "
            "its Compose name, not localhost), with no challenge or access login in front of it: the app "
            "cannot pass one.",
        )
    if config.secrets.server_password is not None:
        response = http.get(f"{base}/api/server-info", timeout=REQUEST_TIMEOUT)
        if response.status_code != 401:
            return Result(
                "Public address",
                "fail",
                f"{base}/api/server-info answered HTTP {response.status_code} without the server password",
                "Something in front of the API answers for it. Turn off caching for the hostname.",
            )
    return Result("Public address", "ok", f"{base} reaches this server")


# --- Off-site backups --------------------------------------------------------

OFFSITE_HINTS = {
    "InvalidAccessKeyId": "The access key ID is wrong. Rewrite secrets/offsite_backup_access_key.",
    "SignatureDoesNotMatch": "The secret access key does not match the access key ID. Rewrite secrets/offsite_backup_secret_key.",
    "Unauthorized": "The storage keys are wrong. Rewrite both secrets/offsite_backup_* files.",
    "AccessDenied": (
        "The keys cannot use this bucket. Check OFFSITE_BACKUP_BUCKET; otherwise they need to list, read, write, "
        "and delete objects in it."
    ),
    "NoSuchBucket": "No bucket with this name at this endpoint. Check OFFSITE_BACKUP_BUCKET and OFFSITE_BACKUP_ENDPOINT.",
}


def _offsite_failure(step: str, error: Exception) -> Result:
    code = _error_code(error)
    if code:
        return Result("Off-site backups", "fail", f"{step}: {code}", OFFSITE_HINTS.get(code))
    hint = None
    if "Endpoint" in type(error).__name__ or "Connect" in type(error).__name__:
        hint = "The endpoint cannot be reached. Check OFFSITE_BACKUP_ENDPOINT."
    return Result("Off-site backups", "fail", f"{step}: {type(error).__name__}", hint)


def check_offsite(config, store_factory: Callable | None = None) -> Result:
    """Write, read back, list, and delete a small object, as the backups do."""
    from app.backups import OFFSITE_PREFIX, OffsiteStore

    try:
        store = (store_factory or OffsiteStore.from_settings)(config)
    except Exception as error:
        return Result("Off-site backups", "fail", str(error))

    key = f"{OFFSITE_PREFIX}online-check-{uuid.uuid4().hex}.txt"
    try:
        store.client.put_object(Bucket=store.bucket, Key=key, Body=TEST_BODY)
    except Exception as error:
        return _offsite_failure("Upload", error)
    try:
        try:
            body = store.client.get_object(Bucket=store.bucket, Key=key)["Body"].read()
        except Exception as error:
            return _offsite_failure("Download", error)
        if body != TEST_BODY:
            return Result("Off-site backups", "fail", "Download: the object came back changed")
        try:
            count = len(store.backups())
        except Exception as error:
            return _offsite_failure("Listing", error)
    finally:
        try:
            store.client.delete_object(Bucket=store.bucket, Key=key)
            deleted = None
        except Exception as error:
            deleted = error
    if deleted is not None:
        return _offsite_failure("Delete", deleted)
    return Result(
        "Off-site backups",
        "ok",
        f"upload, download, listing, and delete work in bucket {store.bucket}; {count} backups there",
    )


# --- Error reports ----------------------------------------------------------

ERROR_REPORT_HINTS = {
    401: "The website refused the token. Write the same token to secrets/error_report_token and to the website's "
         "SERVER_ERROR_TOKEN.",
    404: "Nothing receives reports at this address. Check ERROR_REPORT_URL, and that the website is up to date.",
    503: "The website has no SERVER_ERROR_TOKEN set, so it does not accept reports yet.",
}


def check_error_report(config, http=requests) -> Result:
    """Sends a test report, which the website shows as an info entry."""
    url = config.error_report.url
    try:
        response = http.post(
            url,
            json={
                "service": "check --online",
                "level": "INFO",
                "type": "TestReport",
                "message": "Test report from python -m app.config check --online",
                "test": True,
            },
            headers={"Authorization": f"Bearer {config.secrets.error_report_token.get_secret_value()}"},
            timeout=REQUEST_TIMEOUT,
            # A redirect is a wrong address; the token must not follow it.
            allow_redirects=False,
        )
    except Exception as error:
        return Result("Error reports", "fail", f"{url}: {type(error).__name__}",
                      "The website cannot be reached from this server. Check ERROR_REPORT_URL.")
    if 300 <= response.status_code < 400:
        return Result("Error reports", "fail", f"{url}: redirected (HTTP {response.status_code})",
                      "Set ERROR_REPORT_URL to the final address, with https:// and the exact host.")
    if response.status_code >= 300:
        return Result("Error reports", "fail", f"{url}: HTTP {response.status_code}",
                      ERROR_REPORT_HINTS.get(response.status_code))
    return Result("Error reports", "ok", f"{url} accepted a test report")


# --- YouTube account --------------------------------------------------------

def check_youtube_account(config, http=requests) -> Result:
    """YouTube's start page, read with the account's cookies, says whether
    they still sign in. No video is read."""
    from app import youtube_account

    name = "YouTube account"
    hint = f"Export {youtube_account.SECRET_FILE} again; see YouTube account in docs/configuration.md."
    text = config.secrets.youtube_cookies.get_secret_value()
    reason = youtube_account.problem(text)
    if reason is not None:
        return Result(name, "fail", f"the secret file {reason}", hint)
    try:
        signed_in = youtube_account.signs_in(text, http)
    except Exception as error:
        return Result(name, "fail", f"YouTube cannot be reached: {type(error).__name__}")
    if signed_in is None:
        return Result(name, "warn", "YouTube's answer does not say whether the cookies sign in")
    return Result(name, "ok", "the cookies sign in") if signed_in else Result(
        name, "fail", "YouTube no longer accepts the cookies", hint)


# --- Redis users ------------------------------------------------------------

REDIS_USERS_HINT = "Start the stack with python scripts/server.py start, which creates secrets/redis; see redis/users.acl."


def check_redis(config, connect: Callable | None = None) -> Result:
    """Redis refuses a client without a password, and the services' user
    cannot read its configuration. The probe only reads, so it is harmless
    even if the user's rules were wrong."""
    from urllib.parse import urlsplit, urlunsplit

    from redis import Redis
    from redis.exceptions import AuthenticationError, NoPermissionError, RedisError, ResponseError

    connect = connect or Redis.from_url
    service = config.service
    if not service.redis_password_file:
        return Result("Redis users", "warn", "REDIS_PASSWORD_FILE is not set: Redis is used without a password",
                      REDIS_USERS_HINT)
    parts = urlsplit(service.redis_url)
    anonymous = urlunsplit(parts._replace(netloc=parts.hostname + (f":{parts.port}" if parts.port else "")))
    try:
        connect(anonymous, socket_timeout=REQUEST_TIMEOUT, **service.redis_tls_options()).ping()
        return Result("Redis users", "fail", "Redis accepts clients without a password", REDIS_USERS_HINT)
    except (AuthenticationError, ResponseError) as error:
        if "NOAUTH" not in str(error) and not isinstance(error, AuthenticationError):
            return Result("Redis users", "fail", f"unexpected answer without a password: {type(error).__name__}")
    except RedisError as error:
        return Result("Redis users", "fail", f"cannot reach Redis: {type(error).__name__}")
    try:
        client = connect(service.redis_url, socket_timeout=REQUEST_TIMEOUT, **service.redis_options())
        client.ping()
    except RuntimeError as error:
        return Result("Redis users", "fail", str(error), REDIS_USERS_HINT)
    except RedisError as error:
        return Result("Redis users", "fail", f"the services cannot sign in: {type(error).__name__}", REDIS_USERS_HINT)
    from app.config import runs_elsewhere

    try:
        client.config_get("maxmemory")
        hint = (
            "Take the CONFIG commands from the services' Redis user at the provider; redis/users.acl lists its rules."
            if runs_elsewhere(service.redis_url)
            else "Recreate Redis so it reads redis/users.acl: docker compose up -d --force-recreate redis"
        )
        return Result("Redis users", "fail", "the services' user may change Redis's configuration", hint)
    except NoPermissionError:
        pass
    except ResponseError as error:
        # Managed services often remove CONFIG altogether.
        if "unknown command" not in str(error).lower():
            return Result("Redis users", "fail", f"unexpected answer to CONFIG GET: {type(error).__name__}")
    return Result("Redis users", "ok", "refused without a password; the services' user cannot change the configuration")


# --- Admin web page ---------------------------------------------------------

def check_admin_web(config, http=requests) -> list[Result]:
    """Strangers cannot reach the page: its hostname answers with Cloudflare
    Access's sign-in, the team's signing keys can be read, and the service
    itself refuses a request without Access's token."""
    from app.admin_web import PORT, SERVICE_HOST
    from app.admin_web.access import keys_url

    admin = config.admin_web
    results = []
    try:
        response = http.get(f"https://{admin.hostname}/api/me", timeout=REQUEST_TIMEOUT, allow_redirects=False)
        location = response.headers.get("location", "")
        if response.status_code == 200:
            results.append(Result("Admin web page", "fail", f"https://{admin.hostname} answers without a sign-in",
                                  "Put Cloudflare Access in front of the hostname; see: python -m app.config requirements"))
        elif response.status_code in (301, 302, 303, 307) and ".cloudflareaccess.com" in location:
            results.append(Result("Admin web page", "ok", f"https://{admin.hostname} asks for the Cloudflare Access sign-in"))
        elif response.status_code in (401, 403):
            results.append(Result("Admin web page", "warn", f"https://{admin.hostname} refuses without a sign-in (HTTP {response.status_code})",
                                  "Expected the Cloudflare Access sign-in; check that Access protects every path."))
        else:
            results.append(Result("Admin web page", "fail", f"https://{admin.hostname}: HTTP {response.status_code}",
                                  "Send the hostname to http://admin:8100 on the tunnel, behind Cloudflare Access."))
    except requests.RequestException as error:
        results.append(Result("Admin web page", "fail", f"https://{admin.hostname} cannot be reached: {type(error).__name__}"))
    try:
        response = http.get(keys_url(admin.access_team_domain), timeout=REQUEST_TIMEOUT, allow_redirects=False)
        response.raise_for_status()
        if not response.json().get("public_certs"):
            raise ValueError("no keys")
        results.append(Result("Access keys", "ok", f"{admin.access_team_domain} publishes its signing keys"))
    except (requests.RequestException, ValueError) as error:
        results.append(Result("Access keys", "fail", f"cannot read the keys of {admin.access_team_domain}: {type(error).__name__}",
                              "Check CLOUDFLARE_ACCESS_TEAM_DOMAIN."))
    try:
        response = http.get(f"http://{SERVICE_HOST}:{PORT}/api/me", timeout=REQUEST_TIMEOUT, allow_redirects=False)
        if response.status_code == 403:
            results.append(Result("Admin service", "ok", "refuses a request without Cloudflare Access's token"))
        else:
            results.append(Result("Admin service", "fail", f"answered HTTP {response.status_code} without a token"))
    except requests.RequestException as error:
        results.append(Result("Admin service", "fail", f"not reachable: {type(error).__name__}",
                              "Is it running? docker compose logs admin"))
    return results


def check_job_storage(config, storage_factory: Callable | None = None) -> Result:
    """With job files in a bucket, the STORAGE_ one or a home cluster hub's:
    what job storage needs beyond what check_storage tests. Listing finds
    expired jobs, and metadata keeps when a video was checked."""
    from app.job_storage import PREFIX, S3JobStorage, uses_hub_bucket

    try:
        storage = (storage_factory or (S3JobStorage.hub if uses_hub_bucket(config) else S3JobStorage.from_settings))(config)
    except Exception as error:
        return Result("Job storage", "fail", str(error))
    job_id = f"online-check-{uuid.uuid4().hex}"
    key = storage.key(job_id, "check.txt")
    try:
        storage.client.put_object(Bucket=storage.bucket, Key=key, Body=TEST_BODY, Metadata={"mtime": "1"})
    except Exception as error:
        return _storage_failure("Upload", error, "Job storage")
    try:
        try:
            listed = job_id in set(storage.job_ids())
        except Exception as error:
            return Result(
                "Job storage", "fail", f"Listing {PREFIX}: {type(error).__name__}",
                "The storage key must be allowed to list objects in the bucket.",
            )
        if not listed:
            return Result("Job storage", "fail", f"An object written under {PREFIX} is not listed")
        try:
            metadata = storage.client.head_object(Bucket=storage.bucket, Key=key).get("Metadata", {})
        except Exception as error:
            return _storage_failure("Reading metadata", error, "Job storage")
        if metadata.get("mtime") != "1":
            return Result("Job storage", "fail", "The storage does not keep object metadata")
    finally:
        storage.delete(job_id)
    return Result("Job storage", "ok", f"listing and metadata work under {PREFIX} in bucket {storage.bucket}")


# --- Database ---------------------------------------------------------------

DATABASE_HINT = (
    "Check the URL in secrets/database_url (or DATABASE_URL), and that the provider accepts connections "
    "from this machine's address."
)


def check_database(config, connect: Callable | None = None) -> Result:
    """Sign in to a managed billing database as the API does, and see that
    the connection is encrypted. The error's type only: its text can hold the
    URL, and with it the password."""
    from urllib.parse import quote, urlsplit, urlunsplit

    from app.config import effective_database_url

    url = effective_database_url(config)
    parts = urlsplit(url)
    password_file = Path(config.secrets_dir) / "postgres_password"
    if parts.password is None and password_file.is_file():
        # As app.billing does: Compose keeps the password out of the URL.
        password = quote(password_file.read_text(encoding="utf-8").strip(), safe="")
        netloc = f"{parts.username}:{password}@{parts.hostname}" + (f":{parts.port}" if parts.port else "")
        url = urlunsplit(parts._replace(netloc=netloc))
    try:
        if connect is None:
            import psycopg

            connect = psycopg.connect
        with connect(url, connect_timeout=REQUEST_TIMEOUT) as connection:
            connection.execute("SELECT 1")
            encrypted = bool(connection.pgconn.ssl_in_use)
    except Exception as error:
        return Result("Database", "fail", f"cannot sign in at {parts.hostname}: {type(error).__name__}", DATABASE_HINT)
    if not encrypted:
        return Result("Database", "warn", f"signed in at {parts.hostname}, without TLS",
                      "Add sslmode=verify-full and sslrootcert=<the provider's CA file> to the URL in "
                      "secrets/database_url.")
    return Result("Database", "ok", f"signed in at {parts.hostname}, with TLS")


# --- Running ----------------------------------------------------------------

def run_checks(config, features: Collection[str] | None = None) -> list[Result]:
    """Test the services of the features that are on, each result with its
    feature. With features, only theirs and those they need, as a setup of
    one feature tests it; a feature with nothing outside the server to test
    gets one skip saying so."""
    from app.config import tunnel_enabled
    from app.features import BY_KEY
    from app.job_storage import uses_bucket

    wanted: set[str] | None = None
    if features is not None:
        wanted = set()
        pending = list(features)
        while pending:
            key = pending.pop()
            if key not in wanted:
                wanted.add(key)
                pending.extend(BY_KEY[key].needs)
    results: list[Result] = []

    def add(feature: str | None, on: bool, check: Callable[[], Result | list[Result]], skip: Result | None = None):
        if wanted is not None and feature not in wanted:
            return
        if on:
            produced = check()
            for result in produced if isinstance(produced, list) else [produced]:
                results.append(replace(result, feature=feature))
        elif skip is not None and wanted is None:
            results.append(replace(skip, feature=feature))

    add(None, True, lambda: check_redis(config))
    add("admin_web", config.admin_web.enabled, lambda: check_admin_web(config))
    add("object_storage", bool(config.storage.bucket), lambda: check_storage(config))
    # The hub's own bucket of a home cluster is no feature: only a full check tests it.
    add("job_storage" if config.jobs.storage == "s3" else None, uses_bucket(config),
        lambda: check_job_storage(config))
    add("outsourcing", config.outsource.provider == "runpod", lambda: check_runpod(config),
        Result("Outsourcing", "skip", "OUTSOURCE_PROVIDER=none"))
    add("billing", config.billing.google_play,
        lambda: [check_client_ids(config), check_google_play(config)],
        Result("Google", "skip", "BILLING_PROVIDERS does not list google_play"))
    add("stripe", config.billing.stripe, lambda: check_stripe(config),
        Result("Stripe", "skip", "BILLING_PROVIDERS does not list stripe"))
    add("provider_backups", config.database.backups == "provider", lambda: check_database(config))
    add("tunnel", tunnel_enabled(config), lambda: check_tunnel(config),
        Result("Cloudflare Tunnel", "skip", "COMPOSE_PROFILES does not list cloudflare"))
    add("offsite", config.offsite.enabled, lambda: check_offsite(config),
        Result("Off-site backups", "skip", "OFFSITE_BACKUP_BUCKET is not set"))
    add("error_reports", bool(config.error_report.url), lambda: check_error_report(config),
        Result("Error reports", "skip", "ERROR_REPORT_URL is not set"))
    add("youtube_account", config.secrets.youtube_cookies is not None, lambda: check_youtube_account(config),
        Result("YouTube account", "skip", "there is no secret file youtube_cookies.txt"))
    for key in sorted(wanted or ()):
        if not any(result.feature == key for result in results):
            title = BY_KEY[key].title
            detail = ("nothing outside the server to test; check tests it" if BY_KEY[key].enabled(config)
                      else "it is off")
            results.append(Result(title, "skip", detail, feature=key))
    return results


LABELS = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL", "skip": "SKIP"}


def format_results(results: list[Result]) -> list[str]:
    width = max(len(result.name) for result in results)
    lines = []
    for result in results:
        lines.append(f"{LABELS[result.status]}  {result.name.ljust(width)}  {result.detail}")
        if result.hint:
            lines.append(f"      {' ' * width}  -> {result.hint}")
    return lines
