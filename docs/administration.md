# 🛠️ Administration

`python scripts/admin.py` shows what the server is doing and changes it while it runs: jobs, user accounts, the billing figures, and temporary limits. Run it on the host, in the project folder:

```shell
python scripts/admin.py status
python scripts/admin.py --help
```

Each command has its own `--help`, for example `python scripts/admin.py jobs cancel --help`.

The script runs `python -m app.admin` in the `api` container, which has the billing database, as the same user as the services, so files it writes stay usable by them. It adds two things to `docker compose exec api python -m app.admin`, which runs the same commands: the audit log names you by your user name on this machine, and without a terminal, as in a script or a pipe, the container gets none either.

Every command that changes something:

* writes an entry to the audit log, with who (`--by`, by default your user name), what, when, and why (`--reason`). A change to a balance or an account is saved together with its entry, so neither exists without the other. A change kept in Redis is made only when the audit log can be reached, and says so if its entry could not be written afterwards. See [Audit log](#-audit-log).
* needs a reason when it is destructive or affects a user: cancelling a job or queueing it again, credits, deleting an account, and blocking a user. In a terminal, it asks for a missing one. A reason must not contain an email address, because reasons are kept after an account is deleted.
* shows what it will change and asks first when it changes a job or a balance: cancelling a job, queueing it again, and adding or taking away minutes. Deleting an account asks you to type its email address. `--yes` skips the question, for scripts. Without a terminal and without `--yes`, nothing is asked and nothing changes.
* shows what it would do with `--dry-run`, and changes nothing.
* names a job by at least 8 characters of its ID, as the job list shows them. Commands that only read take any unique start.
* prints the command that undoes it, when there is one.
* behaves like the matching action of a user or of the server: a cancelled job is charged like one the user cancels, and a job queued again is checked, reserved, and routed like a new one.

Every command prints JSON with `--json`, for scripts and monitoring. A change prints `{"dry_run": true, "plan": ...}` or `{"dry_run": false, "result": ...}`, and needs `--yes` where it would ask. No output contains secrets or purchase tokens.

When Redis or the billing database cannot be reached, a command says so in one line and exits with code 2; `--debug` before the command, as in `python scripts/admin.py --debug status`, shows the traceback.

## 📊 Status

```shell
python scripts/admin.py status
```

The first thing to look at when users say the server is slow:

* **Jobs:** places used out of `MAX_ACTIVE_JOBS`, jobs by status (being checked, uploading, queued, processing), and how many are assigned to the local and the remote backend.
* **Local worker:** its heartbeat, with how many jobs it runs at once and its average job time. With several local workers, their totals and then one line for each, named by container and process. No heartbeat means the worker is stopped or not consuming the local queue.
* **Ensemble:** whether [ensemble transcriptions](api.md#-ensemble-transcriptions) are on (`WORKER_ENSEMBLE`), and how many of the local workers take ensemble jobs. Each worker's line says "ensemble jobs" when it does, and the queues include the ensemble queue (named `arrangement`) while the feature is on. Ensemble transcriptions are on but none of the workers takes them when no GPU has room; the worker's log says so.
* **Waiting:** jobs queued but not running yet, per backend, and how long the oldest has waited. A wait that keeps growing means too few workers; see [Metrics for scaling](architecture.md#-metrics-for-scaling).
* **Video checks:** links being checked for their length right now, by every API replica together, out of `MAX_VIDEO_CHECKS`. When all places stay taken, users get `503` when they submit or price a link.
* **API leader:** the API replica that runs backups and the abandoned job check, by container. `none` means no API is running, or it lost Redis; see [Several API replicas](architecture.md#several-api-replicas).
* **Remote:** remote slots in use out of the limit, when outsourcing is on.
* **Queues:** messages in the local and remote queues that are not finished yet, including ones a worker has taken, and dead-lettered messages.
* **Disk:** space used by job files, and space free on the data volume. With Docker Desktop (Windows and macOS), the volume is in Docker's virtual disk, so the free space and total are that disk's limit, about 1 TB by default, not the host's drive: check the drive itself, where the virtual disk grows.
* **Backups:** how many billing backups are on this disk and the age of the newest; with off-site copies on, when the last copy succeeded, or why it failed.
* **Maintenance:** a pending restart or shutdown, from `scripts/server.py`.
* **YouTube account:** with a [YouTube account](configuration.md#youtube-account), whether it still signs in, and when that was checked.
* **Video sites:** for each site with something to report, whether its links are refused because it rate-limited this server or stopped answering, for how long and why, or whether they are read one at a time to recover; downloads running; and how many incidents there were. See [When a video site refuses the server](api.md#-when-a-video-site-refuses-the-server).
* **Controls:** active [limits](#-limits).

## 🧾 Jobs

```shell
python scripts/admin.py jobs --failed --since 1d
python scripts/admin.py jobs show 3f2a9c1e
```

`jobs` lists recent jobs from their [diagnostics records](architecture.md#-job-diagnostics), newest first, so jobs that ended long ago are included until `JOB_DIAGNOSTICS_RETENTION`. Filter with `--failed` or `--status`, `--user` (email address or user ID), `--backend local` or `remote`, `--mode piano` or `ensemble` (the old words `transcription` and `arrangement` also work), and `--since` (a duration such as `2h` or `7d`). `--limit` sets how many are listed (default 30).

A job is named by its ID or its first characters, as the list shows them.

Each job shows its mode: `piano` or `ensemble`. A job from before ensemble transcriptions that still has a style shows as "piano cover" with it, and records from before arrangements existed read as piano jobs.

* **`jobs show <job>`** prints everything known about the job: its live fields in Redis while they exist, the diagnostics record with the full error that users never see, its billing reservation, the files in its folder, and, once it completed, its variants: `raw` and an ensemble job's piano levels that exist (the admin web page shows them too).
* **`jobs cancel <job>`** cancels a queued or processing job, for example one stuck after a crash. It is charged like a job the user cancels: nothing below 5% progress, then part of its cost. `--refund` charges nothing, for a job that is stuck through no fault of the user. A worker running the job stops at its next progress update. Jobs being checked or uploaded are not queued yet; their placeholder expires on its own.
* **`jobs requeue <job>`** queues a failed link job again, under the same job ID, so the user's app finds it. It is checked, reserved, and charged like a new submission, because the failure gave the minutes back, and it counts against the job limits. Routing chooses the backend, or `--local` and `--remote` choose it. It works while the failed job is still in Redis, an hour after it failed. Failed uploads cannot be queued again: the file is deleted when the job fails. An app that stopped polling after the failure shows the job again when it next asks for its status.

## 👤 Users

These commands need billing; without it there are no accounts.

```shell
python scripts/admin.py user user@example.com
python scripts/admin.py user user@example.com credit 30 --reason "refund for a failed job"
python scripts/admin.py user user@example.com credit -30 --reason "chargeback"
python scripts/admin.py user dev@example.com developer on --reason "tests the app"
python scripts/admin.py user user@example.com delete --reason "deletion request by email"
python scripts/admin.py users find example.com
python scripts/admin.py users credit-all 10 --reason "sorry for the outage"
python scripts/admin.py users grants
python scripts/admin.py users credit-all-undo <grant> --reason "given by mistake"
```

A user is named by email address or user ID. The email must belong to someone who has signed in at least once. If a name matches two accounts, which happens only when one account's ID is another's email address, the command stops and asks for the user ID.

* **`user <user>`** shows the paid and monthly balances, the running subscription and its last ones, minutes reserved by running jobs, the last and next renewal of the monthly minutes, a block, purchases with order IDs and whether they were voided, the latest balance changes, and recent jobs. A negative balance means a refunded purchase's minutes were already used; see [Refunds and chargebacks](google-play-billing.md#-refunds-and-chargebacks).
* **`credit <minutes>`** adds paid minutes, which never expire, or takes them away with a negative number. It shows the balance before and after, and asks first. The balance can go below zero. The reason is kept with the balance change and in the audit log.
* **`developer on|off`** makes the account a developer's, or ends that. A developer's jobs are never charged and hold no minutes, and they are not held to the per-user job limit; the total limit still applies. The balance stays as it is and is charged again from `off`. The API tells the apps (`developer` in `GET /api/billing/balance`), which then show unlimited minutes, the developer background, each job's details, and the server's state from `GET /api/developer/server`. A reason is required, and the change is in the audit log as `user.developer`.
* **`grant [off] [--title TITLE] [--shown-reason TEXT] [--unlimited]`** gives the account a title the apps show on its balance (at most 24 characters, such as `Unlimited`), the reason shown with it (at most 280), and, with `--unlimited`, unlimited transcriptions: its jobs are never charged and hold no minutes, and it may send videos as long as any plan allows. Unlike a developer, it keeps the per-user job limit and sees no developer extras. A grant is kept by email address, so it may be given before the person first signs in, and works on a server without billing, where only the title shows (`GET /api/account/title`). `off` ends it; deleting the account ends it too. A reason is required, and the change is in the audit log as `user.grant`. The admin web page has the same on an account's page (Give title).
* **`delete`** deletes the account and its data, the same as `DELETE /api/account`, including running jobs and remaining minutes, and cannot be undone. It asks you to type the account's email address, or its user ID if it has none. See **Account deletion** in the [API guide](api.md#-account-deletion) for what is kept. Use it for deletion requests that arrive by email or a web form.
* **`users credit-all <minutes>`** gives every account that many paid minutes, which never expire, in one transaction with one audit entry, `users.credit_all`. It shows how many accounts there are and the minutes in all, and asks you to type `give <minutes> to all`. It only adds, at most 10000 minutes for each account, and needs a reason. Accounts made later get none. Its answer names the grant and the command that undoes it.
* **`users grants`** lists the latest grants to every account, with their IDs and whether they were undone.
* **`users credit-all-undo <grant>`** takes a grant back, once: from each account, the grant's minutes or the paid minutes it has left free of running jobs, whichever is less, so no balance goes below zero. Minutes already used stay used. It shows how many minutes come back and how many stay, asks first, and needs a reason; the audit log has it as `users.credit_all_undo`.
* **`users find <text>`** lists the accounts whose email address or user ID contains the text, at least 3 characters, for when you know only part of an address, with the title each was given. `%` and `_` are matched as written.

## 💰 Billing

```shell
python scripts/admin.py billing --per month --since 365d
python scripts/admin.py billing --remote-price-per-hour 1.2
```

Whether the price per minute covers the GPU time:

* **Minutes** per day or month (`--per`): sold (real packs only), plans (minutes real subscriptions gave, net of their voids, told from packs' voids by their order), test, given free as monthly minutes, used by transcriptions, expired unused at a monthly renewal, taken back for voided purchases, and changed by hand. `--since` sets how far back (default `30d`). Balance changes are recorded from the version that added this command on; earlier ones are not in the report, and it says so.
  * **Test** counts what is no sale, packs and plans both: Google Play licence testers' purchases and subscriptions, and Stripe test mode, net of their refunds (a voided test purchase never reduces "Sold", "Plans" or "Voided"). Promo-code and rewarded purchases are no sales either; they are counted apart as **promo**, shown in the JSON, the admin web page, and a line under the table, never in "Sold". Test and promo purchases give minutes like any other, so balances do not differ.
  * Tests are told from sales only from the version that added this on (the report says from which date); earlier purchases count as sold. `billing mark-tests` asks Google Play again about the stored purchase and subscription tokens (`--limit` per run, default 100, then run it again; it goes on where it stopped, `--restart` begins again), counts the tests and promos found apart, and changes no balance. Tokens Google no longer knows stay sold. Stripe purchases made earlier in test mode cannot be marked this way.
* **Negative balances:** how many users owe minutes, and the largest.
* **Voided purchases:** when the API last read them from Google Play.
* **Completed jobs and their run time** per backend. Run time is from start to finish, including the download, so it overstates the time a remote GPU is billed for. With `--remote-price-per-hour`, your provider's price per hour of the GPU you use, it estimates the remote cost. Job records are kept for `JOB_DIAGNOSTICS_RETENTION`, which limits how far back this goes.

Times are in UTC.

## 🚦 Limits

Temporary controls for abuse or a blocked video site. They apply to the next request, without editing `server.env` or restarting, and never stop running or queued jobs.

```shell
python scripts/admin.py limits
python scripts/admin.py limits pause --message "Back at 18:00 UTC" --for 2h
python scripts/admin.py limits resume
python scripts/admin.py limits links off --for 1d
python scripts/admin.py limits links on
python scripts/admin.py limits sites reset youtube.com
python scripts/admin.py limits block user@example.com --reason "abuse" --for 7d
python scripts/admin.py limits unblock user@example.com
python scripts/admin.py limits per-user 1 --for 6h
python scripts/admin.py limits per-user default
```

* **`limits`** shows what is active, and for how long.
* **`pause`** refuses new transcriptions, links and uploads, with `503` and the `--message` (or a default) as `detail`. It is lighter than a [planned restart](architecture.md#-planned-restarts-and-shutdowns): nothing is announced in advance, and asking a cost still works. `resume` ends it.
* **`links off`** refuses video links, and their cost, with `503`; uploads are still accepted. Use it when a video site blocks the server. `links on` ends it.
* **`sites reset`** accepts links to a site again before its cooldown ends, and starts its next cooldown from the first again. Name the site by any of its hosts, such as `youtube.com` or `youtu.be`; without one, every site is reset. Use it once the site answers again, for example after the server's address changed. Resetting while the site still refuses the server only brings the next refusal sooner.
* **`block`** stops a user from starting transcriptions or checking a link's cost, with `403`. The user does not see the reason. Reading jobs, the balance, and deleting the account still work. Needs billing. `unblock` ends it.
* **`per-user`** replaces `MAX_ACTIVE_JOBS_PER_USER` while it is set; `default` goes back to the setting. Users above the new limit keep their jobs and cannot add more until they are below it. Needs billing, like the setting.

`--for` (a duration such as `30m`, `2h`, or `7d`) removes a control on its own after that time; without it, it lasts until removed. A pause or links-off with `--for` sends `Retry-After` with the time left. The controls are kept in Redis, so they last through a restart of the API but not a loss of Redis data.

In a [home cluster](cluster.md), a video site's state is kept per public address, and `limits` lists each address that has one; `sites reset` resets every address.

## 🖥️ Devices

The devices of a [home cluster](cluster.md), and what each may do. The hub itself is the device `hub`, also without other devices.

```shell
python scripts/admin.py nodes
python scripts/admin.py nodes off laptop --reason "travelling"
python scripts/admin.py nodes on laptop
python scripts/admin.py nodes deny hub transcribe arrange
python scripts/admin.py nodes allow laptop dispatch
python scripts/admin.py nodes invite desktop --tasks transcribe,arrange
python scripts/admin.py nodes revoke laptop
```

* **`nodes`** lists every device: whether it takes work, its allowed tasks, its public address, what its jobs run on (each GPU's name and VRAM, free VRAM when the worker started, or the processor, cores, and RAM), how many jobs it takes at once and whether ensemble jobs share those places, and each service's state, what it runs now, and when it was last seen.
* **`off`** and **`on`** stop a device taking work, or let it again; running jobs finish either way. **`allow`** and **`deny`** change its tasks: `transcribe` (piano jobs), `arrange` (ensemble jobs; `ensemble` and `piano` are accepted as their names), `dispatch`, `check`, or `all`. They apply within 10 seconds and are written to the audit log.
* **`invite`**, **`revoke`**, and **`hub`** run on the host, because they write files in `secrets/`; see [Home cluster](cluster.md).

The admin web page's **Devices** section shows the same, and in read-write mode has the switches.

## 📣 Announcements

Messages the apps show, for example how to keep using the app if it is no longer in its store. Apps read them from [`GET /api/announcements`](api.md#-announcements) within about 15 seconds of a change.

```shell
python scripts/admin.py announce
python scripts/admin.py announce add play-takedown --severity critical --platform android --max-version 41 \
    --title "Update the app another way" --body "The app is no longer on Google Play.\nSee how to update it." \
    --link https://example.com/update --link-label "How to update" \
    --translation pl "Zaktualizuj aplikację inaczej" "Aplikacji nie ma już w Google Play." "Jak zaktualizować"
python scripts/admin.py announce end play-takedown
python scripts/admin.py announce --all
```

On Windows PowerShell, put the command on one line, or end each line with a backtick instead of a backslash.

* **`announce`** lists those that are active or scheduled, with who sees them; `--all` also lists ended ones.
* **`add`** shows the announcement as apps will get it, and asks first. Titles are plain text; a body may use the [formatting](#formatting) below. English is required: apps in other languages fall back to it. `--translation LANGUAGE TITLE BODY [LINK_LABEL]` adds a language, and can be repeated. On the command line, `\n` in a body starts a new line.
  * `--severity`: `info` (the default), `warning`, or `critical`. Critical ones cannot be dismissed unless you add `--dismissible`; other ones can unless you add `--not-dismissible`.
  * `--platform` (repeatable), `--min-version`, and `--max-version` choose the apps, by the version code they send. Apps that do not send theirs never get an announcement limited to some.
  * `--billing google_play|stripe` and `--updates google_play|github` (each repeatable) choose builds by how they bill and where they get updates. Left out, every build is meant. Apps that do not say are taken for Google Play builds. An announcement limited this way is not shown by a server of an earlier version, after a rollback; one for every build is.
  * `--link` must be `https`, on the standard port, without a user name or password.
  * `--start 2h` starts it later; `--for 30d` ends it on its own that long after it starts. Without `--for`, it lasts until ended.
  * The ID is a short name in lowercase letters, digits, and hyphens. Left out, it is made from the title, with `-2`, `-3`, ... added if that is taken, ended announcements included, so a title can be used again. An ID in use needs `--replace`, which overwrites that announcement. Apps remember dismissals by ID, so users who hid it do not see the new text: to show a change to everyone, use a new ID and end the old one.
* **`end`** stops showing it at once. It is kept, ended, so `--all` shows what was said, and its ID can be used again with `--replace`.

### Formatting

A body is written as text with a few marks. The [admin web page](#writing-announcements-on-the-page) adds them with shortcuts, and shows the result as you type.

| Write | To get |
| --- | --- |
| A blank line | A new paragraph. A single line break is kept as one. |
| `# Title`, `## Title` | A heading, or a smaller one. |
| `- item` or `* item`; `1. item` or `1) item` | A bulleted list; a numbered one, counting from its first number. |
| `**bold**`, `*italic*` | Bold, italic; `***both***`. |
| `[the guide](https://example.com/guide)` | A link. Only `https` links are accepted, as for the link button. |
| `\*` | A mark shown as typed: `\*`, `\[`, `\#`, `\-`, and `\\`. |

A mark without its pair is shown as typed. Apps get the text already parsed (see [the API](api.md#-announcements)), and those that show only text get it without the marks.

### Writing announcements on the page

In read-write mode, **Announcements → New announcement** opens the editor: the text on the left, and on the right a preview as apps will lay it out. The review step then shows the server's own result, which is what is published, and its ID; **Back to editing**, in both steps, returns to the form as you left it. The list shows each announcement as a row, with who sees it and until when; click one for its whole text and details. Under **Who and when**, the **Billing** and **Updates** checkboxes choose builds as `--billing` and `--updates` do; none checked means every build.

| Keys (⌘ on a Mac) | Does |
| --- | --- |
| Ctrl+B, Ctrl+I | Bold, italic; again to remove it. |
| Ctrl+K | A link around the selection, with its address selected to type. Pasting a link over selected text does the same. |
| Ctrl+Alt+1, Ctrl+Alt+2, Ctrl+Alt+0 | Heading, smaller heading, normal text, for the lines selected. |
| Ctrl+Shift+8, Ctrl+Shift+7 | Bulleted list, numbered list, for the lines selected; again to remove it. |
| Enter, Shift+Enter | In a list, the next item; on an empty item, the end of the list. Shift+Enter is a plain line break. |
| Ctrl+Shift+F, Esc | Full screen, and back. |
| Ctrl+/ | The shortcuts. |
| Ctrl+Z | Undoes shortcuts too, like typing. |

The form is kept as a draft in the browser while you write, and offered again the next time you open the editor, until it is published or discarded. Announcements are public text, so the draft holds nothing secret.

### Checks

An announcement is checked when it is written and again whenever it is read: texts have length limits and cannot contain control or invisible characters, such as right-to-left overrides, that could hide or reorder what users read; links, in a body too, must be `https`, in ASCII (an international host in its `xn--` form, so that a look-alike host such as one with a Cyrillic letter shows as what it is), and a body has at most 10. At most 10 are shown at once, and 200 are kept in all, ended ones included.

Announcements are rows of the `announcements` table in the billing database, each saved together with its audit entry, so they last through restarts, a power cut, and a loss of Redis data, and the billing backups include them. When the database cannot be reached, the API keeps answering with the announcements it read last. If it has read none since it started, it answers `503`, never an empty list, and tries again every 15 seconds without holding up other requests.

* **Restoring a backup** of the billing database brings back the announcements as they were then: one added since is gone, and one ended since is shown again. Run `python scripts/admin.py announce` after a restore.
* **A clock set back**, as after a power cut on a machine that did not sync its time, never hides an announcement as not started yet: the API takes the time as at least that of the latest change to an announcement, and logs that the clock is behind. A clock running ahead ends announcements early; keep the server's time synchronized.
* A change from the admin web page that seems to fail after **Confirm**, for example because the connection dropped, may have been made: check the list before making it again.

## 📺 Developer ads

Made-up full-screen ads for [developers' accounts](#-users) only: at random moments, one to five minutes of time in the app apart (never while a song plays), their app shows one of its own or one of these. Apps read them from [`GET /api/developer/ads`](api.md#-billing-endpoints) when they start, when the account becomes a developer's, and on return to the app at most every 10 minutes.

```shell
python scripts/admin.py ads
python scripts/admin.py ads add --product "Developer Fuel" --headline "Running low on you?" --body "One cup and you're back" --cta Refuel --art coffee --font cursive
python scripts/admin.py ads show developer-fuel
python scripts/admin.py ads show --app random
python scripts/admin.py ads end developer-fuel
python scripts/admin.py ads --all
```

* **`ads`** lists those shown; `--all` also lists ended ones.
* **`add`** stores an ad with the app's own drawings (`--art`, `random` by default), a `--font` (`random` by default), and `--colors` (two `#rrggbb`, random if left out). The ID is made from the product, like an announcement's; `--replace` overwrites the ad with that ID, and shows it again if it had ended. Images are added only on the page: this command runs in the API's container, which sees no files of the host.
* **`show`** makes every developer's open app show an ad now: a stored one by its ID, or with `--app` one of the app's own (`random`, or one by its drawing, such as `coffee`). Apps ask about every 10 seconds while open, so it appears within seconds; during a song, once it stops. The request lasts two minutes, so an app opened meanwhile shows it too, and each app shows it once. A newer request replaces it. An app from before this, or with these ads switched off in its settings, shows nothing. On the page: **Show now** beside an ad, and the buttons under **The app's own ads**.
* **`end`** stops showing one. It is kept, with its images, so it can be shown again with **Show again** on the page or `--replace`.

In read-write mode, **Developer ads → New ad** on the [admin web page](#-admin-web-page) opens the editor, with a preview as the app lays it out: the texts, a font, **🎲 Random font and drawing**, the banner's colours (random each time, or two chosen, with **🎲 Shuffle**), and up to six images (PNG, JPEG, WebP, or GIF, at most 1 MiB each), which the app shows in turn; with none, it draws the chosen drawing. Editing an ad keeps or drops its stored images and adds new ones. An image is recognised by its first bytes, never by its name, and stored once by the SHA-256 of its bytes in the `developer_ad_images` table; ads are rows of `developer_ads`, each saved with its audit entry. Texts are checked like announcements', so no control or invisible character can hide or reorder what is shown. At most 30 are shown at once, 200 are kept in all, and 300 images: an image is never changed or deleted, so it is used again rather than uploaded anew. The page refuses a request over 10 MiB or without its length before reading it, and allows each administrator 20 reviews with images an hour, as each waits in Redis until confirmed. Apps read no more than 256 KiB of the list, 30 ads, and 6 images of 1 MiB each, checked against their SHA-256, whatever server they use.

## 🧪 End-to-end checks

`python scripts/admin.py e2e` runs real, unbilled test jobs on the server's workers, nodes, or RunPod (`--backend`) and checks what their MIDI holds. It exits with code 1 when a check fails. See [End-to-end checks on a running server](testing.md#-end-to-end-checks-on-a-running-server).

## 📜 Audit log

```shell
python scripts/admin.py audit
```

Lists the latest admin actions (`--limit`, default 30) with their time, who acted (`--by`), the action, its target (a job or user ID), details, and the reason. The log is the `admin_actions` table of the billing database, so the billing backups include it.

The [admin web page](#-admin-web-page) logs as `web:<email>`: `web.user_view` when an account is opened, `web.user_search` when accounts are searched (without the search text), and `web.lower` when its access is lowered. `web.restore` is logged when the command line raises it again.

## 🌐 Admin web page

Optional: a page that shows what `status`, `jobs`, `user`, `billing`, `limits`, `announce`, and `audit` show, for running the server from anywhere: an overview that refreshes itself, jobs with their full errors, accounts, charts of minutes and jobs per day or month, limits, and the audit log. It runs in a service of its own, `admin`, reached through the [Cloudflare Tunnel](cloudflare-tunnel.md) on a hostname of its own, behind Cloudflare Access.

The jobs view has a mode filter next to the backend filter, a mode in every job list and detail, and the overview shows whether ensemble transcriptions are on and how many workers take them.

The charts are drawn from what the server already keeps (balance changes, and job records for `JOB_DIAGNOSTICS_RETENTION`) and from what is live now; the page collects and stores nothing of its own for them.

`ADMIN_WEB_MODE` sets what it may do, when the service starts:

* **`disabled`** (the default): the service serves no page.
* **`read-only`**: the page shows everything above. It adds only two kinds of entries to the audit log: who opened which account, and who lowered the page's access.
* **`read-write`**: the page can also cancel a job, with or without a refund; add or take away minutes, at most 600 at once; give every account minutes, at most 120 each, after typing `give <minutes> to all`, and undo such a grant from the list under **Users**; make an account a developer's, or end that; pause and resume submissions; turn video links off and on; accept a video site again; block and unblock a user; change the per-user limit; publish, replace, and end [announcements](#-announcements), with translations; and store, edit, and end [developer ads](#-developer-ads), with their images. Each change goes through the same functions as the command line, so it is checked, charged, and written to the audit log the same way. Queueing a job again and deleting an account stay on the command line: the first downloads from a video site and writes job files, which the page's service may not, and the second cannot be undone.

### Making a change from the page

Every change takes two steps. First you give a reason (required to cancel, change a balance, make or end a developer account, or block) and the page shows what will happen, from the server: for example the balance before and after. Then you confirm within two minutes. The server keeps what you reviewed under a one-time confirmation, so the browser cannot change it; the change is made once, by the same administrator, and only if nothing changed meanwhile; otherwise you review it again. Each administrator can make at most 30 changes an hour from the page; more is done on the command line.

### How it is protected

* **Two locks.** Cloudflare Access signs you in before a request reaches the server. The page then checks the token Access adds to every request: Cloudflare's signature, your team, the Access application, its lifetime, and that the address is in `ADMIN_WEB_EMAILS`. Either lock alone keeps strangers out, so a mistake in Access does not open the page, and a program on the server's internal network cannot pretend to be Cloudflare.
* **Its own credentials, one pair per mode.** The service signs in to Redis and PostgreSQL as `admin-<mode>`, and gets only that mode's passwords. `admin-read-only` may read only the keys the page shows, and every table except purchase and subscription tokens, and add rows only to the audit log and to the page's own lowerings. `admin-read-write` may also write jobs, limits, and video sites' state in Redis, and change balances and reservations, give and end account titles, record jobs, add and end announcements, and add and end developer ads and add their images in PostgreSQL; it can still not delete anything else, create accounts, touch purchases, or write the queues. Before it serves anything, the service tries changes its mode must be refused, including read-write's changes in read-only mode, and stops if one is accepted. It gets no other secret, cannot write files, and publishes no port.
* **In the browser.** The page loads nothing from elsewhere, cannot be shown inside another site, is never cached, and shows text from users only as text. It accepts a change only as JSON from its own address.
* **Opening an account** is written to the audit log first; if that fails, nothing is shown.

### Setting it up

What Cloudflare must provide, with values from your configuration:

```shell
docker compose run --rm api python -m app.config requirements
```

1. **In Cloudflare**, as `requirements` lists under **Admin web page**: a second public hostname on the tunnel, such as `admin.example.com`, sent to `http://admin:8100`, and an Access application that protects it, allowing only your addresses, with a second factor. Look up where each is set in Cloudflare's current documentation.
2. **In `.env`**, which Docker Compose reads: `COMPOSE_PROFILES=cloudflare,admin`, which starts the page's service with the tunnel, and `ADMIN_WEB_MODE=read-only`, by which Compose signs it in with its roles. **In `server.env`**, with the application's AUD tag and your team domain from Cloudflare:

   ```env
   ADMIN_WEB_HOSTNAME=admin.example.com
   ADMIN_WEB_EMAILS=["you@example.com"]
   CLOUDFLARE_ACCESS_TEAM_DOMAIN=example.cloudflareaccess.com
   CLOUDFLARE_ACCESS_AUD=<the application's AUD tag>
   ```

3. **Start it and verify.** `start` and `restart` create the page's passwords in `secrets/redis` and `secrets/admin-web`:

   ```shell
   python scripts/server.py restart 5m
   docker compose run --rm api python -m app.config check --online
   ```

   `check --online` confirms that the hostname asks for the Access sign-in instead of showing the page, that your team's keys can be read, and that the service refuses a request without Access's token.

### Lowering its access from the page

The page can lower its own access, for every administrator at once: from `read-write` to `read-only` or `disabled`, or from `read-only` to `disabled`. Use it when a device that is signed in is lost, or to close the page while you are away. It is under **Access**, and asks twice: it shows what will happen, then you type the new access name exactly, such as `read-only`, and press the button. A reason is required. A lowered page stops making changes at once, also ones already reviewed.

Nothing on the page raises the access again. A disabled page shows only who disabled it, when, and how to restore it.

The lowered access is kept in the billing database, so it survives a crash, a power cut, and a restart of the machine: Docker then starts the page by itself, still lowered. `python scripts/server.py restart` keeps it too, so an update never raises it. Starting the server yourself does raise it:

| Start | The page's access |
| --- | --- |
| Docker by itself, `docker compose up -d`, `server.py restart` | stays lowered |
| `python scripts/server.py start` | back to `ADMIN_WEB_MODE`, with an entry in the audit log |
| `python scripts/server.py start --keep-admin-access` | stays lowered; use it in your own scripts, such as cron |

If the access cannot be read or raised, it stays lowered. Replacing the database with a backup from before the lowering (`server.py restore`) loses it, so lower the access again after that. Without a start, raise it on the server:

```shell
python scripts/admin.py web
python scripts/admin.py web restore --reason "found the phone"
```

`web` shows the mode in effect and every lowering; `restore` asks first and removes them, and the page has its configured access again from its next request. `status` shows the page's mode too.

To turn the page off at once on the server, stop the service with `docker compose stop admin`; set `ADMIN_WEB_MODE=disabled` and remove `admin` from `COMPOSE_PROFILES` to keep it off.

## 🧩 Using the commands from code

Each command is a data function in `app/admin/` that returns plain data, with the command line printing it. Another tool, such as an admin web page, calls the same functions, so it behaves exactly like the commands, including the audit log:

* Reading: `status.collect()`, `jobs.list_jobs()`, `jobs.job_details()`, `users.account()`, `users.find()`, `report.billing_report()`, `limits.current()`, `announce.listing()`, `ads.listing()`, and `audit.entries()`.
* Changing: `jobs.cancel()`, `jobs.requeue()`, `users.credit()`, `users.delete()`, the functions in `limits`, `announce.add()` and `announce.end()`, with `announce.build()` to check an announcement first, and `ads.add()`, `ads.show()`, and `ads.end()`, with `ads.build()`. Each takes the actor and a reason for the audit log. The reason is required by `jobs.cancel()`, `jobs.requeue()`, `users.credit()`, `users.delete()`, and `limits.block()`, and refused if it contains an email address.
* Confirming: `jobs.cancel_plan()`, `jobs.requeue_plan()`, `users.credit_plan()`, `users.delete_plan()`, `announce.add_plan()`, `announce.end_plan()`, `ads.add_plan()`, `ads.show_plan()`, and `ads.end_plan()` return what the matching change would do and change nothing. Show it before asking.

A function that cannot do what was asked raises `AdminError` (in `app.admin.common`) with a message for the operator. Durations are in seconds. The functions need the billing database and Redis, so they run in the API container.

## 🗄️ What is recorded

Three tables of the billing database support these commands:

* **`minute_ledger`**: every change to a balance, with its kind (purchase, free grant, use, expired monthly minutes, voided purchase, change by hand), its pool (`paid` or `monthly`; each pool adds up to that balance), its origin (`sold`, `test`, or `promo`, set on purchase, subscription, and voided entries), the minutes, the time, and a note: the order ID, the job ID, or the reason given.
* **`admin_actions`**: the audit log.
* **`announcements`**: the [announcements](#-announcements), ended ones included, with who added each and when.
* **`developer_ads`** and **`developer_ad_images`**: the [developer ads](#-developer-ads), ended ones included, and their images, by the SHA-256 of their bytes.

When an account is deleted, its ledger entries are kept without the user, so totals stay right, like its purchases. Audit entries about it, including the deletion, name it by a hash of its ID instead of the ID. Reasons are kept as written, so do not put an email address in one.
