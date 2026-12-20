# The Mac app's backend protocol

The Mac app (`macos/`) is a SwiftUI front end. Everything it does (finding movies, checking, converting, finding TVs,
casting) is done by the same Python code as the terminal wizard, run as a child process:

```
<python> -m castmymovie.service
```

The terminal command `castmymovie` is unchanged; this is a second front end to the same engine.

## Transport

- The app writes one JSON object per line to the backend's stdin (UTF-8, `\n`-terminated).
- The backend writes one JSON object per line to its stdout. Nothing else ever goes to stdout: at startup the backend
  keeps the real stdout for the protocol and points file descriptor 1 at stderr, so a stray `print` or child process
  cannot corrupt the stream.
- stderr is a free-form log. The app saves it to `~/Library/Logs/CastMyMovie/backend.log`.
- When stdin closes (the app quit or crashed), or on SIGTERM/SIGHUP, the backend stops any cast, kills ffmpeg, deletes
  on-the-fly folders, and exits 0.

The app launches it with:

| Setting | Value |
|---|---|
| Interpreter | `CastMyMovie.app/Contents/Resources/python/bin/python3` (bundled). For development: `$CASTMYMOVIE_PYTHON`, else `~/.local/share/castmymovie/venv/bin/python3` (the terminal install). |
| `PYTHONPATH` | `$CASTMYMOVIE_SRC` when set (a checkout of this repo, for development), otherwise unset |
| `PATH` | `Contents/Resources/bin` (if it exists), `/opt/homebrew/bin`, `/usr/local/bin`, then the inherited `PATH`. An app started from Finder gets only `/usr/bin:/bin:/usr/sbin:/sbin`, where Homebrew's ffmpeg is not. |
| Other env | `PYTHONUNBUFFERED=1`, `PYTHONDONTWRITEBYTECODE=1` (the bundle is signed: never write into it), `PYTHONNOUSERSITE=1` |
| Working directory | the user's home folder |

## Messages

A **request** from the app: `{"id": 7, "cmd": "analyze", ...arguments}`. `id` is a positive integer, unique per
request.

Exactly one **reply** per request:

```json
{"id": 7, "ok": true, "result": {...}}
{"id": 7, "ok": false, "code": "bad_request", "error": "Choose a movie first."}
```

`error` is a sentence for the user. `code` is one of:

| code | meaning |
|---|---|
| `bad_request` | malformed request, unknown command, missing or invalid argument, or a step done out of order |
| `busy` | another job is running (see Jobs) |
| `cancelled` | the job was cancelled with `cancel` |
| `cast_error` | an `engine.CastError` (ffmpeg failed, the TV refused, no disk space, ...): `error` is its message |
| `output_exists` | `convert` with `existing: "ask"` and the `.cast.mp4` is already there; the reply also has `"path"` |
| `bad_ip` | `receiver_from_ip`: not an address on the home network |
| `no_cast` | a player command while nothing is casting |
| `internal` | a bug: an unexpected exception. `error` has its type and message; the traceback goes to stderr |

An **event** has no `id`: `{"event": "progress", ...}`.

## Jobs

`scan`, `convert`, `prepare_stream` and `cast_start` are *jobs*: they take seconds to hours. Only one job runs at a
time; a second one is answered `busy` at once. Every other command is answered while a job runs. `find_movies` and
`discover` take a few seconds and also run in the background, but are not jobs.

`cancel` stops the running job: the job's reply is then `code: "cancelled"`. ffmpeg is killed (the decode test and the
subtitle export too, at once) and no partial file is left (the engine already guarantees this when its progress callback
raises); a cancel during `Verifying` leaves the complete, unverified `.cast.mp4`, which `convert` with `existing: "use"`
finds next time.

## Progress events

Every engine progress bar (labels: `Analyzing`, `Remuxing`, `Encoding`, `Verifying`, `Converting audio`) becomes:

```json
{"event": "progress", "label": "Encoding", "done": 812.4, "total": 7385.0, "fraction": 0.11,
 "speed": 8.4, "eta": 782.0, "extra": "412 MB"}
```

`done` and `total` are seconds of movie; `speed` is x real time (`null` until known); `eta` is seconds (`null` until
known); `extra` is the engine's extra text (output size so far), often `""`. At most 4 per second per bar, plus a
last one when the bar finishes. When a bar ends: `{"event": "progress_end", "label": "Encoding", "status":
"finished"}` (or `"aborted"`). A job can run several bars in a row (Encoding, then Verifying).

## Startup

The backend's first line is:

```json
{"event": "ready", "version": "0.4.0", "python": "3.13.1", "ffmpeg": true,
 "ffmpeg_path": "/opt/homebrew/bin/ffmpeg", "ffprobe_path": "/opt/homebrew/bin/ffprobe"}
```

`ffmpeg` is false when either tool is missing (paths are then `null`): the app shows how to install it.

## Commands

### `hello`
Result: the same fields as the `ready` event (re-checks ffmpeg, for a *Check again* button).

### `find_movies`
Looks in `~/Downloads`, `~/Movies`, `~/Desktop` and `~/Documents` (never the working directory) with
`finder.find_videos`, newest first.

```json
{"movies": [{"path": "/Users/me/Movies/My Movie (2020).mp4", "name": "My Movie (2020).mp4", "size": 2110000000,
             "size_text": "2.11 GB", "folder": "~/Movies", "mtime": 1765000000.0, "converted": true}]}
```

`converted`: its `.cast.mp4` already exists.

### `scan` (job)
Arguments: `path`. Checks the movie (`engine.scan`, progress label `Analyzing`) and lists its subtitles
(`engine.subtitle_choices` with `finder.subtitle_files`). Forgets the previous movie (stopping its cast and deleting
its on-the-fly folder). Error `bad_request` when `path` is not a file.

```json
{"path": "...", "name": "My Movie.mkv", "folder": "~/Downloads", "size": 2110000000, "size_text": "2.11 GB",
 "duration": 9285.0, "duration_text": "2:34:45",
 "video": {"codec": "HEVC", "width": 1920, "height": 1080, "fps": 23.976, "text": "HEVC 1920×1080  23.976 fps"},
 "audios": [{"index": 1, "label": "#1  eng  AAC 5.1(side)", "lang": "eng"}],
 "default_audio": 1,
 "bitrate": {"avg_mbps": 4.2, "peak_mbps": 9.1},
 "subtitles": [{"id": 0, "label": "eng  in the movie (track #3)", "lang": "eng", "kind": "track", "file": null},
               {"id": 1, "label": "fre  My Movie.fr.srt", "lang": "fre", "kind": "file", "file": "/.../My Movie.fr.srt"}],
 "subtitle_summary": "1 in the movie (eng) · 1 file next to it",
 "output_path": "/.../My Movie.cast.mp4", "output_exists": false}
```

`audios` lists every audio track (the app shows a picker only when there are two or more); `default_audio` is
`engine.pick_audio`'s choice (`null` without audio). Audio labels are built as the wizard's `pick_audio` builds them.

### `options`
Arguments: `audio_index` (int or null), `force_h264` (bool). Needs a scanned movie. What each quality preset would do to
this movie.

```json
{"hevc_question": true,
 "presets": [{"key": "weak", "name": "Weak Wi-Fi", "mbps": 6.0, "limit_text": "6 Mbit/s",
              "who": "2.4 GHz or far from the router (safest)", "preview": "instant remux", "mode": "remux"},
             {"key": "good", ...}, {"key": "great", ...},
             {"key": "original", "name": "Original", "mbps": 1000.0, "limit_text": "no cap", ...}]}
```

`hevc_question` is true when the wizard would ask *Can your TV play HEVC?* (`Wizard.pick_codec`: an HEVC movie whose
video could be kept at the Original quality). `preview` is the wizard's `preview()` text: `ready as is`,
`instant remux`, `remux + audio` or `re-encode (slow)`. `key` is `weak`, `good`, `great`, `original`.

### `analyze`
Arguments: `audio_index` (int or null), `force_h264` (bool), `max_mbps` (number > 0), `subtitle_id` (int from `scan`,
or null for none). Runs `engine.analyze` and remembers the result for `convert` and `prepare_stream`. Fast: the app
calls it every time a choice changes.

```json
{"checks": [{"name": "Container", "ok": false, "detail": "MKV: remux to MP4"},
            {"name": "Frame rate", "ok": null, "detail": "..."}],
 "plan": {"mode": "remux", "video": "copy", "audio": "copy", "changes": true,
          "steps": ["remux to MP4"], "preview": "instant remux"},
 "can_stream": false,
 "output_path": "/.../My Movie.cast.mp4", "output_exists": false}
```

`ok`: true fine, false must be fixed, null heads-up only. `can_stream` is true when the video must be re-encoded:
only then is *Cast on the fly* offered.

### `convert` (job)
Arguments: `existing`: `"ask"` (default), `"use"` or `"overwrite"`. Needs `analyze` first. `engine.convert` (or
`engine.reuse_existing` for `"use"`). With `"ask"` and an existing output: error `output_exists`. Progress labels:
`Remuxing` or `Encoding`, then `Verifying`.

After an on-the-fly cast (`prepare_stream`), `convert` converts that movie the usual way and, once it succeeds, deletes
the on-the-fly folder: from then on the movie is an ordinary converted file.

```json
{"kind": "file", "video": "/.../My Movie.cast.mp4", "name": "My Movie.cast.mp4", "size_text": "1.20 GB",
 "seconds": 41.2, "seconds_text": "00:41", "converted": true, "as_is": false,
 "duration": 9285.0, "duration_text": "2:34:45",
 "verification": {"ok": true, "verdict": "peak 4.5 Mbit/s (limit 6)", "decode_speed": 31.0, "problems": []},
 "subtitles": [{"path": "/.../My Movie.cast.fre.vtt", "name": "My Movie.cast.fre.vtt"}],
 "subtitle_failed": null}
```

`as_is`: the movie plays as it is (`video` is the original). `verification` is null then. `subtitle_failed` is the
label of the chosen subtitles when they could not be converted (none will show), else null.

### `prepare_stream` (job)
No arguments. Needs `analyze` first, with `can_stream`. Gets a cast on the fly ready (`onthefly.prepare`: converts the
sound, progress label `Converting audio`, exports subtitles).

```json
{"kind": "stream", "name": "My Movie.mkv", "seconds": 12.0, "duration": 9280.5, "duration_text": "2:34:40",
 "subtitles": [...], "subtitle_failed": null}
```

### `discover`
Arguments: `timeout` (seconds, default 4). Looks for Cast devices (`cast.discover`). The backend remembers every
receiver it returns.

```json
{"receivers": [{"id": "a1b2c3", "name": "Living Room TV", "model": "Google TV", "host": "192.168.1.20", "port": 8009,
                "label": "Living Room TV  (Google TV, 192.168.1.20)"}]}
```

`id` is the receiver's `uid`, or its host when it has none.

### `receiver_from_ip`
Arguments: `ip`. A receiver for an address typed in (`cast.lan_address`), remembered like a discovered one. Error
`bad_ip` with the wizard's message when it is not a home-network address. Result: `{"receiver": {...}}`.

### `cast_start` (job)
Arguments: `receiver_id`, `start` (seconds, default 0). Needs a `convert` or `prepare_stream` result. Error
`bad_request` when `start` is at or past the end. Starts a `nativecast.NativeCast` (a new on-the-fly encoder for every
attempt) and replies once the TV plays: `{"receiver": {...}}`. A failure to start is `cast_error` with the session's
message. `cancel` during the start stops it (`cancelled`).

While it casts, the backend sends a `player` event every 0.5 s:

```json
{"event": "player", "position": 3041.2, "length": 9285.0, "position_text": "50:41", "length_text": "2:34:45",
 "state": "playing", "notice": "",
 "buffer": {"seconds": 55.0, "text": "≈ 55 s", "word": "comfortable"},
 "link": {"text": "1.0 Mbit/s (needs 0.7) · 12 ms", "verdict": "good"},
 "encoder": {"frontier": 2480.0, "speed": 8.4, "ahead": 1020.0, "slow": false,
             "text": "encoded to 41:20 (8.4x)  17 min ahead"},
 "measuring": false}
```

These follow the terminal panel (`Wizard.render_cast` and its rows):

- `state`: `ended` once the session is not alive, else `paused`, else `buffering` (the session or the TV says so),
  else `playing`.
- `buffer`: null when unknown. `word` is `comfortable` (≥ 15 s), `low` (≥ 5 s), `critical`, or `refilling`.
  `text` rounds as the terminal does (to 5 s from 10 s up).
- `link`: null when there is nothing to show. `verdict`: `good`, `fair`, `poor`, `refilling` or null.
- `encoder`: null unless casting on the fly.
- `measuring`: telemetry runs but has no reading yet (*Measuring the link…*).
- `notice`: the session's latest short notice (`TV reconnected`), or `""`.

When the cast is over (the movie ended, the TV stopped it, it gave up, or `cast_stop`), the backend sends a last
`player` event with `state: "ended"`, stops the session, then:

```json
{"event": "cast_ended", "failed": false, "stopped_by_user": false, "message": "..."}
```

`failed` is the session's `failed` (it gave up on its own). `message` is the last notice, if any.

### `toggle_pause`, `seek_by`, `seek_to`, `cast_stop`
`seek_by`: `delta` seconds. `seek_to`: `seconds`. Answered at once (`no_cast` when nothing casts). `cast_stop` ends
the cast: the `cast_ended` event follows with `stopped_by_user: true`.

### `close_movie`
Stops a cast, deletes the on-the-fly folder, forgets the movie. Result `{}`.

### `cancel`
Cancels the running job, if any. Result: `{"cancelled": true}` when there was one.

### `quit`
Like closing stdin: replies `{}`, cleans up, exits.
