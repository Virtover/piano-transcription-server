# Agent guide

Piano Transcription Server: a FastAPI API, Dramatiq workers, and Redis, run with Docker Compose. It transcribes piano audio from a video URL or an upload to MIDI with Transkun, on a local GPU or, when that is busy, on RunPod Serverless. Billing (Google Play, Stripe) and sign-in (Google OAuth) are optional. Human documentation is in `docs/`; start from `README.md`.

## Commands

```powershell
.\.venv\Scripts\python -m pytest -q                              # all tests; no Docker, GPU, or credentials needed (.venv/bin/python on macOS/Linux)
docker compose run --rm api python -m app.config check           # validate server.env, .env, and secrets, offline
docker compose run --rm api python -m app.config check --online  # also test storage, RunPod, Google Play for real
docker compose run --rm api python -m app.config requirements    # what external services must provide; --json for agents, --feature/--section for only part
.\.venv\Scripts\python -m app.config describe OUTSOURCE_TIMEOUT  # one setting or secret: file, value, default, docs line, features; host only
docker compose run --rm api python -m app.config features --json # the optional features: on or off, what each needs, what is missing
python scripts/setup.py status                                  # the same for people; python scripts/setup.py <feature> sets one up and tests it
python scripts/setup.py fix                                     # repair env files, secret files, and settings; also check [feature], set [NAME]
docker compose run --rm api python -m app.config check --json   # each problem with the settings and secrets it names; validate NAME VALUE checks one value
docker compose up -d --build                                     # the stack; OUTSOURCE_PROVIDER in server.env switches RunPod on
python scripts/server.py restart 5m                              # announced restart; also: stop 10m, start (also first start), status, cancel
python scripts/server.py restore 2                               # billing database from a backup: latest, a name, or Nth newest; --from local, --fallback
python scripts/admin.py status                                  # live picture; also jobs, user, users find, billing, limits, nodes, audit
python scripts/admin.py e2e --backend remote                  # real unbilled test jobs end to end, checked by their MIDI; --backend local, auto
python scripts/admin.py nodes invite laptop                     # home cluster hub: nodes hub <tailnet ip>, invite, revoke, on/off, allow/deny
python scripts/server.py join laptop.json                       # on a device: become a node; then start, stop, restart, update, status
python scripts/kube.py local up                                 # Kubernetes: a test cluster on this PC; up, update, status, down for a real one
python scripts/kube.py restart 5m                               # server.py's and admin.py's commands on a cluster: restart, stop, start, cancel, admin
```

`check --online` is the way to confirm a setup step worked. Code changes reach the containers only after a rebuild, for example `docker compose build api`.

## Layout

| Path | What |
| --- | --- |
| `app/config.py` | All settings (typed, grouped by prefix), validation, and the `check`, `features`, and `requirements` commands |
| `app/features.py` | The optional features in one table: what turns each on, what it needs and excludes, its settings and secrets; validation reads it |
| `app/requirements.py` | What external services must provide, derived from the configuration |
| `app/online_check.py` | The `check --online` service checks |
| `app/api/routes/` | HTTP endpoints |
| `app/worker/tasks.py` | Job lifecycle, billing settlement, local and remote actors |
| `app/outsource/` | Routing between local and RunPod, storage, the RunPod client |
| `app/cluster.py`, `docs/cluster.md` | A home cluster: the hub and its nodes, their switches and status, the settings nodes take from the hub, public addresses, billing nodes leave to the hub |
| `app/worker/supervisor.py`, `app/worker/load.py` | With Compose: Dramatiq as children, by the cluster's switches; how busy the device is, for placing jobs |
| `app/worker/places.py` | Places on a device's models: a job holds one until its model step ends, and the worker has twice as many threads on a GPU |
| `app/lyrics.py` | Lyrics from a video link's captions: the track chosen at the check, written by the audio's own yt-dlp run (no request of its own), parsed to timed lines cut to the clip, `lyrics.json` beside the result, `GET /api/transcriptions/{id}/lyrics`; bounded for untrusted files |
| `app/sheet_music.py`, `app/api/routes/sheet_music.py` | Sheet music of any MIDI file (`POST /api/sheet-music`): bars from the tempo map, a sixteenth grid, two staves, the score as JSON for the app or MusicXML; bounded for untrusted files |
| `app/chords.py` | The chord chart that comes with sheet music: key, tempo, chords by beat (a Viterbi pass over chord templates), and guessed sections; bars only where the file is metered |
| `app/chord_model.py`, `app/chord_model.npz`, `scripts/train_chord_model.py` | The learned chord model the chart's Viterbi pass mixes with its templates: a small GRU run in numpy, weights pinned by SHA-256, trained (with PyTorch, off the server) on POP909 and the evaluation songs |
| `app/youtube_account.py` | The YouTube account of `secrets/youtube_cookies.txt`: `video_sites.ask` makes a request YouTube refused once more with it, never the first; the breaker opens only if that is refused too |
| `app/video_check.py` | Reading a video's length with yt-dlp, by the API or, while a site refuses the hub's address, by a node |
| `docker-compose.hub.yml`, `docker-compose.node.yml`, `scripts/nodes.py`, `redis/node.acl` | The hub's published services; a node's worker; the host side of hub setup, invites, and join; a node's Redis rules |
| `docker-compose.cpu.yml` | The worker without a GPU, on a machine without one (a VPS hub): `WORKER_PROCESSOR=cpu` in `.env`, which `scripts/server.py` detects once and keeps `COMPOSE_FILE` in step with |
| `app/transcription/` | Audio, batching, and the model |
| `app/transcription/dettato/` | Vendored dettato (Apache-2.0) for ensemble jobs: four models, weights pinned by sha256 in `build/dettato-weights.txt` and fetched at image build; changed only in `hub.py` and `precision.py` (its `__init__.py` says how) |
| `app/transcription/ensemble_transcription.py`, `ensemble/` | Ensemble jobs: its three GPU phases in the device budget (`pitched.py`: the transcriber pass in a sliding buffer, per-segment repair; `drums.py`: whole-recording drums in pieces; `frames.py`: song-frame times; `midi.py`: the multi-track MIDI), and `cpu.py`, dettato.cpp in a process of its own |
| `app/transcription/ensemble/piano_levels.py`, `app/variants.py` | An ensemble result's five piano levels (full to beginner), from the standalone `multitrack_to_piano.py` (advanced and full still byte-identical to it, the lower levels' melody improved since); a result's variants, their files beside it, the child process that makes them within limits, and the remote worker's fallback for RunPod endpoints that return none |
| `app/transcription/stream_audio.py` | Long recordings from disk: the converted WAV read a window at a time, resampled copies as files read through np.memmap (soxr's streaming output equals its one-shot output) |
| `app/memory.py` | `WORKER_MIN_FREE_RAM_GIB`: a local job starts only when its estimated RAM leaves that free in the container's real room (cgroup limit, `WORKER_MEMORY_LIMIT`); only the unused part of running jobs' reservations is held back |
| `app/disk.py` | `MIN_FREE_DISK_GIB`: jobs wait for disk room, a job whose disk filled up is tried once more, the API refuses submissions while the disk is full, and warns while it is low |
| `dettato_cpu/` | `server.cpp`, the dettato.cpp tool CPU workers run, built in `Dockerfile.worker`'s `dettato-cpp` stage |
| `app/transcription/budget.py` | The per-device memory budget that piano and ensemble steps share |
| `app/developer_ads.py`, `app/admin/ads.py` | Developer ads: made-up full-screen ads only developers' apps show when idle; texts, font, colours, the app's drawing or up to six images (stored by SHA-256 in the billing database); stored from the admin web page, read by `GET /api/developer/ads` |
| `app/announcements.py` | Announcements for the apps: checks, who sees which, and the API's cache; written by `app/admin/announce.py` and the admin web page, read by `app/api/routes/announcements.py` |
| `app/billing.py` | Billing database (PostgreSQL; SQLite only for legacy installs), also job diagnostics |
| `app/stripe_billing.py`, `app/api/routes/stripe.py` | Stripe: checkouts, the portal, webhooks, and the sync that makes up for missed ones; gives only what it read from Stripe as paid |
| `app/backups.py` | `python -m app.backups`: billing backups, which are kept, and the encrypted off-site copies |
| `app/error_report.py` | Optional error reports of the API and workers to `ERROR_REPORT_URL`, with secrets redacted |
| `redis/` | The Redis users and their rules (`users.acl`), and the script that gives them to Redis at start |
| `runpod/handler.py` | The RunPod Serverless handler, built with `Dockerfile.runpod` |
| `build/` | What image builds download through: apt's mirror lists, `fetch.py` (files with a checksum), `pip_install.py` (PyPI and PyTorch's index, or their mirrors); images fall back through Docker's own `registry-mirrors` ("Download sources of a build" in `docs/setup.md`) |
| `app/admin_web/` | The optional admin web page behind Cloudflare Access: token checks, read-only routes, lowering its own access |
| `app/admin/`, `app/controls.py`, `scripts/admin.py` | `python -m app.admin`: status, jobs, users, the billing report, and temporary limits the API reads from Redis; the host script runs it in the API container |
| `deploy/kubernetes/` | The Kubernetes deployment: `base/`, the real cluster's overlay, and `local/`, a test cluster on this PC; `tests/test_kubernetes.py` keeps it in step with `docker-compose.yml`. Tested only on the local cluster, never yet on real infrastructure |
| `scripts/kube.py` | Kubernetes from the host: up, update, status, down, for a real cluster and, with `local`, the test cluster; `config` writes the component from `cluster.env` |
| `scripts/setup.py` | Guided setup of the optional features on the host, from `features --json` and `requirements --json`; tests them, repairs the files (`fix`), and changes any setting (`set`) |
| `app/diagnosis.py` | `check --json`, `validate`, and `session`: problems with the names they concern, for `scripts/setup.py`, answered by one container that reads the checkout's files as they change |
| `app/maintenance.py`, `scripts/server.py` | Planned restarts and shutdowns: the notice clients see, and the host script that drives them |
| `scripts/stacks.py` | Where the server runs, for the host scripts: requests built on a few primitives, `ComposeStack` gives them with the docker CLI and `KubeStack` (in `scripts/kube.py`) with kubectl. A change to server.py or admin.py reaches both |

## Reading and testing economically

- **Which test covers what** is the table in "What is covered" in `docs/testing.md`. Run the file for the code you changed (`pytest -q tests/test_<name>.py`), and the whole suite (about 90 s) once at the end.
- **Tests that keep files in step**, worth running after editing either side: `test_config.py` (settings, `docs/configuration.md`, `server.env.example`), `test_features.py` (`FEATURES`, `server.env.example`, the docs), `test_kubernetes.py` (`deploy/kubernetes`, `docker-compose.yml`), `test_requirements.py` (`RUNPOD_CUDA_VERSION`, `Dockerfile.runpod`), `test_server_script.py` (no script but `scripts/stacks.py` builds a `docker compose` command).
- **A setting:** `app.config describe <NAME>` instead of reading `app/config.py` and `docs/configuration.md`. For other parts of a long doc, Grep for the heading or name and read from that line.
- **Large files:** search `app/admin_web/static/admin.js` and `admin.css` with Grep and read only the matching part; `scripts/kube.py`, `app/config.py`, and `app/billing.py` likewise. The PNG files are only images.
- **Filter the JSON commands:** `requirements --json --feature <key>` or `--section <name>`, and `features --json --feature <key>`, print only what a task needs; the full outputs are about 20 KB each.

## Conventions

- **Secrets are files** in `secrets/` (mounted at `/run/secrets`), never env file values. **Choices are in two files:** `server.env`, the server's settings, the same on every deployment, and `.env`, only what Docker Compose itself reads (`COMPOSE_ONLY_VARIABLES` in `app/config.py`). A real Kubernetes cluster's own choices are in `deploy/kubernetes/cluster.env` (`CLUSTER_CHOICES` in `scripts/kube.py`), which becomes the component `deploy/kubernetes/cluster`: never edit manifests for one cluster. Container paths are wiring, in `docker-compose.yml` and `deploy/kubernetes/base/wiring.yaml`. A check that applies to one deployment is gated on `DEPLOYMENT` (`uses_compose_profiles`, `tunnel_enabled`).
- **Every setting is documented** in `docs/configuration.md`; a test fails otherwise. Durations use units (`30s`, `2m`, `1d`).
- **An optional feature is a row of `FEATURES`** in `app/features.py`: its switch, needs, exclusions, settings, and secrets. Add a rule there, not in `validate_settings`, and give the feature a block in `.env.example` and a row in "Optional features" in `docs/configuration.md`; tests keep the three in step.
- **Docs and skills describe only this project.** What a provider must offer lives in `app/requirements.py`, stated as an intent with its reason ("signed links must work from any IP address"), with values calculated from settings and code. Never add provider menu paths or setting names to docs or skills: they go stale. Where a provider's API can read a setting, verify it in `app/online_check.py`.
- **Docs serve every OS.** A command that runs the same everywhere (`docker`, `python`, `curl`) goes in one ```` ```shell ```` block. One that differs gets a `**Windows (PowerShell)**` block followed by a `**macOS and Linux**` block (bash, also valid in zsh). Give the user the commands for their OS.
- Match the surrounding code's style and comment density. Add or update tests with every change.

## Setup tasks

People can run `python scripts/setup.py`. For guided setup by an agent, use the skills in `.claude/skills/`: `setup-runpod` for outsourcing, `setup-google` for sign-in and billing. The Cloudflare Tunnel has no skill; follow `docs/cloudflare-tunnel.md`. These rules apply to any agent:

- Take the requirements from `requirements --json`, and look up the providers' current documentation for where each is set.
- Never ask for a secret in the chat or read secret files; give the user the command to write it, then check the file exists.
- Ask before outward-facing actions: pushing images, changing a cloud account, restarting a stack that serves users.

## Pitfalls

- `Set-Content -NoNewline <file> <value>` swaps its arguments in Windows PowerShell 5.1 and creates a file named after the secret. Always use `Set-Content -Path <file> -Value <value> -NoNewline`.
- The worker venv's tests import `torch` and `transkun`; in the repo `.venv` they are skipped (`pkg_resources` is missing). Run them in a worker image (`docs/testing.md`), with `--user root`: its packages are in `/opt/venv`, which the `app` user cannot change.
- The worker image is Ubuntu 24.04 for Python 3.12 (`Dockerfile.worker`): yt-dlp, which runs on untrusted media, drops Python versions past their end of life, so keep the worker on a supported Python. The RunPod image (`Dockerfile.runpod`) runs no yt-dlp and stays on 22.04.
- The server serves many users at once: every change keeps memory per job bounded (independent of the recording's length), throughput per GPU high, jobs interleaved fairly, and job handling restart-safe.
- Ensemble jobs (`mode` `ensemble`, dettato) replaced piano arrangements (AMT-APC piano covers with styles). Where a name is stored or sent between versions it keeps the old word: the queue and stored mode `arrangement`, the actor name `arrange_job`, the cluster task `arrange` (also accepted as `ensemble`), the heartbeat field `arrangement`, the node hardware key `arrangements`, the error code `arrangement_unavailable`. Never rename those; `WORKER_ARRANGEMENT*` are deprecated aliases of `WORKER_ENSEMBLE*`.
- Ensemble jobs are on by default (`WORKER_ENSEMBLE`). One runs only on a worker that consumes the `arrangement` queue: the setting on, and room on a GPU for `WORKER_ENSEMBLE_MEMORY_GIB` (1.25 times as much where float32), or a CPU worker. Otherwise it waits.
- dettato runs in bfloat16 only where it is native (compute capability 8.0 or more, `dettato/precision.py`); older GPUs run float32. Never force bfloat16 on them: cuDNN's GRU fails there.
- dettato's drum router decides one model from the whole recording, and the networks span it: never split the drums into independent chunks (on one song the router moved from 0.54 to 0.42, the other model). `ensemble/drums.py` runs the whole computation in pieces instead.
- Note ends often fall on half frames: compute times and indices from song frame numbers as the package does (`ensemble/frames.py`), never from times relative to a slice, or ends round to the other frame.
- dettato's track grouping is a clustering that a few changed notes can reshuffle (in the package itself, a float32 versus float64 sum moved the track agreement to 0.66). Compare ensemble results by their notes before grouping, not by their tracks.
- The RunPod endpoint must run an image with dettato's weights and reads the same `WORKER_ENSEMBLE` default; with `false` there it fails the ensemble jobs sent to it. Servers send mode `ensemble`, which endpoints on an older image refuse: update the endpoint first.
- Never load a whole recording into memory in the ensemble path: read it through `stream_audio` and keep copies as files in the job's folder; a recording may be hours long. Keep any whole-recording step linear in time and memory (dettato's grouper decode was cubic).
- The piano levels' bytes are pinned by digests in `tests/test_piano_levels.py`. For a source without a sustain pedal (every ensemble result), advanced and full are byte-identical to the user's `multitrack_to_piano.py` (`GOLDEN`, `SCRIPT_LEVELS`); beginner, easy, and intermediate are the module's own since their melody was improved (2026-11-28: a new pitch outweighs the beat when the tune is thinned, gaps allow for timing drift, a voice is preferred, a piano part's tune skips what is struck under a held tune note). A source with its own pedal (a piano transcription) keeps it at full, advanced, and intermediate (`PEDALLED`, the module's own). A speed-up must keep them; a deliberate change of output needs the user's word and new digests. `app/variants.py` and `piano_levels.py` import neither `app.config` nor torch: the RunPod handler and the child process `python -m app.variants` use them.
- A change to what `app/sheet_music.py`, `app/chords.py`, or the chord model's weights make of the same file raises that number in `sheet_music.REVISIONS` (a digest test fails until then): apps offer their users the new version by it.
- An ensemble job's `variants` field decides what the API offers, never the files present: a level is announced only once stored. A failure to make levels never fails the job, and late levels (an older RunPod endpoint) are announced only while the job is still completed with the same result.
- dettato's drums need a source recorded at 40 kHz or more; the server converts to 44.1 kHz, so the source's own rate (`DownloadedAudio.source_rate`) decides, never the converted file's.
- Only `secrets/` is git-ignored for secrets: check `git status` for stray files after writing one.
- The services run as user ID 10001. The `prepare` Compose service (`app/prepare.py`) gives them `/data` and `billing-data` before every start; it must never touch the PostgreSQL cluster.
- Starting without `secrets/postgres_password` or a file in `secrets/redis` makes Docker create an empty folder in its place. `scripts/server.py start` and `restart` replace it with a generated password.
- The workers cover `secrets/cloudflare` (the tunnel token) with an empty folder, which needs the folder to exist: without it they fail with `make mountpoint "/run/secrets/cloudflare": read-only file system`. `scripts/server.py start` creates it.
- Stripe's keys are in `secrets/stripe`, which the workers cover in the same way (`scripts/server.py start` creates the folder), and on Kubernetes in `piano-stripe`, mounted only in the API.
- Never take a Stripe subscription's period from the subscription: Stripe moves it on before the renewal is paid. Use the latest paid invoice (`stripe_billing.paid_period`).
- A stopped container keeps the ID of its network; once the network is created again (`docker network prune`, a Docker Desktop reset), it fails with `failed to set up container networking: network ... not found`. `scripts/server.py start` and `restart` remove such containers first, so `up` creates them anew.
- Every service drops all Linux capabilities and runs with `no-new-privileges`; Redis, PostgreSQL, and the hub's storage keep the five their images need to switch to their own user (`<<: *switches-user`), and `prepare` keeps only `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, and `FSETID` (without `FSETID` the setgid bit on `billing-data` folders is silently lost). A new service gets the same, through `<<: *unprivileged`.
- Redis replays its append-only file as its locked `default` user: `redis/start.sh` loads it with the port closed, then the users. Never start Redis with `--aclfile` directly, or transactions vanish at its next restart. A change to Redis's users or start: run `tests/test_node_redis_rules.py` with `PIANO_DOCKER_TESTS=1`.
- `docker kill` is a deliberate stop to Docker, which does not restart the container; to test a crash, make the process exit (`SHUTDOWN NOSAVE` for Redis).
- A node never reaches PostgreSQL: `tasks.billing` is `cluster.HubBilling` there, and the leading API settles from the job's state. Keep worker code from calling other billing methods.
- Redis refuses clients without a password. Every service signs in as `app` with `REDIS_PASSWORD_FILE`; only the `redis` service sees all of `secrets/redis`, which an empty mount hides from services that mount `secrets/`. A new Redis client must pass `**settings.service.redis_options()`; Dramatiq gets a client, because it ignores a password beside a URL. fakeredis does not enforce Redis's user rules.
- The RunPod image installs PyTorch for a fixed CUDA version, `RUNPOD_CUDA_VERSION` in `app/requirements.py`; a test keeps `Dockerfile.runpod` in sync with it. pip's default PyTorch targets a newer CUDA and fails on hosts whose driver does not support it.
- Settings and secrets are read once, at startup: after writing a secret file, `docker compose restart <service>`. `docker compose up -d` restarts only services whose configuration changed.
- With `JOB_STORAGE=s3`, cleanup deletes the job files its own Redis does not know: a bucket must never be shared by two servers, such as a development copy and production.
- Docker's default networks have no IPv6 route out, and HTTP clients there fail with `Network is unreachable` on hosts that also have IPv6 addresses. `app/network.py`, installed when `app/config.py` loads, then makes name lookups return only IPv4; `app/url_safety.py` still checks every address.
- Every image build is about 8 GB. When Docker Desktop's disk fills up, builds fail with `error reading from server: EOF` and Docker stops starting. See "Freeing disk space" in `docs/setup.md`.
