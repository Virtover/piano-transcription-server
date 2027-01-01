# 📡 API guide

The API base URL is `http://localhost:8000`. FastAPI's generated reference is available at `/docs`.

If the server has a [password](setup.md#-password-protection), add it to every request except `/health` and `/ready`, for example `-Headers @{ 'X-Server-Password' = $password }` in PowerShell or `-H "X-Server-Password: $PASSWORD"` with curl. HTTP Basic auth with any user name works too. Without it, requests get `401` with `{"detail": "Server password required"}` and a `WWW-Authenticate: Basic` header. When billing is enabled, send both this header and the Google `Authorization` header.

## 🎹 Transcriptions

Create a job with an HTTP(S) video URL:

**Windows (PowerShell)**

```powershell
$job = Invoke-RestMethod `
  -Method Post `
  -Uri http://localhost:8000/api/transcriptions `
  -ContentType 'application/json' `
  -Body '{"source_url":"https://example.com/video"}'
```

**macOS and Linux**

```bash
curl -X POST http://localhost:8000/api/transcriptions \
  -H 'Content-Type: application/json' \
  -d '{"source_url":"https://example.com/video"}'
```

The endpoint returns `202 Accepted`, a `job_id`, and `queued` status. The job's title and metadata are available from the start, read when the link is checked. PowerShell keeps the response in `$job`, which the examples below use. With curl, keep the ID for them: `JOB_ID=<job_id from the response>`.

### 🎻 Ensemble transcriptions

With [ensemble transcriptions](architecture.md#-ensemble-transcriptions) on (the default; `WORKER_ENSEMBLE=false` turns them off), a job can transcribe every instrument of any recording into its own MIDI track, named after the instrument, plus a drum track on channel 10, instead of transcribing a piano recording. Add `mode` to the request:

```shell
curl -X POST http://localhost:8000/api/transcriptions   -H 'Content-Type: application/json'   -d '{"source_url":"https://example.com/video","mode":"ensemble"}'
```

* `mode` is `piano` (the default, Transkun, for a recording of a piano) or `ensemble`. The older words still work: `transcription` is a piano job, and `arrangement` is now an ensemble job.
* `style`, which piano arrangements once had, is accepted and ignored. The status response's `style` is always `null`.
* An upload takes `mode` as a query parameter: `POST /api/transcriptions/upload?filename=Song.mp3&mode=ensemble`.
* The status response's `mode` answers in the word the submission used.
* Every job has up to six MIDI files, its variants: `raw`, the transcription itself (a piano job's Transkun result, an ensemble job's multi-track file with one track per instrument), and five [piano versions](architecture.md#-piano-levels) for two hands made from it, `full` (every pitched note), `advanced`, `intermediate`, `easy`, and `beginner` (the tune one note at a time over single bass notes). All keep the recording's tempo map and timing. A level is kept only when it has notes and differs from the next harder level kept: a lone melody gives the same notes at every level, so only `full` and `raw`; drums alone give no level, only `raw`. A piano job's `full`, `advanced`, and `intermediate` keep the pianist's own sustain pedal. Download one with `GET /api/transcriptions/{job_id}/midi?variant=<name>`; it downloads as `<mode>-<variant>.mid`, such as `ensemble-easy.mid`, `piano-full.mid`, or `arrangement-full.mid`, except a piano job's raw result, which keeps its name: `piano.mid`, or `transcription.mid` for the old word.
* Without `variant`, an ensemble job's download is `full`, a playable piano part, which apps released before ensemble jobs expect from mode `arrangement`; when `full` does not exist it is `raw`. A piano job's is always `raw`, its own result, as before.
* The status response's `variants` lists the variants a completed job has, in the order `full`, `advanced`, `intermediate`, `easy`, `beginner`, `raw`; `raw` is always there and last, and the list is empty until the job completes. It is `["raw"]` for a job completed before the piano versions existed or whose versions could not be made: a failure to make them never fails the job. For a job outsourced to a RunPod endpoint that does not make them, they appear shortly after the job completes, so an app that wants a level and sees only `raw` can poll the status for a minute more, on a server whose `GET /api/server-info` has `piano_levels: true` (older servers make none for piano jobs; old apps ignore the field).
* A variant the job does not have answers `404` with `error_code` `variant_unavailable`, for example `variant=easy` for a job whose easy version equals a harder one; a name that is no variant at all answers FastAPI's `422`.
* An ensemble job costs the same minutes as a piano job of that length, and its minutes are given back when it fails.
* The MIDI has one track per instrument, the largest first. Drums come last, on channel 10, and only for sources recorded at 40 kHz or more. Track names are approximate, and which notes land in which track can change with small changes in the recording.
* `GET /api/server-info` has `ensemble`: `true` when ensemble jobs are on, so an app can offer the option. `409` with `error_code` `arrangement_unavailable` means they are off on this server. `503` with the same code means live workers of this server exist, none takes ensemble jobs, and outsourcing is off; try again later. With no live worker at all the job is queued, as a piano job is.
* Apps from before ensemble jobs read `arrangement` in the server info to offer piano covers. It is now always `false`, so they stop offering them: an ensemble result with drums is not what they display. They keep working for piano jobs. The error code keeps its old name for the same reason.

### 🎬 Only a part of a video or file

Add `start_seconds`, `end_seconds`, or both, to transcribe only that part:

```shell
curl -X POST http://localhost:8000/api/transcriptions   -H 'Content-Type: application/json'   -d '{"source_url":"https://example.com/video","start_seconds":30,"end_seconds":95.5}'
```

* Both are seconds from the start of the video or file. Leave out `start_seconds` to start at the beginning, or `end_seconds` to go to the end.
* The part must lie within the audio and be at least 1 second long. The server checks it against the length it measured. An end up to 2 seconds past that length means "to the end", because a device reads a file's length a little differently. A part outside the audio is refused with `422` and `error_code` `invalid_clip`, and nothing is held or charged.
* The job is charged for the part's length only, and only the part is transcribed. The MIDI starts at the part's start, at 0 seconds.
* The video length limit (`MAX_VIDEO_LENGTH_MINUTES`) still applies to the whole video or file, which is downloaded or uploaded in full.
* An upload takes the same two as query parameters: `POST /api/transcriptions/upload?filename=Song.mp3&start_seconds=30&end_seconds=95.5`.
* The status response has `start_seconds` and `end_seconds` for a job of a part; `end_seconds` is `null` for "to the end". Both are `null` for a whole video.
* `GET /api/billing/cost` takes the same two: its `cost_minutes` is then the part's cost, `clip_seconds` its length, and `duration_seconds` stays the whole video's or file's length.
* `GET /api/server-info` has `trimming`: `true`. Older servers ignore both fields and transcribe the whole video, so send them only when `trimming` is `true`.

### 📁 Uploading a file

Send an audio or video file as the raw request body, and its original name as `filename`:

**Windows (PowerShell)**

```powershell
$job = Invoke-RestMethod `
  -Method Post `
  -Uri "http://localhost:8000/api/transcriptions/upload?filename=Nocturne.mp3" `
  -ContentType 'application/octet-stream' `
  -InFile .\Nocturne.mp3
```

**macOS and Linux**

```bash
curl -X POST "http://localhost:8000/api/transcriptions/upload?filename=Nocturne.mp3" \
  -H "Content-Type: application/octet-stream" \
  --data-binary @Nocturne.mp3
```

The body is the file itself, not a multipart form. This lets the server stop reading as soon as the size limit is exceeded. When billing is enabled, add the `Authorization` header as for other requests.

* Accepted formats: MP3, WAV, FLAC, Ogg/Opus, AAC, M4A, AIFF, WMA, MP4, MOV, MKV, and WebM. Video files are fine; only their audio is used. The server checks the content, not the file name.
* `filename` is only used as the title (without the extension). It never decides where the file is stored.
* The size limit is `MAX_UPLOAD_SIZE_MB` (default 200 MB), and the length limit is `MAX_VIDEO_LENGTH_MINUTES` (default 120 minutes), the same as for links. Either setting can be `unlimited`. `GET /api/server-info` returns both; an unlimited limit is returned as `null`.
* The length is measured by decoding the audio, not read from the file's header, which can be wrong. The job is charged for the measured length, and only that much is transcribed.
* The response is the same as for a link, and the job is polled, cancelled, and downloaded the same way. Its metadata contains only the title and duration.
* The uploaded file is deleted when the job completes, fails, or is cancelled. It is kept until then so the job can be retried on another backend.

Upload errors:

| Status | Meaning |
| --- | --- |
| `413` | The file exceeds the size limit or the maximum length. |
| `422` | The file is empty, is not a supported audio or video file, has no audio, or `filename` is missing. |
| `402` | Not enough transcription minutes (billing enabled). A balance below one minute is refused before the file is read. |
| `429` | Too many transcriptions in progress; see [Limits](#-limits). |
| `403`, `503` | Submissions are stopped by an administrator; see [Limits](#-limits). |

To show the cost before uploading, read the duration on the device and call `GET /api/billing/cost?duration_seconds=...`.

### 🔂 Retrying a submission safely

When the connection drops after a submission was sent, the client cannot tell whether the server queued it. A plain retry would queue, and charge, a second job, and the first one could not be found: there is no endpoint that lists a user's jobs.

To avoid that, send an `Idempotency-Key` header with both submission endpoints: a random ID, such as a UUID, created once per submission and sent again unchanged with every retry of it. Store it until a response arrives, so a retry after the app restarts uses it too. A new submission, even of the same video, needs a new key.

| A request with a key the server has seen | Answer |
| --- | --- |
| The first request queued the job | `202` with the same `job_id` and the job's current `status`. Nothing is queued or charged again, even while new submissions are paused. |
| The first request is still checking the link or receiving the file | `409` with `Retry-After: 5`. Retry with the same key. |
| The first request failed before queuing, for example with `402` or `503` | Handled as a new submission. |
| The job finished and has expired (`RESULT_RETENTION`) | `409`: the submission was already processed. |

A retried upload is answered before its body is read, so the file is not stored twice. Keys are per user, 1 to 200 printable characters; others are refused with `422`. Without the header, every request is a new job.

### 🔄 Following a job

Poll the job:

**Windows (PowerShell)**

```powershell
Invoke-RestMethod "http://localhost:8000/api/transcriptions/$($job.job_id)"
```

**macOS and Linux**

```bash
curl "http://localhost:8000/api/transcriptions/$JOB_ID"
```

Possible statuses are `queued`, `processing`, `completed`, `failed`, and `cancelled`. The response includes progress from `0` to `1`, source metadata when available, an error on failure, and the current `minutes` balance when billing is enabled. The `error` is written for users, for example `The video could not be downloaded: Video unavailable. This video is private`; the full technical error is only in the server's logs and [job diagnostics](architecture.md#-job-diagnostics). `mode` is `piano` or `ensemble`, in the word the submission used (`transcription` and `arrangement` are the older words), and `style` is always `null`. `backend` is `local` or `remote` and says where the model runs; it can change once if a remote job falls back to the local queue. Progress never goes backwards when that happens. `maintenance` announces a planned restart or shutdown; see [Planned restarts and shutdowns](#-planned-restarts-and-shutdowns). A failed job also has an `error_code`, for the app to act on; see [Error codes](#-error-codes). `lyrics` is `true` once a completed job has [lyrics](#-lyrics).

Cancel a queued or processing job:

**Windows (PowerShell)**

```powershell
Invoke-RestMethod -Method Delete -Uri "http://localhost:8000/api/transcriptions/$($job.job_id)"
```

**macOS and Linux**

```bash
curl -X DELETE "http://localhost:8000/api/transcriptions/$JOB_ID"
```

After the status is `completed`, download the MIDI:

**Windows (PowerShell)**

```powershell
Invoke-WebRequest -Uri "http://localhost:8000/api/transcriptions/$($job.job_id)/midi" -OutFile transcription.mid
```

**macOS and Linux**

```bash
curl -L -o transcription.mid "http://localhost:8000/api/transcriptions/$JOB_ID/midi"
```

The MIDI can contain piano notes, velocities, onset and offset information, sustain-pedal events (`CC64`), and other detected MIDI control events. The download returns `409` while processing, `404` for an unknown or missing result (with `error_code` `variant_unavailable` for a [variant](#-ensemble-transcriptions) the job does not have), and `500` for invalid stored result metadata. Add `?variant=` to choose one of an ensemble job's files; every variant is sent the same way as the result.

With `JOB_STORAGE=s3` (see [Job storage](architecture.md#job-storage)), it answers `307 Temporary Redirect` instead, to a signed link to the file in object storage, valid for 5 minutes. Clients must follow the redirect without the `Authorization` header and without the server password: the link carries its own signature, and storage refuses a request with a second one. Most HTTP clients drop those headers when a redirect leads to another host; `curl -L` does. Ask the API again for a new link rather than keeping one.

### 🎤 Lyrics

A video link's job gets the video's lyrics from its captions, when it has any (`WORKER_LYRICS`, on by default; `GET /api/server-info` has `lyrics: true` then). Once the job is completed with them, its status has `lyrics: true`, and `GET /api/transcriptions/{job_id}/lyrics` answers them, for the job's owner only:

```json
{"source": "captions", "automatic": false, "language": "pl",
 "lines": [{"start": 12.48, "end": 15.2, "text": "First line of the song"}]}
```

* The track is in the language sung: the video's own, else the one the site's automatic captions recognised. The uploader's track in it comes first, else the site's automatic captions, with `automatic: true` (less exact: words misheard, lines split anywhere). An uploader's track in another language is a translation, not the words sung, so it is never taken while the language sung is known, and with it unknown only when it is the uploader's only track. `language` is the track's code, such as `pl` or `en-US`.
* `lines` are in order of `start`; times are in seconds from the start of the job's part, as the MIDI's are, so a [part](#-only-a-part-of-a-video-or-file) gets only its own lines, cut at its ends. Markup, `[Music]`-style notes, music symbols, and speaker marks are removed; automatic captions' repeated (rolling) lines are kept once, from their first showing to their last.
* Limits: a caption file of at most 4 MB is read, and at most 3,000 lines of at most 200 characters are kept.
* `404` with `error_code` `lyrics_unavailable` for a job without lyrics: an upload, a video without captions, captions with no words, or captions that could not be downloaded (which never fails or delays the job). `404` also for a job that is not the user's, `409` while the job is not completed.
* The captions come with the audio, in the same yt-dlp run, which asks the site for nothing else: one more request, for the caption file, within the same download place, pacing, and breaker as the audio. A rate limit on it counts as one on the download; while a site is [recovering from a refusal](#-when-a-video-site-refuses-the-server), downloads ask for the audio only.
* Captions are the uploader's (or the site's) text. The server keeps them only with the job's result and serves them only to the job's owner, as the MIDI; they are deleted with the job.

## 🎼 Sheet music

`POST /api/sheet-music` makes sheet music of any MIDI file, such as a downloaded result or a recording the app made: send the file as the raw request body, as for an upload. Nothing is stored or charged. When billing is enabled, add the `Authorization` header as for other requests.

**Windows (PowerShell)**

```powershell
Invoke-WebRequest -Method Post `
  -Uri "http://localhost:8000/api/sheet-music?format=musicxml&title=Nocturne" `
  -ContentType 'audio/midi' -InFile .\transcription.mid -OutFile Nocturne.musicxml
```

**macOS and Linux**

```bash
curl -X POST "http://localhost:8000/api/sheet-music?format=musicxml&title=Nocturne" \
  -H "Content-Type: audio/midi" --data-binary @transcription.mid -o Nocturne.musicxml
```

* `format=json` (the default) answers the score for an app to draw; `format=musicxml` a MusicXML 4.0 file for notation programs. `title`, up to 200 characters, is written on the score.
* Bars come from the file's time signatures (4/4 before the first), and beats from its ticks: a result's [tempo map](architecture.md#-tempo-map) puts each beat of the recording on a quarter note. Notes are on a sixteenth-note grid, in two staves split at middle C. In each staff, notes that start together form a chord held until the staff's next chord at most. The key is the file's key signature, or else found from the notes.
* In the JSON, `measures` have their `start` and `length` in grid steps (`divisions` per quarter note, 4), their time in `seconds`, and `time` where the meter changes. Each of the `events` is a chord or a rest (`rest: true`) on `staff` 1 (treble) or 2 (bass), in `measure`, with its `type` (`whole` to `16th`), `dots`, `seconds`, and `tie_start` / `tie_stop`. A chord's `notes` have their `pitch`, spelling (`step`, `alter`, `octave`), the `accidental` to write, if any, and `onset`, the time in seconds the note was played, to match the falling notes. `whole_measure` marks a whole-bar rest. `version` is 1; a client that finds a higher one should ask the user to update.
* `revisions`, also in `GET /api/server-info` as `sheet_music_revisions`, says how new the way the server makes them is: `score` for the sheet music and `chart` for the chord chart, each raised when the same MIDI file gets a different one. An app that keeps sheet music compares them to offer its user the new one; an answer without `revisions` counts as 1 for both. Servers without `sheet_music_revisions` make no promise either way.
* To make a song's chart again with its lyrics, long after its job is gone, send JSON (`Content-Type: application/json`) instead of the raw file: `{"midi": "<the file in base64>", "lyrics": [[start, end, "text"], ...]}`, times in seconds, up to 3,000 lines of 200 characters. The chart is then the one the job's own request gives, its `line_lyrics` the indices into the lines sent; a line whose `start` is no time keeps its place and is left out. The same limits, sign-in, and errors apply, `413` past 2.5 MB in all. Nothing sent is kept. Servers without `sheet_music_revisions` refuse JSON.
* Answers over 1 KB are gzip-compressed for clients that send `Accept-Encoding: gzip`.
* The JSON also has `chart`, the song's chord chart, made in the same request from the same notes (`app/chords.py`); MusicXML has its chords as chord symbols over the upper staff.
  * `key`: `tonic` (spelled, such as `F#`), `pc` (its pitch class, 0 for C), `mode`, and `fifths`; with `relative`, the same for the relative major or minor when the notes fit both about as well (a chart then names both, "F major / D minor").
  * `metered`: whether the file's bars follow the music. A result with a tempo map has bars on the recording's downbeats, so a tempo that drifts keeps its chords in the right bars; so has a file whose notes follow its own beats, such as a notation program's. A result whose beats were too unclear for a tempo map stays at a fixed 120 BPM and is not metered: its `tempo` and `meter` are `null`, and its chords are written in `lines` instead of bars: `[first change, end change]` index pairs into `changes`, a few chords each, a pattern that repeats on a line of its own ("D F#m7 G A"), as a chord sheet writes them.
  * `tempo`: `bpm`, the median beat's, `min` and `max`, the 10th and 90th percentiles of its beats, and `steady`, when those are within 8%; `null` when not metered. `meter`: the most common time signature, as `[4, 4]`.
  * `chords`: each chord once, with `root` and `root_pc`, `quality` (`""`, `m`, `7`, `maj7`, `m7`, `sus4`, `sus2`, `dim`, `add9`, `madd9`), `simple` (the quality for a beginner's chart: `""`, `m`, or `7`), and `bass` and `bass_pc` when the chord's bass is another of its notes (`D/F#`). Roots are spelled in the key, or in a section's own `key`.
  * `changes`: where the chord changes, in order, each with its `measure`, `start` in grid steps, `seconds`, and `chord`, an index into `chords`, or `null` for no chord. A chord can be a single beat ("D . . F#m7") where a new bass is struck with it; a short silence (under two bars) keeps the chord before it. Chords are heard with the sustain pedal (a note sounds until the pedal is up), while the score's notes are as played.
  * Lines with lyrics: the sheet music of a job that has [lyrics](#-lyrics) (`GET /api/transcriptions/{id}/sheet-music`, JSON) has `lines` that follow the lyric lines, metered or not, and `line_lyrics`, one entry per line: the indices into the lyrics' `lines` that start on it (`[]` for a line without words; several when a lyric line starts within two bars, or eight beats without bars, of the one before, since captions split lines anywhere: the app joins their text). Metered, `lines` are `[first bar, end bar]` index pairs into `measures` (end excluded): a line starts at the bar nearest its lyric line's start, so a pickup sung just before the bar belongs to it, and at every section; a line without words longer than eight bars is cut in lines of four. Not metered, they are the `[first change, end change]` pairs above, starting at the lyric lines instead of the patterns: a lyric line that starts within a long chord splits it into two `changes` of the same chord, the line starting with the second, as a chord sheet writes the chord again on a new line (`sections` count the changes as given). Lines cover the chart from its first bar or change to its last, in order. The app prints each line's lyric text before its chords ("Stojąc w Twej obecności | D . . F#m7 |"). `POST /api/sheet-music` with the raw file has no lyrics: its metered charts have no `lines`, and the others their patterns. MusicXML is the same either way. Lyrics that cannot be read only leave the lines out.
  * `section_unit`: `bars`, or `changes` when not metered. `sections`: the song in sections, each with `start` and `end` (indices of bars, or of `changes`, end excluded), `name`, a guess (`intro`, `verse`, `pre_chorus`, `chorus`, `bridge`, `interlude`, `outro`, or `section`) for the app to show in its own language and let the user correct, `number` (0 for a name that comes once), `group` (sections with the same chords share it), `times` when the same chords are played several times back to back (shown as "Bridge ×2", one section), `repeat_of` (the index of the first section of its group, for a chart that writes a repeat by its name only), and `key` when the section is clearly in another key. Not metered, every section is named `section`: without bars, guessed names mislead. With a job's [lyrics](#-lyrics) (metered only), sections follow the words: each starts with a sung line, the lines whose words come back after other words or an instrumental gap are the `chorus`, new words a `verse`, and after the second chorus, words repeated only back to back or new words on chords no verse had the `bridge`; bars without words are the `intro`, `outro`, or an `interlude`; a chorus or bridge sung twice in a row is one section with `times`. When no words come back, the chords decide where sections start and the words where they are sung. Without lyrics, the chords alone decide, as for `POST /api/sheet-music`: they place the `intro`, `outro`, and `interlude`s, and the parts between are named `section`, numbered by their music (the same `number` for the same chords, 0 when all are alike), since a verse and a chorus often have the same chords. From chords, neighbouring parts that seem of one kind are one section (a verse whose phrases differ is one section), and a part shorter than a phrase joins its neighbour.
* Limits: 384 KB of MIDI, 20,000 notes, and 3,000 bars, refused with `413` or `422` and `error_code` `sheet_music_failed`. Send one difficulty level's MIDI, not a file holding several. Each API process makes two at a time, in child processes; more get `503` with `Retry-After: 5`.
* Add `background=true` for sheet music made ahead of need, such as an app making it for every level of every song it keeps. Those have a budget of their own, 30 in 10 minutes, and each API process makes one at a time, so sheet music a user opens now always has room; a busy server answers them `503` with `Retry-After: 30`. Make them one after another, and wait for `Retry-After`.
* Each user gets one at a time and 60 in 10 minutes. Past that: `429` with `Retry-After` and `error_code` `sheet_music_busy` (one is under way) or `sheet_music_limit`. A request refused with `503` or `429` is not counted.
* `GET /api/server-info` has `sheet_music`: `true`. Older servers answer `404`.

`GET /api/transcriptions/{job_id}/sheet-music` makes the sheet music of a finished job's own MIDI file, for its owner, from the file the server keeps. It takes `variant` as `/midi` does (by default the job's default download) and `format` as above, and answers in the same way. The app fetches every level of a new song this way as it downloads it.

* It is outside the user's limits above: it counts against the job instead, 48 in a day (every level in both formats, a few times over). Past that: `429` with `Retry-After` and `error_code` `sheet_music_limit`.
* It is made on the slots of background requests, so sheet music opened now always has one. When those are taken: `503` with `Retry-After: 30`, not counted.
* `404` for a job that is not the user's or a level it does not have (`error_code` `variant_unavailable`), `409` while the job is not completed, `422` for a level larger than 384 KB.

## 🚦 Limits

The server limits how many transcriptions are in progress at once: uploading, being checked, queued, or running. When a limit is reached, new submissions get `429 Too Many Requests` with `Retry-After: 60` and a `detail` message for the user:

* `MAX_ACTIVE_JOBS` (default 50): all users together.
* `MAX_ACTIVE_JOBS_PER_USER` (default 5): one signed-in user, when billing is enabled.

A transcription stops counting when it completes, fails, or is cancelled.

An administrator can also stop submissions for a while, without a restart (see [Administration](administration.md#-limits)). Show the `detail` to the user:

* `503` for every new transcription while submissions are paused, and for links and their cost while links are turned off; uploads are still accepted then. `Retry-After` is sent when the end is known.
* `403` for a blocked account, on new transcriptions and link costs. Its jobs, balance, and account deletion still work.

Checking a link's length runs a video download tool. Only a few checks run at once, and checks of links to the same site start at least `VIDEO_SITE_INTERVAL` (default 3 seconds) apart. When no check can start within 10 seconds, or 16 are already checking or waiting in one API replica, `POST /api/transcriptions` and `GET /api/billing/cost?source_url=...` answer `503` with `Retry-After` and the error code `source_busy`. A check is reused for 5 minutes, so submitting a link right after asking its cost does not run it again. Requests for a link that is being checked wait for that check. A video the site says cannot be read is answered from memory for a minute, and a link whose site timed out for 30 seconds. A user who sent `MAX_FAILED_VIDEO_CHECKS` different links that could not be read within `FAILED_VIDEO_CHECK_WINDOW` (default 10 within 5 minutes) gets `429` with `Retry-After` and the error code `too_many_failed_links` for new links until the oldest failure is old enough; sending one link again never counts twice.

### 🛑 When a video site refuses the server

A video site that receives too many requests from one address rate-limits it, asks it to prove it is not a bot, or blocks it. Asking again makes this worse, so the server stops asking:

* The first such answer, to the API or a worker, turns links to that site off for every user for `VIDEO_SITE_COOLDOWN` (default 30 minutes). Each further incident in a row doubles the time, up to `VIDEO_SITE_MAX_COOLDOWN` (default 1 day). Links to other sites are not affected. YouTube's links, including `youtu.be`, count as one site.
* With a [YouTube account](configuration.md#youtube-account), a link YouTube refuses is first read once more with the account. Its links are turned off only if YouTube refuses that too.
* A site that times out 3 times within 5 minutes is not asked for `VIDEO_SITE_TIMEOUT_COOLDOWN` (default 2 minutes), doubling while it keeps timing out, up to `VIDEO_SITE_COOLDOWN`. One timeout answers only that request, with `Retry-After: 30`.
* Meanwhile, links to the site and their cost are refused with `503`, `Retry-After` with the time left, and the error code `source_temporarily_unavailable`. Link jobs already queued fail with the same code without contacting the site, and their minutes are given back. Uploads work as usual.
* When the time is up, links are read one at a time until one succeeds, so the users who waited do not reach the site all at once.
* At most `VIDEO_SITE_MAX_DOWNLOADS` (default 2) downloads from one site run at once; further jobs wait in the queue for a place.
* Failed jobs are never retried on their own. An administrator sees the state in `status`, and can end it early with `limits sites reset`; see [Administration](administration.md#-limits).

In the app, offer an upload when you get `source_temporarily_unavailable`, and do not retry the link before `Retry-After`.

## 🔁 Planned restarts and shutdowns

Before a planned restart or shutdown, the server announces it. The notice appears in three places, so a client sees it whatever it is doing:

* `GET /api/server-info` and every job status response have a `maintenance` field: `null`, or

  ```json
  {"action": "restart", "at": 1792668429, "seconds_remaining": 287,
   "message": "Server restart in 5 m", "reason": "Update", "back_at": null}
  ```

* Every response has the headers `X-Server-Maintenance: restart` (or `shutdown`) and `X-Server-Maintenance-At: <unix time>` while one is pending.

| Field | Meaning |
| --- | --- |
| `action` | `restart`: the server is back within a few minutes. `shutdown`: it goes offline. |
| `at` | When it happens, as a Unix timestamp in seconds. |
| `seconds_remaining` | Seconds until `at`, when the response was made. |
| `message` | Ready-made English text, such as `Server restart in 5 m` or `Server shutting down in 30 s`: minutes rounded, or seconds under a minute. |
| `reason` | Optional text from the operator, or `null`. |
| `back_at` | Shutdowns only: when the server is expected back, as a Unix timestamp, or `null` if unknown. |

While a restart or shutdown is pending, a new transcription is refused with `503` if it would not finish before it, and always in the last minute. Nothing is reserved or charged. The body looks like:

```json
{"detail": {"message": "Server restart in 1 m; new transcriptions are paused until it is back",
            "maintenance": {"action": "restart", "at": 1792668429, "seconds_remaining": 58}}}
```

The `maintenance` object in the body is complete; it is shortened here. The response has a `Retry-After` header with the seconds until the server should accept jobs again: after a restart, or at `back_at` for a shutdown. A shutdown without `back_at` has no `Retry-After`.

During a restart, requests fail to connect, and right after it the API answers `503` with `Retry-After: 10` until it has finished starting.

Jobs survive both: running jobs get time to finish first, and queued jobs stay queued, keeping their `job_id`. After a restart they continue within minutes; after a shutdown, when the server starts again. Only a job still running when the grace period ends fails, with its minutes refunded.

**Recommended client behavior:**

* Show a banner while `maintenance` is not `null`, counting down from `at` locally rather than from `seconds_remaining`, so the countdown stays exact between polls. Build the text in the user's language from `action`, `at`, and `back_at` instead of showing `message`.
* Before submitting a long recording, warn the user if a restart or shutdown is close.
* After a restart: on `503` or a connection error, wait for `Retry-After` (or a few seconds) and retry instead of showing an error, and keep polling jobs: their `job_id` stays valid.
* After a shutdown: show the server as offline, with `back_at` if known, and check again from time to time instead of retrying quickly.

## 📣 Announcements

Messages from the administrator to the apps, for example how to keep using the app if it is no longer in its store. An app asks for them at launch and when it comes back to the foreground:

```shell
curl "https://<server>/api/announcements?platform=android&app_version=41&lang=pl"
```

```json
{"announcements": [
  {"id": "play-takedown", "severity": "critical", "language": "pl",
   "title": "Zaktualizuj aplikację inaczej",
   "body": "Aplikacji nie ma już w Google Play. Zobacz instrukcję (https://example.com/update).",
   "blocks": [
     {"type": "paragraph", "spans": [
       {"text": "Aplikacji nie ma już w ", "bold": false, "italic": false, "link": null},
       {"text": "Google Play", "bold": true, "italic": false, "link": null},
       {"text": ". Zobacz ", "bold": false, "italic": false, "link": null},
       {"text": "instrukcję", "bold": false, "italic": false, "link": "https://example.com/update"},
       {"text": ".", "bold": false, "italic": false, "link": null}]}],
   "link": {"url": "https://example.com/update", "label": "Jak zaktualizować"},
   "dismissible": false, "starts_at": 1794000000, "ends_at": null}
]}
```

| Parameter | Meaning |
| --- | --- |
| `platform` | The app's platform, such as `android` or `ios`. |
| `app_version` | The app's version code, a whole number, such as Android's `versionCode`. |
| `lang` | The user's language, such as `pl` or `pt-BR`. Each text falls back to its base language (`pt`), then to English; `language` says which one was given. |
| `billing` | How this build sells minutes and plans: `google_play` or `stripe`. Left out, `google_play`. |
| `updates` | Where this build gets its updates: `google_play` or `github`. Left out, `google_play`. |

All are optional, but an app should send all of them: an announcement for some platforms or versions is given only to apps that say theirs. An app that leaves out `billing` or `updates` is taken for a Google Play build, as every app released before them was; any other value is refused with `422`. No sign-in is needed, so a signed-out app gets them too; a [server password](setup.md#-password-protection), when set, is needed as for every request.

| Field | Meaning |
| --- | --- |
| `id` | Stays the same for the announcement's life. Remember dismissed IDs on the device. |
| `severity` | `info`, `warning`, or `critical`. The list comes most severe first, then newest. |
| `title` | Plain text. |
| `blocks` | The formatted text, to lay out with the platform's own text views; see below. |
| `body` | The same text without formatting, for an app that shows only text: paragraphs separated by a blank line, list items with `•` or their number, and each link's address in brackets after its text. |
| `link` | `null`, or an `https` `url` to open in the browser and a `label`, which may be `null`: then show your own, such as "Open". |
| `dismissible` | Whether the user may hide it. `false` by default for `critical` ones. |
| `starts_at`, `ends_at` | Unix timestamps; `ends_at` is `null` until it is ended. Only announcements active now are listed. |

At most 10 are listed. A change reaches the apps within about 15 seconds.

`blocks` is a list of:

* `{"type": "paragraph", "spans": [...]}`: a paragraph. Its spans' text may contain line breaks (`\n`), to keep.
* `{"type": "heading", "level": 1 or 2, "spans": [...]}`: a heading; 1 is the larger.
* `{"type": "list", "ordered": true or false, "start": 1, "items": [[...], ...]}`: a bulleted list, or a numbered one starting at `start`; each item is a list of spans.

A span is `{"text", "bold", "italic", "link"}`: its text, whether it is bold or italic, and `null` or the `https` address it links to. Show `text` as text only, never as HTML or Markdown, and ignore a block type you do not know, so that a later one does not break your app. The server parses and checks the text, so apps need no parser.

`503` with `Retry-After` means the server cannot read the announcements at the moment; it is never an empty list in that case. An older server without announcements answers `404`.

**Recommended client behavior:**

* Show `critical` ones before anything else: as a screen that cannot be closed when `dismissible` is `false`. Show `warning` ones as a banner, and `info` ones as a note.
* Keep the last list you received, and on `503`, a connection error, or `404`, keep showing it instead of clearing it: an announcement may be what tells the user how to keep using the app.
* Hide an announcement the user dismissed by its `id`, and drop dismissed IDs that are no longer listed.
* Open `link`, and links in `blocks`, only in the browser, never inside the app, and only if they start with `https://`.
* Support this before you need it: an app that is no longer in its store cannot be updated to start reading announcements.

## 🏷️ Error codes

A failed job has an `error_code` next to its `error`. Refusals of a link, and `402`, carry one in `detail`, as `{"message": "...", "error_code": "..."}`. Act on the code rather than the message, which can change. The status alone does not tell these apart: `402` and `429` are also this server's own limits, while a video site's rate limit is `source_temporarily_unavailable`.

| `error_code` | Answer | Meaning | In the app |
| --- | --- | --- | --- |
| `source_temporarily_unavailable` | `503` with `Retry-After`, or a failed job | A video site refused this server, or did not answer in time; see [When a video site refuses the server](#-when-a-video-site-refuses-the-server). | Offer an upload. Do not retry the link before `Retry-After`. |
| `source_busy` | `503` with `Retry-After`, or rarely a failed job | Too many links are being checked or downloaded. | Retry once after `Retry-After`. |
| `source_video_unavailable` | `422`, or a failed job | The video is private, removed, restricted, not available in the server's country, or not out yet. | Ask the user to check the link, or upload the file. |
| `source_unsupported` | `422` | The link is not one the server can read: a site it does not accept, or an address it must not open. | Ask for an upload. |
| `source_failed` | `422`, or a failed job | The video could not be read for another reason. | Show the message; offer an upload. |
| `too_many_failed_links` | `429` with `Retry-After` | Many different links this user sent lately could not be read (`MAX_FAILED_VIDEO_CHECKS`); new links wait. Links checked already and uploads still work. | Show the message; offer an upload. Do not retry the link before `Retry-After`. |
| `insufficient_minutes` | `402` | Not enough minutes; `required_minutes` says how many the job needs. | Offer to buy minutes. |
| `database_unavailable` | `503` | The billing database cannot be reached for a moment (restarting, an outage); `Retry-After` says when to try again. | Keep what is shown and try again later; never take it as an empty balance or a lost title. |
| `video_too_long` | `413` | The video is longer than this user may send: `max_video_length_minutes`, the general limit or a longer one of their plan. | Say the limit; plans with longer videos say so in `server-info`. |
| `subscription_owned` | `409`, from verifying a subscription | Another account of the app has this subscription. | Tell the user to sign in with the account that bought it. Do not retry. |
| `invalid_clip` | `422` | `start_seconds` or `end_seconds` lie outside the video or file, or the part is shorter than 1 second; see [Only a part](#-only-a-part-of-a-video-or-file). | Let the user choose the part again, within the length. |
| `variant_unavailable` | `404`, from a MIDI download | The job has no such variant: a piano version that was the same as a harder one, had no notes, or could not be made, or any version of a job from before them. `variants` in the status lists those it has. | Offer only the job's `variants`. |
| `lyrics_unavailable` | `404`, from lyrics | The job has no [lyrics](#-lyrics): an upload, or a video without usable captions. | Show no lyrics; let the user type them. |
| `sheet_music_failed` | `422` or `413`, from sheet music | The file is not MIDI, has no notes, or exceeds the limits; see [Sheet music](#-sheet-music). | Show the message; keep the falling notes. |
| `sheet_music_busy`, `sheet_music_limit` | `429` with `Retry-After`, from sheet music | This user's sheet music is already being made, or they made many lately; see [Sheet music](#-sheet-music). | Retry after `Retry-After`; keep the falling notes meanwhile. |
| `arrangement_unavailable` | `409`, or `503` | Ensemble transcriptions are off on this server (`409`), or live workers exist, none takes them, and outsourcing is off (`503`). | Hide or disable the ensemble option; on `503`, retry later. |
| `transcription_failed` | a failed job | Converting or transcribing the audio failed. | Show the message. |
| `transcription_interrupted` | a failed job | A restart or a stopped worker interrupted the job. | Submit it again. |

A failed job's minutes are always given back. A request the API cannot parse gets FastAPI's own `422`, whose `detail` is a list, without a code.

## 💳 Billing endpoints

* `GET /api/server-info` returns billing provider, available offers, how long finished jobs and their MIDI files can be retrieved (`result_retention_seconds`), the cleanup interval, free-minute policy, maximum video length, the upload size limit (`max_upload_size_mb`), whether ensemble transcriptions are on (`ensemble`; `arrangement` is always `false`), whether a part of a video can be asked for (`trimming`), whether piano jobs get piano versions too (`piano_levels`), the revisions of its sheet music and chord charts (`sheet_music_revisions`, see [Sheet music](#-sheet-music)), and a pending restart or shutdown (`maintenance`, see [Planned restarts and shutdowns](#-planned-restarts-and-shutdowns)).
* `GET /api/billing/cost?source_url=...` reads video duration and returns the transcription cost before submission. For a file, use `?duration_seconds=...` instead. Pass exactly one of the two. For a link, the answer also has what an app can show of it before submitting, from the same check (no further request to the site), each only when known: `title` and `channel` (the uploader when the site names no channel), at most 300 characters each, and `thumbnail` and `webpage_url`, only when they are `https` links safe to show (no credentials, no other port, no local or non-public host). A file's cost has none of them; older apps ignore them. With `start_seconds` or `end_seconds`, the cost is of only that part; see [Only a part](#-only-a-part-of-a-video-or-file). When billing is enabled, it needs the `Authorization` header like other requests.
* `GET /api/billing/balance` returns the authenticated user's balance and free-minute timing. Each user has two balances: `monthly_minutes`, renewed to `FREE_MINUTES` every `free_minutes_period` (the unused ones expire) and spent first, and `paid_minutes`, bought or given by hand, which never expire. `minutes` is what is available in all, their sum; both leave out what running jobs hold. `free_minutes_next_grant_at` is when the monthly minutes are next renewed. `minutes` and `paid_minutes` are negative when a refunded purchase's minutes were already used; see [Refunds and chargebacks](google-play-billing.md#-refunds-and-chargebacks). Show the user that they owe minutes, and offer to buy more. `developer` is `true` for an account an administrator made a developer's: its jobs are never charged, so show its minutes as unlimited and offer no purchases. `title` and `title_reason` are what an [administrator gave the account](administration.md#-users) to show on its balance (or `null`), and `granted_unlimited` is `true` when its jobs are never charged; such an account, like a developer's, may send videos as long as any plan allows (`max_video_length_minutes`).
* `GET /api/account/title` returns the same `title`, `title_reason`, and `granted_unlimited` on any server, also one without billing: it reads a Google bearer token when one is sent and Google sign-in is set up (`GOOGLE_OAUTH_CLIENT_IDS`), and answers all empty without one. An invalid token is `401`; `503` means the title is unknown for now (keep the one shown), not that there is none.
* `GET /api/developer/server`, only for a developer's account (`403` otherwise), returns the server's live state: jobs waiting or running against the limit (`active_jobs`, `max_active_jobs`), each backend's waiting and running jobs and oldest wait (`backends`), the local workers (`workers`, with how many take ensemble jobs as `ensemble`, and `arranging` with the same value), whether outsourcing and ensemble transcriptions are on (`ensemble`, and `arrangement` with the same value), whether submissions are paused or video links are off, and a pending restart or shutdown. For a developer's job, `GET /api/transcriptions/{job_id}` also returns `developer`: its length, what it would have cost, whether it was outsourced and why, and when it was queued, started, and finished.
* `GET /api/developer/ads`, only for a developer's account (`403` otherwise), returns `{"version": 1, "ads": [...]}`: the made-up full-screen ads the app shows at random moments, besides its own, stored from the [admin web page](administration.md#-developer-ads). Each has its `id`, `product`, `headline`, `body` (plain text, line breaks allowed), `cta` (the button), `font` (`random`, `display`, `letter`, `sans`, `serif`, `mono`, or `cursive`), `colors` (two `#rrggbb` for the banner, or `null` for random ones), `art` (the app's drawing when there are no images: `random`, `lonely_piano`, `whole_rest`, `server_log`, `gpu_album`, `statue`, `metronome`, `spin_class`, `newspaper`, `coffee`, or `prize`; an app that does not know one draws a random one), and `images`, up to six image IDs shown in turn. `GET /api/developer/ads/images/{id}`, also only for developers, returns an image (PNG, JPEG, WebP, or GIF, at most 1 MiB). An ID is the SHA-256 of the image's bytes, so it never changes: the answer may be kept forever.
* `GET /api/developer/ads/show`, only for a developer's account, returns `{"show": null}`, or, for two minutes after an administrator [asks for an ad now](administration.md#-developer-ads), `{"show": {"id": ..., "source": ..., "ad": ...}}`. `source` is `stored`, with `ad` an ID from `GET /api/developer/ads`, which the app reads afresh first, or `app`, with `ad` one of the app's own ads by its drawing (an `art` other than `random`). `id` is new for each request: show each once. Ask about every 10 seconds, only while the app is open.
* `POST /api/billing/google-play/verify` verifies and credits a completed Google Play purchase.
* `server-info` names the providers in `billing_providers`. `offers` and `subscriptions` are Google Play's; `stripe`, while it is on, has Stripe's `offers` and `subscriptions`, each with `price_minor` (in the currency's smallest unit, tax included) and `currency`, and `prices`, the amount in every currency it is sold in, such as `{"pln": 1899, "eur": 449}`, and plans with `interval` and `interval_count`. `subscription.provider` in the balance says where the running plan was bought; only there it can be changed.
* `POST /api/billing/stripe/checkout` with `product_id`, `request_id` (a UUID, the same for a retry), and optionally `currency`, one of `prices`' (the price's own by default), returns `session_id` and the `url` to open. HTTP 409 with `error_code` `subscription_elsewhere`, `subscription_exists`, or `request_expired` (make a new `request_id`).
* `POST /api/billing/stripe/checkout/status` with `session_id` returns `status` (`paid`, `processing`, `open`, or `expired`), `credited_minutes`, and `balance`. It gives what was paid for, once, and is safe to repeat. HTTP 404 for an unknown checkout or another account's.
* `POST /api/billing/stripe/portal`, optionally with the `product_id` of a plan to change to, returns the `url` of Stripe's page. HTTP 409 with `error_code` `no_stripe_customer`, `no_subscription`, `subscription_exists`, or `change_unavailable`.
* `POST /api/billing/stripe/cancel` ends the running plan with its period, and `POST /api/billing/stripe/keep` lets it renew as it is. Both drop a change waiting for the renewal (`subscription.next_product_id`), with which Stripe's own page can neither cancel nor change the plan, and return the `balance`. HTTP 409 `no_subscription` without a running plan. See [Stripe billing](stripe-billing.md).
* `POST /api/billing/google-play/subscriptions/verify` checks a subscription with Google Play and records it for the user: a new one, a renewal, an upgrade, or one restored on another device. See [Subscriptions](google-play-billing.md#-subscriptions). `server-info` lists the plans in `subscriptions`, and the balance has the running plan in `subscription`, with `unlimited` and `unlimited_heavy_use`; while a plan's period runs, its minutes are `monthly_minutes`, in place of the free ones.
* `DELETE /api/account` deletes the authenticated user's account and data (see below).

## 🗑️ Account deletion

When billing is enabled, a signed-in user can delete their account and data:

**Windows (PowerShell)**

```powershell
Invoke-RestMethod `
  -Method Delete `
  -Uri http://localhost:8000/api/account `
  -Headers @{ Authorization = "Bearer $googleIdToken" }
```

**macOS and Linux**

```bash
curl -X DELETE http://localhost:8000/api/account \
  -H "Authorization: Bearer $GOOGLE_ID_TOKEN"
```

The endpoint returns `204 No Content`. It removes:

* the user's balance, email, and Google account ID,
* transcription reservations,
* job diagnostics records (source URLs, errors, and timings of past jobs),
* all of the user's jobs in Redis, including source URLs and metadata, and their MIDI and audio files. Running jobs stop without being charged.

Remaining minutes are lost, and deletion cannot be undone. Signing in again creates a new, empty account.

Some records are kept without personal data:

* Purchases keep the product, order ID, purchase token, and minutes, but no user. This keeps refunds and accounting possible and stops the same purchase from being credited twice.
* When free minutes are enabled, a SHA-256 hash of the Google account ID and the time of the last free grant are kept until the free-minute period ends. A deleted and recreated account therefore cannot get free minutes early. The record is removed when the period ends or when the user signs in again.

Billing backups, including off-site copies, still contain the deleted data until they are deleted: after 8 weeks with the default retention steps, or `DATABASE_BACKUP_RETENTION` if it is set. See [Configuration](configuration.md#-billing-database-backups).

The endpoint returns `401` without a valid token and `409` when billing is disabled, because there are no accounts then.

Administrators can delete an account by email with `python -m app.admin user <email> delete`; see [Administration](administration.md#-users).

When billing is enabled, send a valid Google OAuth 2.0 access token as `Authorization: Bearer <token>`. The server checks the token with Google's `tokeninfo` endpoint, requires its audience to match one of `GOOGLE_OAUTH_CLIENT_IDS`, and uses the verified Google `sub` claim as the billing identity. The token must include the `openid` and `email` scopes, and the account's email must be verified. Results are cached for up to 5 minutes, so a revoked token can keep working for that long. A token Google rejected is answered `401` from memory for a minute. Each API replica asks Google about 8 new tokens at most at once; past that, a request with a token it has not seen gets `503` with `Retry-After: 2`. `X-User-Id` cannot select another user. See [Google sign-in](google-sign-in.md) for the setup.
