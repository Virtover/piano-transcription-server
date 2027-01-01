# ⚙️ Configuration and environment

## 🧭 How configuration works

Each place holds one kind of thing, so the server's settings are the same on every deployment, and what belongs to Docker Compose or to Kubernetes stays with it:

| Place | Holds | Read by |
| --- | --- | --- |
| `server.env`, from [server.env.example](../server.env.example) | **The server's settings**: limits, workers, the database's backups, and the optional features. Every setting below unless it says otherwise. | the server, on every deployment |
| `.env`, from [.env.example](../.env.example) | **What Docker Compose itself reads**: `COMPOSE_PROFILES`, `ADMIN_WEB_MODE`, `API_BIND_ADDRESS`, `POSTGRES_DATA_LOCATION`, `WORKER_GPU_BUILD`, and on a [home cluster's hub](cluster.md) `HUB_ADDRESS`, `HUB_BIND_ADDRESS`, `HUB_REGISTRY`, `COMPOSE_FILE`, `COMPOSE_PATH_SEPARATOR`, under Docker Desktop `HOST_DISK_PROBE`, `WORKER_MEMORY_LIMIT`, and `WORKER_PROCESSOR`. The services get it too, so the server reads `COMPOSE_PROFILES` and `ADMIN_WEB_MODE` from it. | Docker Compose |
| `node.env` | **A home cluster's node only**: its name, the hub's address, and any setting this device should have its own value of; everything else comes from the hub. See [Home cluster](cluster.md). | Docker Compose and the node's worker |
| `docker-compose.yml`, `deploy/kubernetes/base/wiring.yaml` | **Wiring**: container paths and service addresses (`REDIS_URL`, `DATA_DIR`, `DATABASE_PATH`, `DATABASE_BACKUP_DIR`, `DEPLOYMENT`), fixed per deployment. The code defaults suit local development outside containers. | the server |
| `deploy/kubernetes/` | **Kubernetes only**: `cluster.env`, the cluster's own choices such as the registry, GPU nodes, and scaling (see [Cluster choices](kubernetes.md#-cluster-choices)); and `settings.env`, a copy of `server.env` | Kubernetes, through `scripts/kube.py` |
| `./secrets` | **Secrets**, one file each, mounted read-only at `/run/secrets`. Never read from an env file or the environment, and never in logs or error messages. See [Secrets](#-secrets). | the server |

* **A line in the wrong file is moved.** `python scripts/server.py start`, `restart`, and `restore`, and `python scripts/setup.py`, put each line in its file, and say what moved, by name only. A `.env` from before `server.env` existed, which held everything, is split into both on the first start, with its values; the old file is kept as `.env.before-split`. Until then, Compose reads both files, so nothing stops working.
* **A move never changes a value.** The result is compared with the files before, setting by setting, and written only if every setting keeps its value; each file is written whole, keeping its permissions. A setting in both files keeps the value of the file it belongs to, and the other line becomes a comment. A value written over several lines is not moved: the scripts say so and change nothing.
* **The process environment overrides both files**, and `server.env` overrides `.env`. Empty values count as unset.

All settings are validated when a service starts. An invalid value stops the service with a message that names the variable. A variable that starts with `WORKER_`, `BILLING_`, `OUTSOURCE_`, `STORAGE_`, `RUNPOD_`, `GOOGLE_PLAY_`, `CLOUDFLARE_`, `OFFSITE_`, or `ERROR_REPORT_` but is not a known setting is reported as a warning with the closest known name, for example `Unknown setting WORKER_BATCHSIZE; did you mean WORKER_BATCH_SIZE?`.

### 🧩 Optional features

A basic server needs no setting: `python scripts/server.py start` runs it with every feature below off. Each feature is turned on in one way, needs what its row says, and cannot be on with what it excludes. `check` lists which are on, refuses a feature that misses something, and warns about settings of a feature that is off, because they do nothing.

| Feature | On with | Needs | Secrets | Guide |
| --- | --- | --- | --- | --- |
| Password protection | the secret file `server_password` | | `server_password` | [Password protection](setup.md#-password-protection) |
| HTTPS through a Cloudflare Tunnel | `cloudflare` in `COMPOSE_PROFILES` | | `cloudflare/tunnel_token` | [Cloudflare Tunnel](cloudflare-tunnel.md) |
| Admin web page | `ADMIN_WEB_MODE=read-only` or `read-write`, and `admin` in `COMPOSE_PROFILES` | the tunnel | created by `scripts/server.py` | [Admin web page](administration.md#-admin-web-page) |
| Billing with Google Play and Google sign-in | `google_play` in `BILLING_PROVIDERS` | | `google_play_service_account.json` | [Google Play billing](google-play-billing.md) |
| Billing with Stripe | `stripe` in `BILLING_PROVIDERS` | | `stripe/stripe_api_key`, `stripe/stripe_webhook_secret` | [Stripe billing](stripe-billing.md) |
| Backups by the database's provider | `DATABASE_BACKUPS=provider` | a managed PostgreSQL | | [Managed Redis and PostgreSQL](architecture.md#managed-redis-and-postgresql) |
| Off-site backups | `OFFSITE_BACKUP_BUCKET` | the server's own backups: not with `DATABASE_BACKUPS=provider` | `offsite_backup_access_key`, `offsite_backup_secret_key` | [Off-site copies](#off-site-copies) |
| Object storage | `STORAGE_BUCKET` | | `storage_access_key`, `storage_secret_key` | [Object storage](#object-storage) |
| Job files in object storage | `JOB_STORAGE=s3` | object storage, for this server alone | | [Job storage](architecture.md#job-storage) |
| Outsourcing to RunPod | `OUTSOURCE_PROVIDER=runpod` | object storage | `runpod_api_key`, optionally `runpod_read_api_key` | [Outsourcing to RunPod](runpod.md) |
| Ensemble transcriptions | `WORKER_ENSEMBLE=true`, the default; `false` turns them off | | | [Ensemble transcriptions](architecture.md#-ensemble-transcriptions) |
| Error reports | `ERROR_REPORT_URL` | | `error_report_token` | [Error reports](#error-reports) |
| YouTube account | the secret file `youtube_cookies.txt` | | `youtube_cookies.txt` | [YouTube account](#youtube-account) |
| Metrics for scaling | the secret file `metrics_token` | | `metrics_token` | [Metrics for scaling](architecture.md#-metrics-for-scaling) |

`python scripts/setup.py` sets features up and turns them off; see [Setting up features](setup.md#-setting-up-optional-features). `python -m app.config features --json` lists them with their state and what is missing, for scripts and agents; `--feature outsourcing` lists only that one, by its key. `check --json` gives every problem with the settings and secret files it names, its feature, and for some a fix a script can make, such as a rename; with `--online --feature outsourcing`, it tests only that feature's services and those it needs. `validate NAME VALUE` says whether the server would accept a value. The table is `FEATURES` in `app/features.py`, which validation reads, and a test keeps this list and the blocks of `.env.example` in step with it.

### ✅ Checking the configuration

```shell
docker compose run --rm api python -m app.config check
```

The command validates everything, prints the resolved configuration with secrets masked, and exits with code `1` on errors, and it says which lines are in the wrong one of the two files. Outside Docker, run `python -m app.config check --secrets-dir secrets`, which reads `.env` and `server.env`; `--env-file` chooses other files.

It works offline, so it cannot tell whether a key is *correct*. Add `--online` to test each configured service with the real credentials:

```shell
docker compose run --rm api python -m app.config check --online
```

| Service | Tested when | What is tested |
| --- | --- | --- |
| Storage | `OUTSOURCE_PROVIDER=runpod` or `JOB_STORAGE=s3` | Uploads a small object, downloads it through a presigned URL like the RunPod handler, and deletes it. |
| RunPod | `OUTSOURCE_PROVIDER=runpod` | The endpoint's health, and its settings against the requirements below: image, `STORAGE_ENDPOINT`, allowed CUDA versions, execution timeout, workers, scaling, and idle timeout. |
| Google sign-in | `google_play` in `BILLING_PROVIDERS` | The format of `GOOGLE_OAUTH_CLIENT_IDS`. Google can only confirm a client ID with a signed-in user's token. |
| Google Play | `google_play` in `BILLING_PROVIDERS` | Lists the products with the service account and compares them with `BILLING_PRODUCTS`. |
| Stripe | `stripe` in `BILLING_PROVIDERS` | The API key's read access, and the prices against `BILLING_PRODUCTS` and `BILLING_SUBSCRIPTIONS`. |
| Error reports | `ERROR_REPORT_URL` is set | Sends a test report, which the website shows as an info entry. |

Each result is `OK`, `WARN`, `FAIL`, or `SKIP`, and every warning or failure names the likely fix. The command exits with code `1` if any check fails. It never prints secrets or presigned URLs.

### 📋 External service requirements

```shell
docker compose run --rm api python -m app.config requirements
```

Prints what the external services must provide for outsourcing, sign-in, and billing: each requirement, its value, and the reason. Values are calculated from the configuration and the code, so they cannot go out of date. For example, the GPU endpoint's minimum execution timeout follows `OUTSOURCE_TIMEOUT`, and its requests per worker follow `WORKER_MODEL_MEMORY_GIB` and `WORKER_MEMORY_PER_JOB_GIB`. Requirements are stated as what they must achieve, not as a provider's setting names, so they stay valid when a provider changes its console. Those marked `[checked]` are verified by `check --online`. Add `--json` for scripts and AI agents. `--section "GPU endpoint"` prints only that section, and `--feature outsourcing` prints only the sections of that feature; both repeat and combine, and they match without case.

### 🔎 One setting

```shell
python -m app.config describe OUTSOURCE_TIMEOUT runpod_api_key
```

Prints what a setting or secret is without reading the code and this page: the file it belongs in (`server.env`, `.env`, or `secrets/`), its value in the current configuration (for a secret only whether the file exists), its default and description from this page with the line they are on, and the features that use it. Old names say what replaced them, and a misspelled name gets suggestions. Add `--json` for scripts and AI agents. The images do not contain `docs/`, so run it on the host, with the Python of the test environment.

### ⏱️ Value formats

* **Durations** use a number and a unit: `s`, `m`, `h`, `d`, or `w`, for example `2s`, `10m`, `1.5h`, `30d`. A plain number is rejected, so `600` cannot be mistaken for minutes.
* **`auto` or a number:** `WORKER_THREADS`, `WORKER_BATCH_SIZE`, and `WORKER_MAX_CONCURRENCY` accept `auto` or a positive integer.
* **Lists and mappings** are JSON on one line, for example `GOOGLE_OAUTH_CLIENT_IDS=["id-1","id-2"]`.
* Comments go on their own lines in `.env` and `server.env`.

## 📋 Settings

### Limits

| Variable | Default | Description |
| --- | --- | --- |
| `MAX_VIDEO_LENGTH_MINUTES` | `120` | Maximum video or uploaded file length in minutes. Set to `unlimited` to remove this limit. |
| `MAX_UPLOAD_SIZE_MB` | `200` | Maximum size of an uploaded file in MB. Set to `unlimited` to remove this limit; this can use substantial disk space. |
| `MAX_ACTIVE_JOBS` | `50` | Transcriptions being uploaded, checked, queued, or run at once, from all users. Further requests get `429`. Set to `unlimited` to remove this limit; this also removes the total upload/job-count guard. |
| `MIN_FREE_DISK_GIB` | `2` | Disk space in GiB always left free on the data disk (`/data`). A job whose files, estimated from its length and mode (about 0.2 MB a second for piano, 0.45 MB for ensemble), would leave less waits and is offered again every minute, here or to another device, and fails with `storage_full` after half an hour; a job whose disk fills up during it is tried once more. New submissions get `503` with `storage_full` while less is free. The API logs a warning under twice this, and an error and an error report under it. `0` turns the guard off. |
| `MAX_ACTIVE_JOBS_PER_USER` | `5` | The same for one signed-in user. Set to `unlimited` to remove this per-user limit. Only applies with billing; without it, all clients are one anonymous user and only `MAX_ACTIVE_JOBS` applies. |
| `SOURCE_URL_ALLOWED_HOSTS` | see below | JSON list of hosts accepted as transcription sources. Subdomains match too. |
| `VIDEO_SITE_COOLDOWN` | `30m` | How long links to a video site are refused after it rate-limits this server or asks it to prove it is not a bot. Each further incident in a row doubles it. Other sites and uploads are not affected. See [When a video site refuses the server](api.md#-when-a-video-site-refuses-the-server). |
| `VIDEO_SITE_MAX_COOLDOWN` | `1d` | The longest that doubling goes. Incidents stop counting as in a row once this long has passed without one. |
| `VIDEO_SITE_TIMEOUT_COOLDOWN` | `2m` | How long links to a video site are refused after it timed out 3 times within 5 minutes. Each further time in a row doubles it, up to `VIDEO_SITE_COOLDOWN`. A single timeout refuses nothing. |
| `VIDEO_SITE_INTERVAL` | `3s` | Least time between the starts of two requests that read a link from the same video site, from the API and the workers together. `0s` turns spacing off. Longer intervals make users wait for link checks when many arrive at once. |
| `MAX_VIDEO_CHECKS` | `4` | Video links checked at once, for their length and cost, by every API replica together. Each check runs `yt-dlp` for up to a minute. A request that finds no place within 10 seconds is answered `503` with `Retry-After`, and so is one that finds 16 others checking or waiting in its API replica, at once, so checks never take all the threads that job status and downloads need. Set to `unlimited` to remove this limit. |
| `MAX_FAILED_VIDEO_CHECKS` | `10` | Different links of one client whose check failed within `FAILED_VIDEO_CHECK_WINDOW`: the video was unavailable, the link unsupported, or its length unreadable. Past it, that client's links are answered `429` with `Retry-After` and the error code `too_many_failed_links`, without running `yt-dlp`, until the oldest failure leaves the window; links checked already are still answered, and uploads are not affected. Sending the same link again never counts twice, and a busy server or a site that refuses or does not answer never counts. A client is a signed-in user, or without billing the address connecting to the API: behind a proxy or Cloudflare Tunnel, all clients without sign-in share it. Developer accounts are never refused. Set to `unlimited` to remove this limit. |
| `FAILED_VIDEO_CHECK_WINDOW` | `5m` | How long a failed link counts toward `MAX_FAILED_VIDEO_CHECKS`. |
| `VIDEO_SITE_MAX_DOWNLOADS` | `2` | Downloads from one video site at once, from all workers together, including downloads with the information the link check saved. Further jobs wait for a place. Set to `unlimited` to remove this concurrency limit. |
| `RESULT_RETENTION` | `1h` | How long a finished job can be retrieved: its status and, when completed, its MIDI file. Counted from when the job completed, failed, or was cancelled. Then the job is gone (`404`) and its files are deleted at the next cleanup. `GET /api/server-info` returns it as `result_retention_seconds`. Longer periods keep more files on disk. |
| `RESULT_DOWNLOAD` | `link` | With `JOB_STORAGE=s3`, how the MIDI download answers. `link`: `307` with a signed link to the bucket, which apps must follow without their `Authorization` header; the file does not pass through the API. `api`: the API reads the file from the bucket and sends it, as with `JOB_STORAGE=local`, so apps need nothing new and the bucket need not be reachable from the internet, as one on a [home cluster's hub](cluster.md). MIDI files are a few KB; the API refuses to send an object over 16 MB. |
| `CLEANUP_INTERVAL` | `10m` | How often the cleanup service deletes the files of expired jobs, and with `JOB_STORAGE=s3` how often the leading API deletes them from the bucket. A file can stay up to this long after its job expires, but cannot be downloaded. |

### Worker

| Variable | Default | Description |
| --- | --- | --- |
| `WORKER_THREADS` | `auto` | CPU threads for PyTorch and ffmpeg. `auto` uses physical cores minus two; a number is capped at the physical core count. |
| `WORKER_ENFORCE_CPU` | `false` | Ignore available CUDA GPUs and run the local worker on CPU. Useful for testing or when the GPU should be reserved for another workload. |
| `WORKER_ENSEMBLE` | `true` | Turn off [ensemble transcriptions](architecture.md#-ensemble-transcriptions), every instrument of a recording in its own MIDI track, made by dettato beside piano jobs: `false`. On RunPod the endpoint reads the same default, so set `false` there too when you turn it off here. Was `WORKER_ARRANGEMENT`. |
| `WORKER_GPU_RESERVE_GIB` | `auto` | VRAM reserved on each GPU for what is loaded once: all models, GPU kernels, and library handles. `auto` is `1.25`, or `1.0` with `WORKER_ENSEMBLE=false`; a number overrides it. Was `WORKER_MODEL_MEMORY_GIB`. See [GPU memory and batching](#-gpu-memory-and-batching). |
| `WORKER_MEMORY_PER_JOB_GIB` | `1.1` | VRAM budget for each concurrent GPU transcription job. |
| `WORKER_ENSEMBLE_MEMORY_GIB` | `2.25` | VRAM that one ensemble job holds at its peak, for a song of any length. It is both the memory of a job's place and what each of its phases takes from the GPU budget. On GPUs without native bfloat16 (compute capability below 8.0, such as the GTX 10 series and Turing), which run the models in float32, 1.25 times this is used. Only while `WORKER_ENSEMBLE` is on, which is the default. Was `WORKER_ARRANGEMENT_MEMORY_GIB`. |
| `WORKER_CPU_RESERVE_GIB` | `2.0` | RAM reserved for the loaded models when CPU `WORKER_BATCH_SIZE=auto` estimates how many jobs fit. This is a planning reserve, not a hard memory limit. It does not affect GPU batching. Was `WORKER_CPU_MODEL_MEMORY_GIB`. |
| `WORKER_CPU_MEMORY_PER_JOB_GIB` | `2.0` | RAM estimated for each additional concurrent CPU transcription job when CPU `WORKER_BATCH_SIZE=auto` estimates capacity. Increase it if CPU jobs cause memory pressure; decrease it only when measurements show more jobs fit. It does not affect GPU batching. |
| `WORKER_CPU_ENSEMBLE_MEMORY_GIB` | `3.0` | RAM estimated for each concurrent CPU ensemble job. With `WORKER_ENSEMBLE` on, the CPU estimate uses the larger of this and `WORKER_CPU_MEMORY_PER_JOB_GIB`, because any thread may run an ensemble job. It does not affect GPU batching. Was `WORKER_CPU_ARRANGEMENT_MEMORY_GIB`. |
| `WORKER_BATCH_SIZE` | `auto` | Maximum jobs combined into one model batch. `auto` uses each GPU's job capacity, or the lower of CPU thread capacity and the available-RAM estimate on CPU. A number is lowered to a GPU's capacity. In CPU mode, it is also the number of worker threads. See [below](#choosing-other-values). |
| `WORKER_BATCH_TIMEOUT` | `2s` | Maximum wait for jobs that are reading their audio, before running a partial batch. A job alone does not wait. |
| `WORKER_MAX_CONCURRENCY` | `auto` | Optional cap on concurrent GPU jobs. It can only lower the capacity calculated from VRAM. |
| `WORKER_MIN_FREE_RAM_GIB` | `1` | RAM in GiB always left free for a local worker (`app/memory.py`). A job starts only when its need, estimated from its mode and length (about 0.15 GiB plus 0.5 MiB a second for piano; 0.35 GiB plus 0.12 MiB a second, up to an hour, for ensemble, plus 40 MiB and 0.018 MiB a second for either mode's piano levels; plus 0.9 or 1.7 GiB the first time a worker runs that kind of job), beside what the running jobs reserved, leaves this free; otherwise it is offered again every 30 s, here or to another device. A job with no other job running here always starts. Free RAM is the container's own when it has a limit (`WORKER_MEMORY_LIMIT`, or a Kubernetes limit), without the file cache, and never more than the machine has available. `0` keeps nothing free. |
| `WORKER_TEMPO_MAP` | `true` | Give the MIDI the beats and bars of the recording: a tempo change at every beat, one quarter note each, and time signatures from the downbeats. Notes keep their timing. See [Tempo map](architecture.md#-tempo-map). `false` writes everything at a fixed 120 BPM. On RunPod, set it on the endpoint. |
| `WORKER_LYRICS` | `true` | Lyrics from a video link's captions in the language sung: the uploader's track in it, else the site's automatic one, written by the same yt-dlp run as the audio and served by `GET /api/transcriptions/{job_id}/lyrics` ([Lyrics](api.md#-lyrics)). Read by the API, which chooses the track when it checks the link, and by the worker that downloads. `false` fetches no captions. |
| `WORKER_BUSY_UTILIZATION` | `90` | In a [home cluster](cluster.md), placing jobs by load: a device whose GPU, or CPU for a CPU worker, is at least this busy in percent, averaged over the last 20 seconds and counting every program on it, or whose GPU lacks the VRAM one more job needs, leaves a new job to a device that is less busy, has a free place, and has that VRAM. When every device is busy, the job runs where it is. Without nodes it changes nothing. |

### Billing

| Variable | Default | Description |
| --- | --- | --- |
| `BILLING_PROVIDERS` | `[]` | JSON list of where minutes are sold: `["google_play"]`, `["stripe"]`, or both. Empty: billing is off. Balances are shared, and each app build sells through one of them. `BILLING_PROVIDER`, with one provider or `none`, remains accepted as a deprecated alias. |
| `BILLING_PRODUCTS` | `{}` | JSON mapping of product IDs to transcription minutes. The ID is the product's in Google Play and the lookup key of its price at Stripe. |
| `FREE_MINUTES` | unset | Each user's free minutes: their own balance, renewed to this amount every `FREE_MINUTES_INTERVAL` and spent before paid minutes. Unused ones expire. Omit to disable. The API calls this balance `monthly_minutes`, whatever the interval. |
| `FREE_MINUTES_INTERVAL` | `30d` | How often the free minutes are renewed, on a fixed schedule from each user's sign-up: any duration, such as `7d` or `12h`, not necessarily a month. The API gives it as `free_minutes_period`. `FREE_MINUTES_PERIOD` remains accepted as a deprecated alias. |
| `BILLING_SUBSCRIPTIONS` | `{}` | JSON mapping of subscription product IDs, in Google Play and as lookup keys at Stripe, to plans: `{"sub_pro": {"name": "Pro", "minutes": 100, "base_plan": "pro-monthly"}}`. Each paid period of a plan gives its `minutes`, or `"unlimited"`, as the user's monthly minutes, in place of `FREE_MINUTES`; unused ones expire when the period ends. A plan's period is its billing period in Play Console, from one payment to the next renewal: `FREE_MINUTES_INTERVAL` does not apply to it, and it need not be a month (a weekly or yearly base plan gives its minutes each week or year). Levels follow the minutes, unlimited highest; two plans may share neither a name nor minutes. `base_plan` is the base plan the apps buy, the subscription's first without it. An optional `max_video_length_minutes` lets the plan's subscribers send longer videos than `MAX_VIDEO_LENGTH_MINUTES`; a value not above it is ignored, and `check` and the API's start warn about it. See [Subscriptions](google-play-billing.md#subscriptions). |
| `WELCOME_MINUTES` | `0` | Minutes given once to each new account, as paid minutes that never expire. An account deleted and made again is not given them again. `0` turns them off. |
| `SUPPORT_MESSAGE` | unset | The invitation to support the project the apps show while the server charges for nothing (`support_message` in `server-info`), at most 500 characters of plain text. The apps keep the last one they read. Unset: the apps' own text. |
| `BILLING_UNLIMITED_HEAVY_USE_MINUTES` | `600` | An unlimited subscription is never refused for its use. Once an account has started this many minutes of jobs in the last 24 hours, its jobs run `BILLING_UNLIMITED_HEAVY_USE_JOBS` at a time and never on RunPod, so that one account cannot take every worker or run up the provider's bill. |
| `BILLING_UNLIMITED_HEAVY_USE_JOBS` | `1` | How many jobs an unlimited account in heavy use may have in progress at once, in place of `MAX_ACTIVE_JOBS_PER_USER`. A submission past it gets the usual `429` and can be sent again when one finishes. |
| `DATABASE_BACKUPS` | `server` | Who backs up the billing database. `server`: the API, every `DATABASE_BACKUP_INTERVAL`, as described in [Billing database backups](#-billing-database-backups). `provider`: the provider of a [managed database](architecture.md#managed-redis-and-postgresql), which must then keep point-in-time backups; the server makes none, off-site copies cannot be on, and `check` warns as a reminder. |
| `DATABASE_BACKUP_INTERVAL` | `15m` | How often the server backs up the billing database, with `DATABASE_BACKUPS=server`. |
| `DATABASE_BACKUP_KEEP_ALL` | `1d` | Every backup younger than this is kept. See [Which backups are kept](#which-backups-are-kept). |
| `DATABASE_BACKUP_KEEP_HOURLY` | `2d` | Then the first backup of each hour, up to this age. `0s` turns a step off. |
| `DATABASE_BACKUP_KEEP_DAILY` | `14d` | Then the first of each day. |
| `DATABASE_BACKUP_KEEP_WEEKLY` | `8w` | Then the first of each week. |
| `DATABASE_BACKUP_KEEP_MONTHLY` | `0s` | Then the first of each month; off by default. |
| `DATABASE_BACKUP_RETENTION` | unset | Optional upper limit: older backups are deleted whatever the steps keep. The newest backup is always kept. |
| `JOB_DIAGNOSTICS_RETENTION` | `30d` | Age after which job diagnostics records are deleted. See [Job diagnostics](architecture.md#-job-diagnostics). |
| `GOOGLE_OAUTH_CLIENT_IDS` | `[]` | Public OAuth client IDs whose Google ID tokens are accepted. Required for billing. |
| `GOOGLE_PLAY_PACKAGE_NAME` | unset | Android package name used for Google Play verification. Required for billing. |
| `GOOGLE_PLAY_VOIDED_PURCHASES_INTERVAL` | `1h` | How often refunded and charged-back purchases are read from Google Play, and their minutes taken back. See [Refunds](google-play-billing.md#-refunds-and-chargebacks). |
| `STRIPE_RETURN_URL` | unset | This server's page Stripe sends the browser back to: `https://<server>/api/billing/stripe/return`. Required for Stripe. |
| `STRIPE_MANAGED_PAYMENTS` | `true` | Sell with Stripe as merchant of record, which handles VAT, disputes, and payment support. See [Stripe billing](stripe-billing.md#-setting-it-up). |
| `STRIPE_SYNC_INTERVAL` | `5m` | How often purchases and changes whose webhook did not come are read from Stripe. |
| `STRIPE_PAYMENT_GRACE` | `3d` | How long a plan stays after its paid period while Stripe retries a failed renewal payment. |
| `STRIPE_CURRENCIES` | every currency the European Central Bank publishes a rate for but CNY: `["eur","usd","gbp","chf","czk","sek","nok","dkk","ron","huf","isk","cad","aud","nzd","jpy","krw","hkd","sgd","myr","php","thb","idr","inr","ils","try","brl","mxn","zar"]` | Currencies every Stripe price is also sold in, at amounts the server sets from its own price and the European Central Bank's reference rates: two significant figures less one minor unit, as 4.49 EUR for 18.99 PLN, taxes included. Apps show the buyer's, which checkout then charges. `[]` sells in the prices' own currency alone. See [Local prices](stripe-billing.md#-local-prices). |
| `STRIPE_PRICE_DRIFT` | `5` | How far, in percent, the rates may move a local amount before a new price replaces the old one. Subscriptions keep the price they were bought at. |

`google_play` in `BILLING_PROVIDERS` also requires the secret `google_play_service_account.json`. The API refuses to start if the package name, the OAuth client IDs, or the secret is missing. See the [Google Play billing guide](google-play-billing.md). `stripe` requires `STRIPE_RETURN_URL`, the client IDs, and the secrets `stripe/stripe_api_key` and `stripe/stripe_webhook_secret`; see [Stripe billing](stripe-billing.md). The optional complete URL secret file is named `database_url` (not an environment variable).

Production billing is PostgreSQL. The Compose `postgres` service is
reachable only on the internal Compose network, and keeps its live database
where `POSTGRES_DATA_LOCATION` says; see [Where the database is
kept](#where-the-database-is-kept). `python scripts/server.py start` creates a
random `secrets/postgres_password` when it is missing. PostgreSQL uses it only
when it creates the database, so changing the file later does not change the
password of an existing database.
Backups are verified custom-format `pg_dump` files. To move an existing
SQLite database, stop the old stack, start only PostgreSQL, and run the
one-time migration command:

**Windows (PowerShell)**

```powershell
docker compose down
docker compose up -d --wait postgres
docker compose run --build --rm --no-deps api python -m app.migrate_billing /billing/billing.sqlite3 "postgresql://billing@postgres:5432/billing"
```

**macOS and Linux**

```bash
docker compose down
docker compose up -d --wait postgres
docker compose run --build --rm --no-deps api python -m app.migrate_billing /billing/billing.sqlite3 "postgresql://billing@postgres:5432/billing"
```

The migration reads the PostgreSQL password from
`secrets/postgres_password`; it is not part of the command. It validates the
SQLite source, copies all billing tables, and compares row counts. If the
command reports `Billing migration completed and validated.`, start the full
stack with `docker compose up -d`.

The command validates SQLite integrity, copies all billing tables, and compares
row counts. It is never run automatically at startup. PostgreSQL schema setup is
serialized with an advisory lock so concurrent API/worker starts cannot
partially initialize it. `python -m app.backups
now` creates and verifies a `billing-<timestamp>.dump`; `fetch` validates
off-site dumps with `pg_restore --list` before exposing them for restore.

### Object storage

One S3-compatible bucket, for example on Cloudflare R2, serves two purposes: outsourcing hands audio to RunPod through it (`OUTSOURCE_PROVIDER=runpod`), and `JOB_STORAGE=s3` keeps job files in it. Its keys are the secrets `storage_access_key` and `storage_secret_key`. `python -m app.config requirements` lists what the bucket must allow for the features you turned on.

| Variable | Default | Description |
| --- | --- | --- |
| `STORAGE_ENDPOINT` | unset | The bucket's S3 endpoint, for example `https://<account-id>.eu.r2.cloudflarestorage.com`. The RunPod endpoint needs the same value; see [Outsourcing to RunPod](runpod.md). |
| `STORAGE_BUCKET` | unset | The bucket. With `JOB_STORAGE=s3`, no other server may use it. |
| `STORAGE_REGION` | `auto` | Storage region. `auto` for Cloudflare R2. |

### Job storage

Where each job's files are kept: the uploaded file, the video information the API saved for the download, and the MIDI result.

| Variable | Default | Description |
| --- | --- | --- |
| `JOB_STORAGE` | `local` | `local` keeps them in the `data` volume, which the services of one machine share; on a [home cluster's](cluster.md) hub, in its own bucket, which its nodes reach. `s3` keeps them in the [object storage](#object-storage) bucket under `jobs/<job_id>/`, so API replicas and workers on several machines can share them; the `data` volume then holds only each attempt's scratch files, under `work/`. With `s3`, `GET /api/transcriptions/<job_id>/midi` answers `307` with a signed link to the file, valid for 5 minutes, instead of the file itself. See [Job storage](architecture.md#job-storage). |

| `JOB_MAX_ATTEMPTS` | `3` | Attempts at a job whose worker stopped mid-job, as a crash, a restart past its grace, or a device of a [home cluster](cluster.md) that lost power or its network. Until the last, the job is queued again, keeping its reservation; then it fails and is refunded. An upload whose file is gone fails at once. `1` fails at the first interruption, as before. A file that crashes the worker is tried this many times at most. |

Changing `JOB_STORAGE` keeps finished results downloadable: each job remembers where its result is. Queued jobs whose files are where the old setting put them fail; change it when no job is queued, for example during a planned restart.

### Outsourcing

When local GPUs are overloaded, jobs can run on RunPod Serverless. Only the model runs remotely; downloading and converting stay on this server. Audio reaches RunPod through the [object storage](#object-storage) bucket, which outsourcing needs. See [Outsourcing to RunPod](runpod.md) and [how routing works](architecture.md#-outsourcing).

| Variable | Default | Description |
| --- | --- | --- |
| `OUTSOURCE_PROVIDER` | `none` | `none` or `runpod`. With `none`, nothing is outsourced and the `remote-worker` service is not needed. |
| `OUTSOURCE_ROUTING` | `local_first` | `local_first` uses the local wait threshold; `remote_first_overflow` tries RunPod for every new job and uses local capacity when RunPod is full; `remote_first_fallback` queues every new job remotely and leaves local capacity idle unless a remote job fails and fallback is enabled. |
| `OUTSOURCE_LOCAL_FIRST_MAX_WAIT` | `30s` | Only in `local_first`: outsource a job when its estimated local wait is longer than this. The estimate is a whole number of average local job durations, so a value below that average outsources as soon as every local slot is busy. `0s` always does. Remote-first modes do not use a local wait threshold. `OUTSOURCE_MAX_WAIT` remains accepted as a deprecated alias. |
| `OUTSOURCE_MAX_CONCURRENCY` | `4` | In `local_first` and `remote_first_overflow`, the maximum jobs assigned to the remote backend at once. In `remote_first_fallback`, it limits simultaneously running remote jobs while additional jobs wait in the remote-pending queue. `auto`: the RunPod endpoint's max workers times the requests one worker takes. See [below](#outsource_max_concurrencyauto). |
| `OUTSOURCE_TIMEOUT` | `15m` | How long a remote job may take, including RunPod's queue and cold start. It is then cancelled. |
| `OUTSOURCE_FALLBACK_LOCAL` | `true` | When a remote job fails or times out, put it back on the local queue instead of failing it. |
| `OUTSOURCE_MAX_AUDIO_MB` | `512` | Read by the RunPod handler: largest audio file it downloads. |
| `RUNPOD_ENDPOINT_ID` | unset | ID of the RunPod Serverless endpoint. |
| `RUNPOD_API_BASE` | `https://api.runpod.ai/v2` | RunPod API URL. Change it only for local testing with the SDK's test server; the endpoint ID is then not added to the path. |

`OUTSOURCE_PROVIDER=runpod` requires the endpoint ID, both storage settings, and the three secret files below. The API and `remote-worker` refuse to start without them.

#### `OUTSOURCE_MAX_CONCURRENCY=auto`

`auto` sets the limit from RunPod: **max workers × requests per worker**.

* **Max workers** is the endpoint's setting in the RunPod console. The `remote-worker` reads it from RunPod's REST API when it starts and every 10 minutes, so console changes apply without a restart. The API key needs read access to the endpoint's settings.
* **Requests per worker** is how many jobs one RunPod worker transcribes at once: its GPU's job capacity, about 12 on 16 GB. Each worker reports it with every result. Until the first result, 12 is assumed.
* If max workers cannot be read, the limit is 4, and the `remote-worker` logs a warning. The last known value is kept when a later read fails.
* The `remote-worker` starts with enough threads for larger GPUs (24 per worker, at most 64). After raising max workers a lot, restart it so it has threads for the new limit.

A number is easier to reason about, because it limits what your server does: every remote job downloads and converts audio here, from your IP. `auto` suits deployments where the RunPod console should be the one place that sets capacity. Either way, RunPod's max workers is the ceiling on the bill.

### Cloudflare Tunnel

| Variable | Default | Description |
| --- | --- | --- |
| `COMPOSE_PROFILES` | unset | Read by Docker Compose: `cloudflare` starts the `cloudflared` service, which serves the API over HTTPS through a Cloudflare Tunnel. Separate several profiles with commas. |
| `CLOUDFLARE_TUNNEL_HOSTNAME` | unset | The tunnel's public hostname, such as `piano.example.com`, without `https://`. Only `check --online` and `requirements` use it. |

`COMPOSE_PROFILES=cloudflare` also requires the secret file `cloudflare/tunnel_token`; `check` fails without it. See [HTTPS through a Cloudflare Tunnel](cloudflare-tunnel.md).

### Admin web page

Optional. A page for the [admin commands](administration.md#-admin-web-page), on a hostname of its own, behind Cloudflare Access.

| Variable | Default | Description |
| --- | --- | --- |
| `ADMIN_WEB_MODE` | `disabled` | `disabled`, `read-only`, or `read-write`. Read when the service starts. The page can lower it for everyone; only `python scripts/admin.py web restore` raises it again. Also add `admin` to `COMPOSE_PROFILES`, which starts the service. |
| `ADMIN_WEB_HOSTNAME` | unset | The page's hostname, such as `admin.example.com`, on the same tunnel as the API but never the API's own. |
| `ADMIN_WEB_EMAILS` | `[]` | JSON list of the addresses that may use the page, for example `["you@example.com"]`. The page refuses every other address, whatever Access allows. |
| `CLOUDFLARE_ACCESS_TEAM_DOMAIN` | unset | Your Cloudflare Access team domain, such as `example.cloudflareaccess.com`. The page reads the keys that sign Access's tokens from it. |
| `CLOUDFLARE_ACCESS_AUD` | unset | The AUD tag of the Access application that protects `ADMIN_WEB_HOSTNAME`. The page accepts only tokens signed for it. |

With a mode other than `disabled`, every one of these is required, as are the Cloudflare Tunnel and the PostgreSQL billing database; the service does not start otherwise.

### Off-site backups

Optional, and on when `OFFSITE_BACKUP_BUCKET` is set. Then the other values and the secret files `offsite_backup_access_key` and `offsite_backup_secret_key` are required. See [Off-site copies](#off-site-copies).

| Variable | Default | Description |
| --- | --- | --- |
| `OFFSITE_BACKUP_ENDPOINT` | unset | HTTPS S3-compatible endpoint of the backup storage. Plain HTTP is rejected because it would expose backup credentials and data. |
| `OFFSITE_BACKUP_BUCKET` | unset | Bucket for the encrypted billing backups. Setting it turns off-site copies on. |
| `OFFSITE_BACKUP_REGION` | `auto` | Storage region. `auto` for Cloudflare R2. |
| `OFFSITE_BACKUP_RECIPIENT` | unset | The age public key (`age1...`) backups are encrypted to. Not a secret; the private key stays off this server. |

### Error reports

With `ERROR_REPORT_URL` set, the API also reports its own crashes. A process that is killed (out of memory, `SIGKILL`) or dies on a fatal signal cannot report anything, so the API keeps a run marker and a faulthandler log (`crash-watch-api.*`) in `/data`, and the next start sends an `UnexpectedRestart` report. The Piano Weave website lists it under **Server crashes**, which can have its own Discord channel. The files hold only timestamps, a process ID and Python stacks, and the report is redacted like every other. A clean shutdown, such as a deploy, removes them, so it is not reported.

| Variable | Default | Description |
| --- | --- | --- |
| `ERROR_REPORT_URL` | unset | Where the API and the workers send their errors, such as the Piano Weave website's `https://pianoweave.com/api/server-errors`. Needs the secret file `error_report_token`. Must use `https://`, so the token is never sent in the clear; plain `http://` is accepted only for `localhost`. |

A report is sent for every error the API or a worker logs, and for every job that fails without a known cause: a failure such as a private video or an unsupported file is the user's, not the server's. Each report holds the error's type, message, traceback, and where it happened, never the user's file. Before a report is sent, every secret file's value, passwords in connection URLs, and the query of every link (where signed storage links keep their signature) are replaced. Redirects are not followed, so the token only goes to `ERROR_REPORT_URL`. The same error is sent at most once a minute, and at most 30 reports a minute in total. The cleanup service has no secrets, so it sends none.

The reports are sent from the server to the website, so they also work when the server is reachable only through the tunnel. They cannot tell the website that the server is down: a stopped server sends nothing. The website's status monitor of `/ready` covers that.

### YouTube account

YouTube sometimes asks a server to prove it is not a bot, or rate-limits it. With the secret file `youtube_cookies.txt`, a link refused this way is read once more with a YouTube account. Every request is first made without the account. Only when YouTube refuses the account too are its links turned off for `VIDEO_SITE_COOLDOWN`, as [without an account](api.md#-when-a-video-site-refuses-the-server).

The file holds the cookies of a signed-in browser, because YouTube accepts no email and password from `yt-dlp`:

1. Open a private browser window, and sign in to YouTube with an account kept for this server. YouTube may suspend an account used for many downloads, so never use a personal one.
2. In the same tab, open `https://www.youtube.com/robots.txt`, and export the cookies of `youtube.com` in the Netscape `cookies.txt` format, for example with a browser extension you trust.
3. Close the private window, and do not open that session again: a browser that stays open replaces the cookies, and the exported ones stop working.
4. Give the file to `python scripts/setup.py youtube_account`, which keeps only YouTube's cookies, or save it as `secrets/youtube_cookies.txt`. Then restart the server.

Anyone with the file is signed in to the account; delete the exported copy. The server checks the account after each start and once a day, by reading YouTube's start page with its cookies; `check --online` does the same at once. When YouTube no longer accepts them, `python scripts/admin.py status` and the admin web page's overview say so, one [error report](#error-reports) is sent, and links work as without an account: export the cookies again. The server never signs in by itself: Google stops scripted sign-ins with a check by phone or code, and may lock the account. In a [home cluster](cluster.md) only the hub has the account; its nodes read links without it.

### Home cluster

A device of a [home cluster](cluster.md) sets these in its `node.env`, which `python scripts/server.py join` writes; the hub's own services are the node `hub`. Everything else a node takes from the hub, except what depends on the device itself, as below.

| Variable | Default | Description |
| --- | --- | --- |
| `NODE_NAME` | `hub` | This device's name in the cluster: 1 to 31 lowercase letters, digits, and hyphens. Its Redis user is `node-<name>`. |
| `NODE_EGRESS` | `auto` | How video sites see this device, which decides whose rate limits it shares. `auto` learns the public address, once every 10 minutes, from Cloudflare's trace page, which learns nothing else; devices behind one router then share one, as the sites see them. A name of your own, such as `office`, groups devices by hand. Only matters once nodes are invited. |

A node never takes `WORKER_THREADS`, `WORKER_ENFORCE_CPU`, `WORKER_GPU_RESERVE_GIB`, `WORKER_CPU_RESERVE_GIB`, `WORKER_BATCH_SIZE`, or `WORKER_MAX_CONCURRENCY` from the hub: they depend on the device. Set them in its `node.env`, like any other setting the device should have its own value of.

### Container wiring

Set by `docker-compose.yml`. Change them only when running the services outside Docker.

| Variable | Default | Compose value | Description |
| --- | --- | --- | --- |
| `REDIS_URL` | `redis://localhost:6379/0` | `redis://app@redis:6379/0` | Redis connection URL, with the Redis user the services sign in as. |
| `REDIS_PASSWORD_FILE` | empty | `/run/redis/password` | The file with that user's password, from `secrets/redis/app`. Empty for a Redis without users, such as one for local development. See [Redis users](architecture.md#-redis-users). |
| `DEPLOYMENT` | `local` | `compose` | Where the services run: `local` outside containers, `compose`, `node` (a device of a [home cluster](cluster.md), set in `docker-compose.node.yml`), or `kubernetes` (set in `deploy/kubernetes/base/wiring.yaml`). Checks of one deployment apply only to it: Compose's profiles and the bind address only with Compose, and on Kubernetes the features it needs, and the tunnel, as `CLOUDFLARE_TUNNEL_DEPLOYED` says. A `node` never reaches the billing database: the hub settles its jobs. |
| `CLUSTER_STORAGE_ENDPOINT` | empty | unset; `http://storage:8333` on a [home cluster's](cluster.md) hub | The hub's own bucket, where `JOB_STORAGE=local` keeps job files on the hub and its nodes: set by `docker-compose.hub.yml`, and on a node by `docker-compose.node.yml` to the hub's address. Empty, `local` is the data volume's folders. |
| `CLOUDFLARE_TUNNEL_DEPLOYED` | unset | unset | Whether the deployment itself runs `cloudflared`: `true` in `deploy/kubernetes/base/wiring.yaml`, `false` on the test cluster that `scripts/kube.py local up` starts. Unset, as with Compose, `COMPOSE_PROFILES` says. |
| `REDIS_CA_FILE` | empty | unset | For a `rediss://` `REDIS_URL` whose certificate is signed by the provider's own CA: that CA's certificate file. Empty trusts the public CAs. See [Managed Redis and PostgreSQL](architecture.md#managed-redis-and-postgresql). |
| `DATA_DIR` | `/data` | `/data` | Shared directory for job files; with `JOB_STORAGE=s3`, for scratch files only. |
| `DATABASE_URL` | `postgresql://billing@postgres:5432/billing` | same | Production PostgreSQL URL for balances, purchases, and reservations. Keep passwords in `secrets/database_url` (or use Compose's PostgreSQL password file). |
| `DATABASE_PATH` | `/billing/billing.sqlite3` | tests/tools | Explicit SQLite path retained for legacy tests and the one-time migration source. |
| `DATABASE_BACKUP_DIR` | `/billing/backups` | same | Directory for billing database backups. |

`POSTGRES_DATA_LOCATION` in `.env` is read by Docker Compose, not by the server: where PostgreSQL keeps the live billing database. See [Where the database is kept](#where-the-database-is-kept).

`BILLING_DATA_GROUP` is read by Docker Compose: the numeric host group that may manage the files in `billing-data`. `scripts/server.py` sets it to the group of the user running it, so it normally stays unset in `.env`. See [Running as a non-root user](setup.md#-running-as-a-non-root-user).

`API_BIND_ADDRESS` in `.env` is read by Docker Compose, not by the server: the network address the API's port `8000` is published on. The default is `0.0.0.0`, which allows direct HTTP access from the local network. Set `127.0.0.1` when an HTTPS tunnel or reverse proxy on this machine is the only intended access path; use HTTPS through a tunnel or reverse proxy for public access. See [Password protection](setup.md#-password-protection).

`HUB_ADDRESS`, `HUB_BIND_ADDRESS`, `HUB_REGISTRY`, `COMPOSE_FILE`, and `COMPOSE_PATH_SEPARATOR` in `.env` make this machine a [home cluster's hub](cluster.md); `python scripts/admin.py nodes hub` writes them. `HUB_ADDRESS` is the address nodes reach the hub at, its Tailscale address, which their invites name. `docker-compose.hub.yml` publishes Redis and the hub's bucket on this machine alone, `127.0.0.1`, and Tailscale serves them to the tailnet; `HUB_BIND_ADDRESS`, which `nodes hub --lan` sets, publishes them on that local network address instead, for a test without Tailscale. `COMPOSE_FILE=docker-compose.yml:docker-compose.hub.yml`, with `COMPOSE_PATH_SEPARATOR=:` so the line is the same on every OS, makes Docker Compose read that file too. `HUB_REGISTRY` is the hub's Tailscale name, under which `python scripts/server.py push-images` pushes the nodes' image. On a node, `node.env` has `HUB_ADDRESS` too: the address it reaches the hub at.

`HOST_DISK_PROBE` in `.env` (and `node.env` on a node), which `scripts/server.py` sets: under Docker Desktop (Windows, macOS), an empty folder on the drive that holds Docker Desktop's virtual disk, mounted read-only into the API and workers at `/run/host-disk`: they count no more free disk space than that drive has, since the virtual disk can only grow into it (`MIN_FREE_DISK_GIB`). `scripts/server.py start`, `restart`, and `update` find the disk's folder in Docker Desktop's settings and set it, also in `node.env` on a node. Without it, an empty `.disk-probe` folder in the checkout, which only Docker Desktop's services measure. On Linux, Docker's volumes are on the host's own disks and it is not needed.

`WORKER_MEMORY_LIMIT` in `.env` (and `node.env` on a node) is the worker container's memory limit, such as `12288m`: when the worker runs out of memory only it stops, and its jobs are queued again, never PostgreSQL, Redis, or the API. `scripts/server.py start`, `restart`, and `update` set it when it is missing, to the memory Docker has (the host's, or Docker Desktop's virtual machine's) less 1.5 GiB or 15%, whichever is more, for the other services; on a node, less 1 GiB or 10%. `0` means no limit. The worker reads it as the RAM its jobs have (`WORKER_MIN_FREE_RAM_GIB`).

`WORKER_PROCESSOR` in `.env` is what the worker runs on: `gpu`, this machine's NVIDIA GPUs, or `cpu`. `docker-compose.yml` gives the worker every GPU, and Docker refuses to start it on a machine without one, such as a VPS that is a [home cluster's hub](cluster.md#a-hub-without-a-gpu-such-as-a-vps); `cpu` adds `docker-compose.cpu.yml` to `COMPOSE_FILE`, which takes the GPUs away. `scripts/server.py start`, `restart`, and `update`, and every `scripts/setup.py` command, set it once when it is missing, `gpu` where `nvidia-smi` finds a GPU and `cpu` where it does not, and keep `COMPOSE_FILE` in step with it, also beside the hub's file. An explicit value is never changed, so a GPU driver that fails one day stops the worker with an error instead of moving it to the CPU; `check` warns when `COMPOSE_FILE` does not follow it. A worker on the CPU of a hub with invited nodes takes no piano or ensemble jobs, which go to the nodes and to RunPod, unless `python scripts/admin.py nodes allow hub transcribe arrange` lets it.

`WORKER_GPU_BUILD` in `.env` is read by Docker Compose when it builds the worker image: `current` (default) or `legacy`. The default installs PyTorch's CUDA 13 build, which no longer supports older NVIDIA GPUs such as the GTX 10 series (Pascal, for example the GTX 1050 Ti); on them the worker fails with "no kernel image is available". `legacy` installs the same PyTorch version built for CUDA 12.6, which still supports them, on a CUDA 12.6 base image, so it also runs with older drivers. The build fails if that PyTorch lacks Pascal support. `python scripts/server.py start --legacy-gpu` (also `restart` and `restore`) builds `legacy` for that run only; set it in `.env` to keep it. Rebuild after changing it: `docker compose up -d --build worker`.

Default for `SOURCE_URL_ALLOWED_HOSTS`:

```env
SOURCE_URL_ALLOWED_HOSTS=["youtube.com","youtu.be","youtube-nocookie.com","vimeo.com","soundcloud.com","bandcamp.com","dailymotion.com","instagram.com","instagr.am","facebook.com","fb.watch","tiktok.com","x.com","twitter.com","reddit.com","redd.it","twitch.tv"]
```

Write it on a single line. Subdomains match too, so `youtube.com` also covers `music.youtube.com`.

The API, worker, and cleanup service share the `data` volume at `/data`. Billing is stored separately in the host directory `./billing-data`, mounted at `/billing` only in the API and worker. The cleanup service has no access to the billing database. It runs on the API image, because it only deletes files and needs neither CUDA nor the model.

## 🔐 Secrets

Put each secret in `./secrets` as a file named after the setting. Compose mounts the folder read-only at `/run/secrets` for the API and worker.

| File | Used for |
| --- | --- |
| `google_play_service_account.json` | Google Play service-account JSON key, used to verify purchases and read the product catalog. |
| `youtube_cookies.txt` | Optional. The cookies of a browser signed in to YouTube, in the Netscape cookies.txt format. See [YouTube account](#youtube-account). |
| `stripe_api_key` | In the folder `stripe`: Stripe's restricted API key. See [Stripe billing](stripe-billing.md). |
| `stripe_webhook_secret` | In the folder `stripe`: the signing secret of Stripe's webhook. |
| `runpod_api_key` | RunPod API key, restricted to the transcription endpoint. It runs, follows, and cancels jobs. |
| `runpod_read_api_key` | Optional. A RunPod key with read-only access to the account. Restricted keys cannot read endpoint settings, so `OUTSOURCE_MAX_CONCURRENCY=auto` and the endpoint settings check of `check --online` use this one. Without it, `auto` allows 4 remote jobs. |
| `storage_access_key` | Access key ID of the storage token. |
| `storage_secret_key` | Secret access key of the storage token. |
| `cluster_storage_access_key`, `cluster_storage_secret_key` | A [home cluster's](cluster.md) hub bucket: on the hub its own keys, which `python scripts/admin.py nodes hub` creates; on a node, in `secrets/node`, the node's own, from its invite. |
| `redis/nodes/<name>` | The Redis password of each node of a [home cluster](cluster.md), which `python scripts/admin.py nodes invite` creates and `revoke` removes. Only the `redis` service sees them. |
| `storage/s3.json` | The users of the hub's bucket: the hub, and one per node, which `nodes hub`, `nodes invite`, and `revoke` write. Only the `storage` service reads it. |
| `node/` | On a node only: what its invite gave it, its Redis password (`redis_password`) and the keys its tasks need. `python scripts/server.py join` writes it; the node's worker sees nothing else. |
| `offsite_backup_access_key` | Optional. Access key ID for the off-site backup bucket. See [Off-site copies](#off-site-copies). |
| `offsite_backup_secret_key` | Optional. Secret access key for the off-site backup bucket. |
| `server_password` | Optional. When present, every request except `/health` and `/ready` needs this password, as the `X-Server-Password` header or HTTP Basic auth with any user name. At least 12 characters; the API refuses to start otherwise. See [Password protection](setup.md#-password-protection). |
| `postgres_password` | PostgreSQL password used by the API and workers. Mount it as `secrets/postgres_password`; never put it in an env file. |
| `redis/operator`, `redis/app`, `redis/admin-read-only`, `redis/admin-read-write` | Redis passwords, one per [Redis user](architecture.md#-redis-users). `scripts/server.py` creates them; each service gets only its own. |
| `admin-web/postgres-read-only`, `admin-web/postgres-read-write` | The passwords of the [admin web page's](administration.md#-admin-web-page) PostgreSQL roles, one per mode. `scripts/server.py` creates it, and the API gives the role its rights. |
| `metrics_token` | Optional. Turns on `GET /metrics` for an autoscaler or Prometheus, which must send it as `Authorization: Bearer <token>`. Without it, `/metrics` answers `404`. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. See [Metrics for scaling](architecture.md#-metrics-for-scaling). |
| `error_report_token` | Optional. The token sent with every error report to `ERROR_REPORT_URL`. The website must have the same token. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |

The Cloudflare tunnel token is in a folder of its own, `secrets/cloudflare/tunnel_token`, so that it can be hidden: anyone with it can receive the API's traffic. Besides `cloudflared`, only the API sees it, for `check`; the workers, which process untrusted media, have the folder covered by an empty one. `scripts/server.py` creates the empty folder when it is missing, because Docker cannot cover a folder that does not exist. The Redis passwords are in `secrets/redis` for the same reason: only the `redis` service sees the folder. See [HTTPS through a Cloudflare Tunnel](cloudflare-tunnel.md).

Secrets are only read from these files: a variable with the same name in an env file or the environment is ignored. Never commit the `secrets` folder.

The services run as user ID `10001`, not root. On Linux, the secret files must be readable by that user: files created with the commands in these docs are, unless your `umask` is strict. If `check` reports a secret as missing although the file exists, run `sudo chown 10001 secrets/*`.

## 🕰️ Deprecated names

Old names keep working. Each logs one deprecation warning when a service starts. Setting both the old and the new name is an error.

| Old name | Replacement | Notes |
| --- | --- | --- |
| `CLEANUP_INTERVAL_SECONDS` | `CLEANUP_INTERVAL` | A plain number is read as seconds. |
| `WORKER_BATCH_TIMEOUT_SECONDS` | `WORKER_BATCH_TIMEOUT` | A plain number is read as seconds. |
| `GOOGLE_PLAY_SERVICE_ACCOUNT_FILE` | the secret file `google_play_service_account.json` | Still read if set: a file name in `secrets`, or an absolute path. It takes priority over the secret file. |
| `WORKER_MODEL_MEMORY_GIB` | `WORKER_GPU_RESERVE_GIB` | The reserve covers every loaded model now, not one. |
| `WORKER_CPU_MODEL_MEMORY_GIB` | `WORKER_CPU_RESERVE_GIB` | The same, for RAM on CPU. |
| `WORKER_ARRANGEMENT` | `WORKER_ENSEMBLE` | Ensemble transcriptions replaced piano arrangements. |
| `WORKER_ARRANGEMENT_MEMORY_GIB` | `WORKER_ENSEMBLE_MEMORY_GIB` | The new default is `2.25`, not `0.8`. |
| `WORKER_CPU_ARRANGEMENT_MEMORY_GIB` | `WORKER_CPU_ENSEMBLE_MEMORY_GIB` | The new default is `3.0`, not `2.5`. |
| `OUTSOURCE_STORAGE_ENDPOINT` | `STORAGE_ENDPOINT` | The bucket also keeps job files now. The RunPod handler reads the old name too, so an endpoint that has it keeps working; `check --online` refuses an endpoint with both. |
| `OUTSOURCE_STORAGE_BUCKET` | `STORAGE_BUCKET` | |
| `OUTSOURCE_STORAGE_REGION` | `STORAGE_REGION` | |
| `FREE_MINUTES_PERIOD` | `FREE_MINUTES_INTERVAL` | The renewal need not be monthly; the name says how often. |
| `BILLING_DATABASE_URL` | `DATABASE_URL` | Every server has the database, with or without billing. |
| `BILLING_DATABASE_PATH` | `DATABASE_PATH` |  |
| `BILLING_BACKUPS` | `DATABASE_BACKUPS` |  |
| `BILLING_BACKUP_DIR` | `DATABASE_BACKUP_DIR` |  |
| `BILLING_BACKUP_INTERVAL` | `DATABASE_BACKUP_INTERVAL` |  |
| `BILLING_BACKUP_KEEP_ALL` | `DATABASE_BACKUP_KEEP_ALL` | And the same for `_HOURLY`, `_DAILY`, `_WEEKLY`, and `_MONTHLY`. |
| `BILLING_BACKUP_KEEP_HOURLY` | `DATABASE_BACKUP_KEEP_HOURLY` |  |
| `BILLING_BACKUP_KEEP_DAILY` | `DATABASE_BACKUP_KEEP_DAILY` |  |
| `BILLING_BACKUP_KEEP_WEEKLY` | `DATABASE_BACKUP_KEEP_WEEKLY` |  |
| `BILLING_BACKUP_KEEP_MONTHLY` | `DATABASE_BACKUP_KEEP_MONTHLY` |  |
| `BILLING_BACKUP_RETENTION` | `DATABASE_BACKUP_RETENTION` |  |
| `BILLING_JOB_DIAGNOSTICS_RETENTION` | `JOB_DIAGNOSTICS_RETENTION` |  |
| the secret file `billing_database_url` | the secret file `database_url` | Rename the file. Having both is an error. |
| the secret file `outsource_storage_access_key` | the secret file `storage_access_key` | Rename the file: `secrets/outsource_storage_access_key` to `secrets/storage_access_key`. Having both is an error. |
| the secret file `outsource_storage_secret_key` | the secret file `storage_secret_key` | The same. |

### Migrating an existing deployment

An existing `.env` keeps working without changes; you only see deprecation warnings. The next `python scripts/server.py start` or `restart` splits it into `.env` and `server.env` by itself. To move to the new format:

1. Rename `CLEANUP_INTERVAL_SECONDS=86400` to `CLEANUP_INTERVAL=1d`, and `WORKER_BATCH_TIMEOUT_SECONDS=2` to `WORKER_BATCH_TIMEOUT=2s`.
2. Rename the service-account key in `secrets` to `google_play_service_account.json` and remove `GOOGLE_PLAY_SERVICE_ACCOUNT_FILE`.
3. Rename `WORKER_MODEL_MEMORY_GIB` and `WORKER_CPU_MODEL_MEMORY_GIB` to `WORKER_GPU_RESERVE_GIB` and `WORKER_CPU_RESERVE_GIB`, keeping the values; `WORKER_GPU_RESERVE_GIB` also takes `auto`.
4. Rename `OUTSOURCE_STORAGE_ENDPOINT`, `OUTSOURCE_STORAGE_BUCKET`, and `OUTSOURCE_STORAGE_REGION` to `STORAGE_ENDPOINT`, `STORAGE_BUCKET`, and `STORAGE_REGION`, and the secret files `outsource_storage_access_key` and `outsource_storage_secret_key` to `storage_access_key` and `storage_secret_key`. On the RunPod endpoint, `OUTSOURCE_STORAGE_ENDPOINT` keeps working; replace it with `STORAGE_ENDPOINT` whenever you like, but never set both.
5. Rename the `BILLING_` settings of the database and its backups to `DATABASE_`, as the table above lists, `BILLING_JOB_DIAGNOSTICS_RETENTION` to `JOB_DIAGNOSTICS_RETENTION`, and the secret file `billing_database_url` to `database_url`. `BILLING_PRODUCTS` keeps its name: it is about billing. `BILLING_PROVIDER` is now `BILLING_PROVIDERS`, a list.
6. Remove `REDIS_URL`, `DATA_DIR`, `DATABASE_URL`, and `DATABASE_PATH` from `.env` and `server.env`. Compose sets them now; values left there are overridden by Compose.
7. Remove any inline comments after values.
8. Run `docker compose run --rm api python -m app.config check`, then `docker compose up -d --build`.

`MAX_UPLOAD_SIZE_MB` limits disk use per upload. Uploads are written to the shared `DATA_DIR` and removed after conversion. Compressed files are small: an hour of MP3 at 192 kbit/s is about 85 MB. Uncompressed WAV is large: an hour of 16-bit 44.1 kHz stereo is about 635 MB. Raise the limit only if users need to upload long lossless recordings and the disk has room for several at once.

`WORKER_BATCH_SIZE` and `WORKER_MEMORY_PER_JOB_GIB` control different limits. The batch size controls how many queued requests are combined for one model inference call. The per-job VRAM setting estimates how many GPU jobs fit alongside the loaded models. A larger batch size never increases the calculated GPU capacity: on a GPU, the batch size is at most that GPU's capacity. See [GPU memory and batching](#-gpu-memory-and-batching).

## 🎛️ GPU memory and batching

### How capacity is calculated

The worker sizes everything by each GPU's total VRAM, as if no other program used it, and then takes a job only while the VRAM other programs leave holds it. So it uses all of a GPU that nothing else uses, and shares one with a desktop, a browser, or a game without a restart: as they free VRAM it takes more jobs, and as they use more it takes fewer.

When the worker starts, it calculates the most jobs each GPU holds:

```text
budget = total VRAM - 0.2 GiB (CUDA context) - WORKER_GPU_RESERVE_GIB - 0.25 GiB (tempo map)
transcription jobs per GPU = floor(budget / WORKER_MEMORY_PER_JOB_GIB)
```

Before each job, it reads the budget again, from the VRAM free now (a reading at most a second old) plus what the worker itself uses, and the job takes its place only if its memory fits beside the jobs that hold places:

```text
budget now = free VRAM + the worker's own memory - WORKER_GPU_RESERVE_GIB - 0.25 GiB (tempo map)
a job starts when: memory of the jobs holding places + this job's memory <= budget now
```

A job's memory is `WORKER_MEMORY_PER_JOB_GIB`, or `WORKER_ENSEMBLE_MEMORY_GIB` for an ensemble job. The worker's own memory is what PyTorch holds, and its CUDA context and kernels, measured once its models are loaded (the worker log shows `GPU 0: the worker's memory beside PyTorch's is 0.28 GiB`): running jobs and the memory PyTorch keeps after a step are the worker's, so they never shut out its next job. A job counts from the moment it takes its place, while it still downloads, because it needs its memory soon after.

`WORKER_GPU_RESERVE_GIB` is what is loaded once: all models, GPU kernels, and library handles. Its `auto` value is 1.25 GiB, or 1.0 GiB with `WORKER_ENSEMBLE=false`, because dettato's weights and kernels measured 0.16 GiB more. The 0.25 GiB is the beat tracker of the [tempo map](architecture.md#-tempo-map), which runs on the job's GPU, one job at a time; it peaked at 170 MiB allocated on an RTX 3060 Ti. With `WORKER_TEMPO_MAP=false` nothing is reserved for it. If another program takes that memory, beat tracking falls back to the CPU for that job.

The most transcription jobs, optionally capped by `WORKER_MAX_CONCURRENCY`, becomes the number of places on the models: jobs that may be before or in their model step at the same time. A job takes a place before it starts and gives it back as soon as its model step ends; its tempo map, MIDI file, and upload then run beside the next job's model step. So the worker starts twice as many threads as places. A job that finds no free place, or no room for its memory, stays queued: in a [home cluster](cluster.md) it goes to a device with a free place and room as soon as there is one, and otherwise starts here once there is. The worker's heartbeat reports the places that fit now, every 5 seconds and whenever they change, so the API outsources (with `local_first`) and other devices pass jobs on when another program uses this GPU. With `WORKER_ENSEMBLE` on, the worker also takes [ensemble transcriptions](architecture.md#-ensemble-transcriptions) when the GPU's budget, as above, is at least `WORKER_ENSEMBLE_MEMORY_GIB`; they run in the same threads. Only if a GPU is too small for one job does the worker run on the CPU. The worker log prints the result, for example `up to 5 job(s) by total VRAM, as other programs leave room (GPU 0: up to 5 job(s), batch 5, ensemble jobs, 8.00 GiB, 5.68 GiB free now)`; `ensemble jobs,` appears when that GPU takes them.

At run time, every model step on a device runs in one shared memory budget, so piano and ensemble jobs share a GPU without running out of memory. A Transkun step takes its jobs times `WORKER_MEMORY_PER_JOB_GIB`; each of an ensemble job's three phases takes `WORKER_ENSEMBLE_MEMORY_GIB`. A step waits for memory instead of running out of it, steps are served in the order they arrived so none starves, and a step larger than the whole budget runs alone. Each ensemble job runs in a worker thread of its own, so several progress together.

Free VRAM is the lower of two readings: CUDA's (`cudaMemGetInfo`) and `nvidia-smi`'s. They normally agree. Under Windows with Docker Desktop or WSL, CUDA does not count memory used by Windows programs, such as the desktop, browsers, or games, and reported 1.3 GiB too much free memory on an 8 GB card. `nvidia-smi` sees that usage. If `nvidia-smi` is unavailable, CUDA's reading is used.

Free VRAM is read again before every job, so programs that use the GPU after the worker started are taken into account. A program that takes VRAM while a batch runs can still make that batch run out of memory; see below. To keep VRAM for such programs at all times, lower `WORKER_MAX_CONCURRENCY` or raise `WORKER_GPU_RESERVE_GIB`.

The CUDA context, about 0.13 GiB, is created before free memory is read, so it is already excluded. `WORKER_GPU_RESERVE_GIB` covers only what the worker loads after that.

### Measured usage

Measured on an RTX 3060 Ti (8 GB) with the worker image, Transkun 2.0, dettato, and 44.1 kHz audio. Allocated memory is what PyTorch tensors use; reserved memory is what PyTorch holds from the driver, which is what counts toward running out of memory.

| What | VRAM |
| --- | --- |
| Transkun 2.0 model: 13.6 M parameters, fp32 | 0.06 GiB |
| CUDA context (0.2 GiB is taken from total VRAM for it; what the driver keeps is not in the total) | ~0.13 GiB |
| Transkun, GPU kernels, and library handles after the context | ~0.14 GiB |
| dettato weights and kernels, in addition | ~0.16 GiB |
| One transcription job, allocated | ~0.75 GiB |
| One transcription job, reserved | ~1.0 GiB |
| One ensemble job of 4 minutes, allocated | ~1.64 GiB |
| One ensemble job of 4 minutes, reserved | ~1.82 GiB |
| One ensemble job of 59 minutes, reserved | ~2.09 GiB |

The models themselves are small. For Transkun, most of the memory is the per-segment work for each job, mostly the interval scores computed for every pitch. An ensemble job's memory does not grow with the song: its transcriber works on a sliding buffer, and only per-note data outlives a segment. With float32, on GPUs without native bfloat16, it is about 1.2 times as much.

GPU kernels are loaded on first use (CUDA lazy loading, the default since CUDA 12.3). With `CUDA_MODULE_LOADING=EAGER`, all kernels are loaded at startup. The context then grows to ~0.74 GiB and the memory after the context to ~0.63 GiB. The default reserve covers both modes without ensemble jobs.

Per-job usage does not depend on video length or content. A job keeps its audio in system RAM and moves only the current 16-second segment (for an ensemble job, the current 32-second segment and its context) to the GPU. Dense piano chords and white noise use the same memory.

| Video length | Jobs in batch | Reserved VRAM (incl. model) | Per job | Time per job |
| --- | --- | --- | --- | --- |
| 5 min | 1 | 1.08 GiB | 1.03 GiB | 14 s |
| 5 min | 2 | 2.04 GiB | 1.00 GiB | 11.5 s |
| 5 min | 4 | 3.96 GiB | 0.98 GiB | 10.3 s |
| 5 min | 6 | 5.88 GiB | 0.97 GiB | 9.8 s |
| 60 min | 1 | 1.08 GiB | 1.03 GiB | 147 s |

Times were measured without download and conversion, which usually take longer than the model. Other GPUs give different times, but memory use should be similar.

An ensemble job of a 3.7-minute song took 10.6 s on that GPU and one of 59 minutes 170 s, about 21 times real time.

The worker also uses system RAM for audio: about 20 MiB per minute of video for each running job, so about 1.2 GiB for a 60-minute video.

Example capacities with the default values (ensemble jobs on), and with `WORKER_ENSEMBLE=false`:

| GPU memory that other programs leave | Piano jobs at the same time, by default | With `WORKER_ENSEMBLE=false` |
| --- | --- | --- |
| 4 GiB | 2, and ensemble jobs | 2 |
| 6 GiB | 4, and ensemble jobs | 4 |
| 8 GiB | 5, and ensemble jobs | 6 |
| 12 GiB | 9, and ensemble jobs | 10 |
| 24 GiB | 20, and ensemble jobs | 20 |

### On the CPU

Without a usable GPU, or with `WORKER_ENFORCE_CPU=true`, the batch size is the number of worker threads, as [below](#choosing-other-values). It is estimated from available RAM, `WORKER_CPU_RESERVE_GIB` for the loaded models (measured about 0.33 GiB for both), and `WORKER_CPU_MEMORY_PER_JOB_GIB` for each job. With `WORKER_ENSEMBLE` on, any thread may run an ensemble job, so each job counts as the larger of that and `WORKER_CPU_ENSEMBLE_MEMORY_GIB`. An ensemble job runs dettato.cpp in a process of its own, with an address-space limit that grows with the song's length; one that needs more memory fails alone. It measured 1.4 GB of RAM for 223 s of audio, and took 267 s on 8 cores, about 0.8 times real time. CPU times are approximate and depend on the processor.

### Choosing other values

**`WORKER_MEMORY_PER_JOB_GIB`** (default `1.1`, measured ~1.0)

* Lower, for example `0.8`: more jobs run at once. The capacity is then larger than the GPU can hold. When the GPU runs out of memory, every job in the batch fails, not just one. On Windows and WSL the driver may instead move memory to system RAM, which avoids the error but makes transcription much slower.
* Higher, for example `1.5`: more headroom for other programs on the GPU and for different driver or PyTorch versions, but fewer jobs at once, so more jobs wait in the queue. Free VRAM is wasted.

**`WORKER_GPU_RESERVE_GIB`** (default `auto`: 1.0, or 1.25 with ensemble jobs; measured ~0.14 with lazy loading, ~0.63 with eager loading, plus 0.16 for dettato)

* Lower, down to about `0.3` without ensemble jobs: room for one more job on small GPUs. Only safe with lazy loading. Eager loading, or a different CUDA, cuDNN, or driver version that loads more, can then cause out-of-memory errors.
* Higher: headroom for programs that start using the GPU after the worker, such as a browser or game on a desktop machine. Each extra 1.1 GiB removes one job.

**`WORKER_ENSEMBLE_MEMORY_GIB`** (default `2.25`, measured 1.82 GiB reserved for 4 minutes, 2.09 GiB for 59 minutes and 2.25 GiB for 3 hours, the weights' 0.16 GiB included)

* Higher: more headroom while an ensemble job runs next to piano jobs, but a GPU needs more free VRAM before its worker takes ensemble jobs.
* Lower: ensemble jobs fit on smaller GPUs, but a job then claims less than it uses and can run out of memory with piano jobs beside it.

**`WORKER_BATCH_SIZE`** (default `auto`)

* `auto` on GPU: each GPU's batch size is the most jobs it holds, from its total VRAM, capped by `WORKER_MAX_CONCURRENCY` if set, and at least 1. A GPU that holds 4 jobs batches up to 4; a GPU that holds 20 batches up to 20. While other programs use the GPU, fewer jobs hold places, so batches are smaller.
* A number on GPU is used as given, but never above that GPU's capacity. When it is lowered, the worker logs a warning at startup, for example `GPU 0: WORKER_BATCH_SIZE=6 is more than this GPU's capacity of 4 job(s); using 4`.
* On CPU, `auto` is the lower of the resolved CPU thread count and the RAM capacity estimate, and the batch size is also the number of worker threads. The estimate uses `WORKER_CPU_RESERVE_GIB` as the model reserve and `WORKER_CPU_MEMORY_PER_JOB_GIB` (with ensemble jobs on, at least `WORKER_CPU_ENSEMBLE_MEMORY_GIB`) for each additional request, using currently available system memory. It is recalculated when the worker starts. A large value means many simultaneous downloads and much more RAM.
* `WORKER_CPU_RESERVE_GIB`, `WORKER_CPU_MEMORY_PER_JOB_GIB`, and `WORKER_CPU_ENSEMBLE_MEMORY_GIB` control only that CPU RAM estimate. They are separate from `WORKER_GPU_RESERVE_GIB` and `WORKER_MEMORY_PER_JOB_GIB`, which describe GPU VRAM. For example, with 14 GiB available RAM, a 2 GiB model reserve, and 2 GiB per job, the RAM estimate is 6 jobs; the CPU thread limit may lower it further.
* The worker log shows the result at startup, for example `GPU 0: up to 5 job(s), batch 5, 8.00 GiB, 5.84 GiB free now`. `python -m app.config check` shows `auto` because the capacity is only known on the worker.
* Values below the capacity leave capacity unused: jobs that arrive while a batch runs wait until the whole batch finishes.
* Larger batches give more total throughput, with diminishing returns. In the table above, going from 4 to 6 jobs saves only about 5% time per job. Each job also progresses more slowly, because every step processes one segment for every job in the batch.
* A batch starts as soon as it is full or no other job is reading its audio, and after `WORKER_BATCH_TIMEOUT` at the latest.
* `WORKER_BATCH_SIZE=6` gives the behavior of earlier versions.

**Running out of GPU memory.** Another program can take VRAM while a batch runs, which is common on a desktop or under WSL. When a batch runs out of GPU memory, the worker frees memory, splits the unfinished jobs in half, and retries each half from the start. Progress shown to users does not go backwards during a retry. The GPU's batch size is then lowered to the size that was retried for 10 minutes, and the worker logs `cuda:0 ran out of memory; batch size lowered from 4 to 2 for 10 minutes`. A single job that still does not fit fails with `The GPU ran out of memory for this transcription`, or goes to RunPod once if outsourcing is on. No restart is needed.

**`WORKER_BATCH_TIMEOUT`** (default `2s`)

* Longer: a batch waits longer for jobs that are still reading their audio, which helps throughput, but it starts later. A job alone never waits.
* Shorter: a batch starts sooner, but jobs arriving a moment later wait for the next one.

**`WORKER_MAX_CONCURRENCY`** (default `auto`)

* Set a number to leave GPU memory for other programs or to limit load on a shared machine. It can only lower the calculated capacity, never raise it.

For billing configuration, uncomment the billing section of [.env.example](../.env.example) and follow the [Google Play billing guide](google-play-billing.md).

To add minutes to a user by hand, take them away, or delete an account, use the admin commands, for example:

```shell
python scripts/admin.py user user@example.com credit 30 --reason "refund for a failed job"
```

See [Administration](administration.md#-users).


## 💾 Billing database backups

Every server has the billing database, with or without `BILLING_PROVIDERS`: it always keeps each job's full error for administrators ([job diagnostics](architecture.md#-job-diagnostics)) and the admin audit log, and with billing also balances, purchases, and reservations. So it is backed up either way.

The API creates a PostgreSQL custom-format dump in `/billing/backups` every `DATABASE_BACKUP_INTERVAL` (default `15m`), starting when the API starts. On the host these files are in `./billing-data/backups`. Each dump is written under a temporary name, checked with `pg_restore --list`, and only then atomically renamed, so every `billing-<unix-time>.dump` file is complete. A backup that fails the check is deleted and the error logged.

To back up now, for example before an update, and to see what exists:

```shell
docker compose exec api python -m app.backups now
docker compose exec api python -m app.backups list
```

`python -m app.backups copy-to <file>` restores the newest backup into another, empty PostgreSQL database, such as a managed one when [moving to several machines](scaling.md#-moving-a-running-server). The file holds that database's URL, with its password and TLS options, so neither is in a command line. The restore is one transaction: a database that is not empty is left unchanged.

### Which backups are kept

After each backup, the API thins out older ones, so recent history is dense and older history sparse. With the defaults:

| Age | Kept | Setting |
| --- | --- | --- |
| up to 1 day | every backup (96 at `15m`) | `DATABASE_BACKUP_KEEP_ALL=1d` |
| up to 2 days | the first of each hour | `DATABASE_BACKUP_KEEP_HOURLY=2d` |
| up to 14 days | the first of each day | `DATABASE_BACKUP_KEEP_DAILY=14d` |
| up to 8 weeks | the first of each week (Monday) | `DATABASE_BACKUP_KEEP_WEEKLY=8w` |
| older | none; with a monthly step, the first of each month | `DATABASE_BACKUP_KEEP_MONTHLY=0s` |

That is about 140 files. Hours, days, weeks, and months are in UTC. Each step keeps the *first* backup of its period, which is also the one the next step keeps, so thinning never removes a backup a longer step still needs. `0s` turns a step off. The newest backup is always kept, so a server that was off for months still has its last one. The age is read from the timestamp in the file name; other files in the directory, such as manually renamed copies, are never deleted.

`DATABASE_BACKUP_RETENTION`, unset by default, is an upper limit: older backups are deleted whatever the steps keep. Data from a deleted account stays in backups until they are deleted, so the longest step, or this limit, is also the longest time deleted data is kept: 8 weeks with the defaults. Job diagnostics records are in the same database, so a record can survive in backups for up to `JOB_DIAGNOSTICS_RETENTION` plus that. For example, for at most 30 days of history:

```env
DATABASE_BACKUP_RETENTION=30d
```

### Off-site copies

The backups above are on the same disk as the live database. They protect against a bad migration, a wrong manual edit, or file corruption, but not against losing the disk or the machine. For that, the API can copy each backup to S3-compatible storage elsewhere. It is optional, and off until `OFFSITE_BACKUP_BUCKET` is set.

Copies are encrypted on this machine with [age](https://age-encryption.org) before upload, to a public key you give the server. The matching private key never needs to be on the server, so the storage provider, or anyone with a leaked storage key, sees only encrypted files. **Without the private key the copies cannot be restored**: store it somewhere that survives losing this machine, such as a password manager.

The off-site history follows the same steps as the local one, decided from the copies that exist there. After a disk is replaced, the old copies stay and new backups are added to them.

1. List what the bucket must provide:

   ```shell
   docker compose run --rm api python -m app.config requirements
   ```

   Use a bucket and keys of their own, not the outsourcing ones: the outsourcing keys are used for every outsourced job, and must not be able to delete the backups.

2. Create a key pair:

   ```shell
   docker compose run --rm --no-deps api python -m app.backups keygen
   ```

   It prints an `OFFSITE_BACKUP_RECIPIENT=age1...` line for `server.env`, and the private key, `AGE-SECRET-KEY-...`. Save the private key in your password manager now. Do not put it in an env file or `secrets`. A key pair from `age-keygen` works too.

3. Save the storage keys as files in `secrets`:

   **Windows (PowerShell)**

   ```powershell
   Set-Content -Path secrets\offsite_backup_access_key -Value '<access key ID>' -NoNewline
   Set-Content -Path secrets\offsite_backup_secret_key -Value '<secret access key>' -NoNewline
   ```

   **macOS and Linux**

   ```bash
   printf '%s' '<access key ID>' > secrets/offsite_backup_access_key
   printf '%s' '<secret access key>' > secrets/offsite_backup_secret_key
   ```

4. Add to `server.env`:

   ```env
   OFFSITE_BACKUP_ENDPOINT=https://<storage endpoint>
   OFFSITE_BACKUP_BUCKET=<bucket>
   OFFSITE_BACKUP_RECIPIENT=age1...
   ```

5. Check, apply, and make the first copy. The existing local backups are uploaded too:

   ```shell
   docker compose run --rm api python -m app.config check --online
   docker compose up -d api
   docker compose exec api python -m app.backups now
   ```

`python -m app.admin status` shows when the last copy succeeded, or why it failed. A failed copy never stops the local backups, and the next backup retries it.

### Restoring a backup

To replace the live billing database with a backup, run on any system:

```shell
python scripts/server.py restore
```

By default it takes an off-site backup, and asks for the private key without showing it, so the key is not stored anywhere and does not appear in the shell history. Then it:

1. Downloads, decrypts, and checks the backup with `pg_restore --list`, into `./billing-data/restore`. If this fails, nothing has changed.
2. Asks before going on, then stops the API and the workers. Running jobs are interrupted.
3. Takes a safety backup of the current database into `./billing-data/backups`. If this fails, nothing is restored.
4. Restores with `pg_restore --clean --if-exists --no-owner --single-transaction --exit-on-error`, so a failed restore leaves the database as it was.
5. Starts the stack again and waits until `/ready` answers.

Without an argument it restores the newest backup. Give a name, or a number counted from the newest, as `python -m app.backups list` shows them: `restore 2` is the one before the newest. The safety backup is also kept, and copied off-site when off-site copies are on, so after a restore it is number 1 in both lists.

| Option | Backups used |
| --- | --- |
| none, or `--from remote` | Off-site |
| `--from local` | `./billing-data/backups`; no key is needed |
| `--fallback` | Also the other place, when the first has no such backup, or it cannot be fetched, for example because the storage cannot be reached or no key was given |

With `--fallback`, `latest` or a number picks from the other place's own list, so `restore 2 --fallback` may restore a different point in time than the off-site number 2 would have. A name is the same backup in both places.

For automation, pipe the key in and add `--yes`, which skips the question:

**Windows (PowerShell)**

```powershell
Get-Content key.txt | python scripts/server.py restore 2 --yes
Remove-Item key.txt
```

**macOS and Linux**

```bash
python scripts/server.py restore 2 --yes < key.txt
rm key.txt
```

On a new machine, copy `.env`, `server.env`, and the `secrets/offsite_backup_*` files there first. Without this server's code, any S3 client and `age --decrypt -i key.txt` download and decrypt a backup too.

To only fetch a backup without restoring it, pipe the key into `docker compose run --rm --no-deps -T api python -m app.backups fetch latest`.

The live PostgreSQL data is where `POSTGRES_DATA_LOCATION` says, mounted
inside the PostgreSQL container at `/var/lib/postgresql/data`. Do not edit,
prune, or copy its files while PostgreSQL is running. PostgreSQL WAL and crash
recovery protect committed transactions; these files are the live database,
not a portable backup.

The host-mounted `billing-data\backups` directory contains verified PostgreSQL
custom-format files named `billing-<timestamp>.dump`. Older `.sqlite3` files
are legacy backups from before the migration and are not the live database.
Use `docker compose exec api python -m app.backups list` to see both local and
off-site backups.

Every dump is written to a temporary file, validated with `pg_restore --list`,
and atomically renamed only after validation. To look into a local backup
without touching the live database, restore it into a temporary database:

**Windows (PowerShell)**

```powershell
docker compose stop api worker remote-worker cleanup
docker compose exec -T postgres createdb -U billing billing_restore
docker cp .\billing-data\backups\<backup-file>.dump $(docker compose ps -q postgres):/tmp/billing-restore.dump
docker compose exec -T postgres pg_restore -U billing -d billing_restore --no-owner --exit-on-error /tmp/billing-restore.dump
docker compose exec -T postgres rm -f /tmp/billing-restore.dump
docker compose exec -T postgres psql -U billing -d billing_restore -c "SELECT count(*) FROM users"
```

Remove it afterwards with `docker compose exec -T postgres dropdb -U billing
billing_restore`, and start the services again with `python scripts/server.py
start`. Never overwrite the live database files with filesystem commands.

### Where the database is kept

`POSTGRES_DATA_LOCATION` in `.env` chooses where PostgreSQL keeps the live
billing database:

| Value | Where | Notes |
| --- | --- | --- |
| `./billing-data/postgres` (default) | A folder next to `docker-compose.yml` | Easy to see and to copy with the machine's own backup tools while the stack is stopped. |
| `postgres_data` | A Docker volume | Recommended with Docker Desktop on Windows and macOS. |

On Linux both are plain directories on the same disk: they are equally fast
and equally safe. Docker Desktop on Windows and macOS runs the containers in a
virtual machine and shares host folders into it. Every write to a folder then
crosses that boundary, which makes small, synced writes several times slower,
and Docker does not document that a sync to disk is passed through to the
host's disk. PostgreSQL relies on that sync to keep committed transactions
after a power cut. A Docker volume is stored inside the virtual machine's own
disk, where syncs are reliable. Billing writes are few, so the speed rarely
matters; the reliability does.

Another path on the host also works, and so does any volume declared in
`docker-compose.yml`.

### Data checksums

A new database keeps a checksum of every page, so a page the disk damaged is an error instead of wrong data, and the next backup, which reads every table, fails and is reported. A database created before this was the default has none. `SHOW data_checksums` says which:

```shell
docker compose exec -T postgres psql -U billing -d billing -Atc "SHOW data_checksums"
```

Turn them on once, with the server stopped; a billing database takes seconds. If it is interrupted, run it again: they count as on only once every page has one.

```shell
python scripts/server.py stop 5m
docker compose run --rm --no-deps --user postgres --entrypoint pg_checksums postgres --enable --progress -D /var/lib/postgresql/data
python scripts/server.py start
```

### Moving the billing database

Changing `POSTGRES_DATA_LOCATION` does not move the data: PostgreSQL starts
with an empty database in the new place. The API notices a billing database
created after the newest backup and refuses to start, so balances are never
served from an empty database by mistake. To move the database, back it up,
switch, and restore the backup into the new place:

**Windows (PowerShell)**

```powershell
docker compose stop api worker remote-worker cleanup
docker compose run --rm --no-deps api python -m app.backups now
$backup = Get-ChildItem .\billing-data\backups\billing-*.dump | Sort-Object Name | Select-Object -Last 1
docker compose stop postgres
# Now set POSTGRES_DATA_LOCATION in .env.
docker compose up -d --wait postgres
docker cp $backup.FullName "$(docker compose ps -q postgres):/tmp/billing.dump"
docker compose exec -T postgres pg_restore -U billing -d billing --no-owner --exit-on-error /tmp/billing.dump
docker compose exec -T postgres rm -f /tmp/billing.dump
docker compose up -d
```

**macOS and Linux**

```bash
docker compose stop api worker remote-worker cleanup
docker compose run --rm --no-deps api python -m app.backups now
backup=$(ls billing-data/backups/billing-*.dump | sort | tail -n 1)
docker compose stop postgres
# Now set POSTGRES_DATA_LOCATION in .env.
docker compose up -d --wait postgres
docker cp "$backup" "$(docker compose ps -q postgres):/tmp/billing.dump"
docker compose exec -T postgres pg_restore -U billing -d billing --no-owner --exit-on-error /tmp/billing.dump
docker compose exec -T postgres rm -f /tmp/billing.dump
docker compose up -d
```

To move it to a managed PostgreSQL instead, see [Moving a running server](scaling.md#-moving-a-running-server).

Then check balances, for example with `docker compose exec api python -m
app.admin status`. The old database is left where it was. Remove it once the
new one works, so that switching back later cannot start an outdated copy:
delete the `billing-data/postgres` folder, or the volume with `docker volume
rm` (`docker volume ls` shows its full name).

### Opening a database or backup in a viewer

Use a local PostgreSQL client such as `psql`, DBeaver, DataGrip, or TablePlus.
Billing data contains user emails, Google account IDs, and purchase tokens, so
do not upload it to online tools. Inspect a dump by restoring it into a
temporary database; never point a viewer at the live PostgreSQL volume or grant
the viewer write access to production.
