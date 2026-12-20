"""The Mac app's backend: the wizard's flow, with JSON lines on stdin and stdout instead of a terminal.

Run as `python -m castmymovie.service`. The contract (messages, error codes, events) is docs/gui-protocol.md.

How it is put together:

- The main thread reads stdin, one JSON request per line. Quick commands are answered on that thread, slow ones on a
  thread of their own, so that `cancel` and the player commands are heard while something runs.
- `scan`, `convert`, `prepare_stream` and `cast_start` are jobs: one at a time. A job reports through the same four-method
  progress object the wizard's bars implement, and cancelling it makes that object raise on its next update, which
  is already how the engine kills ffmpeg and deletes the half-written file.
- After `cast_start` succeeds, a player thread plays the part of `Wizard.cast_to` and `live_controls`: it reads the
  session and the telemetry twice a second and sends `player` events, with the wizard's thresholds and wording.
- Nothing but protocol ever reaches stdout. `main` keeps the real stdout for the protocol and points fd 1 (and
  `sys.stdout`) at stderr, so a stray `print`, or a child process, cannot corrupt the stream.

This module must not import `ui`: that pulls in the terminal libraries.
"""

from __future__ import annotations

import json
import math
import os
import platform
import shutil
import signal
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path
from typing import Callable, Iterable

from . import __version__, cast, engine, finder, nativecast
from .telemetry import SessionReader, Snapshot, Telemetry

SEARCH_FOLDERS = ("Downloads", "Movies", "Desktop", "Documents")  # under the home folder; never the working directory
PROGRESS_INTERVAL = 0.25     # seconds between two progress events of one bar: at most 4 a second
SPEED_WINDOW = 8.0           # seconds of recent progress the speed (and so the ETA) is measured over
MIN_SPEED_SPAN = 0.5         # a speed over less than this is noise: report none yet
PLAYER_INTERVAL = 0.5        # seconds between two player events
DISCOVER_TIMEOUT = 4.0
MAX_DISCOVER_TIMEOUT = 30.0
JOIN_TIMEOUT = 15.0          # how long to wait for a thread that is being stopped
WATCHDOG_SECONDS = 20.0      # the process: a cleanup that takes longer than this is abandoned (see `Service.watchdog`)

MESSAGES = {
    "no_movie": "Choose a movie first.",
    "no_analysis": "Check the movie and choose a quality first.",
    "no_outcome": "Get the movie ready first: convert it, or prepare a cast on the fly.",
    "no_cast": "Nothing is casting.",
    "busy": "Something else is still running. Wait for it to finish, or cancel it.",
}


class Cancelled(BaseException):
    """Raised by a progress bar when its job was cancelled. A BaseException, as the engine's cleanup (it kills ffmpeg,
    deletes the .part file) is written for Ctrl-C and must not be mistaken for an error by an `except Exception`."""


class ServiceError(Exception):
    """A request that cannot be done: `code` is one of the protocol's error codes, the message is for the user."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code, self.extra = code, extra


# ---------------------------------------------------------------- the protocol stream

def clean(value):
    """`value` ready for strict JSON: every non-finite float becomes None (the TV and the link readings can be NaN or
    infinite, and `allow_nan=False` would refuse the whole message), and text that cannot be UTF-8 (a file name with a
    lone surrogate) loses the offending characters."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return value.encode("utf-8", "replace").decode("utf-8")
        return value
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    return value


class LineWriter:
    """Writes messages as JSON lines to a binary stream, one at a time: a reply, an event from the player and a
    progress event can all be sent at once. A closed pipe (the app is gone) is not an error: the writes are dropped."""

    def __init__(self, stream):
        self.stream, self.closed = stream, False
        self._lock = threading.Lock()

    def __call__(self, message: dict) -> None:
        try:
            line = json.dumps(clean(message), allow_nan=False, ensure_ascii=False, default=str) + "\n"
        except (TypeError, ValueError):  # a bug in a message must not take the others down
            print(f"service: could not encode {message!r}", file=sys.stderr)
            return
        with self._lock:
            if self.closed:
                return
            try:
                self.stream.write(line.encode("utf-8"))
                self.stream.flush()
            except (OSError, ValueError):
                self.closed = True


# ---------------------------------------------------------------- progress

class Bar:
    """The engine's progress protocol as protocol events. `update` raises Cancelled once the job was cancelled."""

    def __init__(self, service: Service, job: Job, label: str, total: float):
        self.extra = ""
        self.label, self.total = label, total
        self._service, self._job = service, job
        self._last: float | None = None                # when the last event went out
        self._samples = deque([(service.clock(), 0.0)])  # (time, done) over the last SPEED_WINDOW seconds

    def update(self, done: float) -> None:
        self._job.check()
        now = self._service.clock()
        if self._last is None or now - self._last >= PROGRESS_INTERVAL:
            self._emit(now, done)

    def finish(self) -> None:
        self._emit(self._service.clock(), self.total)
        self._service.send({"event": "progress_end", "label": self.label, "status": "finished"})

    def abort(self) -> None:
        self._service.send({"event": "progress_end", "label": self.label, "status": "aborted"})

    def _emit(self, now: float, done: float) -> None:
        self._last = now
        speed = self._speed(now, done)
        total = self.total
        fraction = min(max(done / total, 0.0), 1.0) if total and _finite(done) and total > 0 else 0.0
        eta = max(total - done, 0.0) / speed if speed else None
        self._service.send({"event": "progress", "label": self.label, "done": done, "total": total,
                            "fraction": round(fraction, 4), "speed": speed, "eta": eta, "extra": self.extra})

    def _speed(self, now: float, done: float) -> float | None:
        """Media seconds per wall second over the last few seconds, None until there is enough to tell."""
        samples = self._samples
        samples.append((now, done))
        while len(samples) > 2 and now - samples[1][0] >= SPEED_WINDOW:
            samples.popleft()
        then, before = samples[0]
        span, gained = now - then, done - before
        if span < MIN_SPEED_SPAN or not _finite(gained) or gained <= 0:
            return None
        return gained / span


class Job:
    """One of scan, convert, prepare_stream, cast_start while it runs."""

    def __init__(self, name: str, rid: int, service: Service):
        self.name, self.rid, self.service = name, rid, service
        self.cancelled, self.done = threading.Event(), threading.Event()
        self.after: Callable[[], None] | None = None   # run once the reply is out
        self._hook: Callable[[], None] | None = None   # what else cancelling does (stop a cast that is starting)
        self._mutex = threading.Lock()

    def progress(self, label: str, total: float) -> Bar:
        """The progress factory the engine takes."""
        return Bar(self.service, self, label, total)

    def check(self) -> None:
        if self.cancelled.is_set():
            raise Cancelled()

    def cancel(self) -> None:
        with self._mutex:
            self.cancelled.set()
            hook = self._hook
        if hook:  # a stop can take seconds: not on the thread that reads stdin
            threading.Thread(target=hook, name="castmymovie-cancel", daemon=True).start()

    def on_cancel(self, hook: Callable[[], None]) -> None:
        with self._mutex:
            self._hook = hook
            fire = self.cancelled.is_set()
        if fire:
            hook()


# ---------------------------------------------------------------- what the player says

def _finite(value) -> bool:
    """A real number a float can hold. A JSON integer like 10**400 is not: `math.isfinite` raises on it."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def buffer_info(snap: Snapshot | None) -> dict | None:
    """`Wizard.buffer_row` as data: how many seconds the TV has buffered and whether that is comfortable."""
    if snap is None or not _finite(snap.buffer_s):
        return None
    secs = snap.buffer_s
    shown = round(secs) if secs < 10 else int(round(secs / 5) * 5)
    word = "comfortable" if secs >= 15 else "low" if secs >= 5 else "critical"
    if snap.refilling:
        word = "refilling"
    return {"seconds": secs, "text": f"≈ {shown} s", "word": word}


def link_info(snap: Snapshot | None) -> dict | None:
    """`Wizard.link_row` as data: what the link delivers, its latency and its verdict."""
    if snap is None:
        return None
    parts = []
    if _finite(snap.delivered_mbps):
        text = f"{snap.delivered_mbps:.1f} Mbit/s"
        if _finite(snap.needed_mbps) and snap.needed_mbps:
            text += f" (needs {snap.needed_mbps:.1f})"
        parts.append(text)
    if _finite(snap.rtt_ms):
        parts.append(f"{snap.rtt_ms:.0f} ms")
    if _finite(snap.retx_pct):
        parts.append(f"{snap.retx_pct:.1f}% retransmits")
    if not parts:
        return None
    return {"text": " · ".join(parts), "verdict": snap.verdict}


def encoder_info(status, position: float) -> dict | None:
    """`Wizard.encoder_row` as data: how far the on-the-fly encoder has got and whether it keeps up."""
    if status is None or not _finite(status.frontier_s):
        return None
    speed = status.speed if _finite(status.speed) and status.speed else None
    text = f"encoded to {engine.fmt_dur(status.frontier_s)}"
    if speed:
        text += f" ({speed:.1f}x)"
    ahead = max(status.frontier_s - position, 0.0) if _finite(position) else 0.0
    text += f"  {round(ahead)} s ahead" if ahead < 60 else f"  {round(ahead / 60)} min ahead"
    slow = bool(status.slow)
    if slow:
        text += "  slow: the picture may stall"
    return {"frontier": status.frontier_s, "speed": speed, "ahead": ahead, "slow": slow, "text": text}


def default_telemetry(session, receiver: cast.Receiver, curve):
    """Live TV/link/buffer readings. The session reports on itself, so no second Cast connection is opened. None for
    a session that cannot (a test double). The same as the wizard's, which lives in a module this one cannot import."""
    if callable(getattr(session, "tv_status", None)) and callable(getattr(session, "link_sample", None)):
        return Telemetry(SessionReader(session), session.link_sample, curve)
    return None


class Casting:
    """A running cast: the session, its player thread, and what the thread is told."""

    def __init__(self, session, receiver: cast.Receiver, outcome):
        self.session, self.receiver, self.outcome = session, receiver, outcome
        self.stop, self.gate = threading.Event(), threading.Event()  # stop it; the reply to cast_start has gone out
        self.stopped_by_user = False
        self.reason = ""                                           # said in cast_ended when the session says nothing
        self.thread: threading.Thread | None = None


# ---------------------------------------------------------------- the service

COMMANDS = {  # how each command is run: on the reading thread, on a thread of its own, or as a job
    "hello": "inline", "options": "inline", "analyze": "inline", "receiver_from_ip": "inline",
    "toggle_pause": "inline", "seek_by": "inline", "seek_to": "inline", "cast_stop": "inline",
    "cancel": "inline", "quit": "inline",
    "find_movies": "thread", "discover": "thread", "close_movie": "thread",
    "scan": "job", "convert": "job", "prepare_stream": "job", "cast_start": "job",
}


class Service:
    """The wizard without a terminal. The collaborators are injected as in `Wizard.__init__`, so a test can drive it in
    process with no TV and no network: `sink` takes every message (reply or event) as a dict, and `find_videos`
    takes the folders to search."""

    def __init__(self, sink: Callable[[dict], None], find_videos=finder.find_videos, discover=cast.discover,
                 caster=nativecast.NativeCast, telemetry=default_telemetry, stream_prepare=None,
                 home: Path | None = None, clock=time.monotonic, tick: float = PLAYER_INTERVAL):
        self.sink = sink
        self.find_videos, self.discover, self.caster, self.telemetry = find_videos, discover, caster, telemetry
        self._stream_prepare = stream_prepare  # None: onthefly.prepare, looked up when first needed
        self.home, self.clock, self.tick = home, clock, tick
        self._lock = threading.RLock()  # guards the state below; never held while waiting for another thread
        self._job: Job | None = None
        self._scan: engine.Scan | None = None
        self._subtitles: list = []                  # engine.Subtitle choices of the scanned movie; ids are positions
        self._analysis: engine.Analysis | None = None
        self._outcome = None                        # engine.Outcome, or onthefly.StreamOutcome
        self._receivers: dict = {}                  # id -> cast.Receiver
        self._cast: Casting | None = None
        self._closed = False
        self._quit = threading.Event()
        self.leaving = threading.Event()            # a SIGTERM/SIGHUP was taken: the cleanup is under way, let it finish
        self._cleaned = threading.Event()           # shutdown is over
        self.watchdog: float | None = None          # seconds after which a shutdown that hangs hard-exits (the process sets it)

    # --- sending
    def send(self, message: dict) -> None:
        self.sink(clean(message))

    def _reply(self, rid: int, result: dict) -> None:
        self.send({"id": rid, "ok": True, "result": result})

    def _fail(self, rid: int | None, code: str, error: str, **extra) -> None:
        message = {"id": rid} if rid is not None else {}
        self.send({**message, "ok": False, "code": code, "error": error, **extra})

    # --- the main loop
    def environment(self) -> dict:
        ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
        both = bool(ffmpeg and ffprobe)
        return {"version": __version__, "python": platform.python_version(), "ffmpeg": both,
                "ffmpeg_path": ffmpeg if both else None, "ffprobe_path": ffprobe if both else None}

    def serve(self, lines: Iterable) -> int:
        """Send `ready`, then answer requests until `quit` or the end of `lines` (stdin closing). Always cleans up."""
        self.send({"event": "ready", **self.environment()})
        try:
            for raw in lines:
                self.handle_line(raw)
                if self._quit.is_set():
                    break
        finally:
            self.shutdown()
        return 0

    def handle_line(self, raw) -> None:
        """One request. Whatever it holds, the answer is a reply, never an exception."""
        line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw
        if not line.strip():
            return
        try:
            req = json.loads(line)
        except (ValueError, RecursionError):
            return self._fail(None, "bad_request", "That is not valid JSON.")
        if not isinstance(req, dict):
            return self._fail(None, "bad_request", "A request is a JSON object.")
        rid = req.get("id")
        if not isinstance(rid, int) or isinstance(rid, bool) or rid <= 0:
            return self._fail(None, "bad_request", "A request needs an id: a positive integer.")
        cmd = req.get("cmd")
        kind = COMMANDS.get(cmd) if isinstance(cmd, str) else None
        if kind is None:
            return self._fail(rid, "bad_request", f"Unknown command: {cmd}." if isinstance(cmd, str)
                              else "A request needs a command name, \"cmd\".")
        handler = getattr(self, f"cmd_{cmd}")
        if kind == "inline":
            self._answer(rid, lambda: handler(req))
        elif kind == "thread":
            threading.Thread(target=self._answer, args=(rid, lambda: handler(req)), name=f"castmymovie-{cmd}",
                             daemon=True).start()
        else:
            self._start_job(cmd, rid, req, handler)

    def _outcome_of(self, rid: int, fn: Callable[[], dict], job: Job | None = None) -> dict:
        """Run `fn` and turn what it returns, or raises, into the reply message."""
        try:
            return {"id": rid, "ok": True, "result": fn()}
        except Cancelled:
            return {"id": rid, "ok": False, "code": "cancelled", "error": "Cancelled."}
        except ServiceError as e:
            return {"id": rid, "ok": False, "code": e.code, "error": str(e), **e.extra}
        except Exception as e:  # noqa: BLE001 - every request gets exactly one reply
            if job is not None and job.cancelled.is_set():  # the job was stopped from underneath: that is the answer
                return {"id": rid, "ok": False, "code": "cancelled", "error": "Cancelled."}
            if isinstance(e, engine.OutputExists):
                return {"id": rid, "ok": False, "code": "output_exists", "error": f"{e.path.name} already exists.",
                        "path": str(e.path)}
            if isinstance(e, engine.CastError):
                return {"id": rid, "ok": False, "code": "cast_error", "error": str(e)}
            if isinstance(e, OSError):  # a full disk, a folder that cannot be written: the user's to fix, not a bug
                return {"id": rid, "ok": False, "code": "cast_error", "error": _os_message(e)}
            traceback.print_exc()
            return {"id": rid, "ok": False, "code": "internal", "error": f"{type(e).__name__}: {e}"}

    def _answer(self, rid: int, fn: Callable[[], dict]) -> None:
        self.send(self._outcome_of(rid, fn))

    # --- jobs
    def _start_job(self, cmd: str, rid: int, req: dict, handler) -> None:
        with self._lock:
            refusal = ("bad_request", "The backend is shutting down.") if self._closed \
                else ("busy", MESSAGES["busy"]) if self._job is not None else None
            if refusal is None:
                engine.allow_children()  # a cancel of the previous job refused them until now
                job = self._job = Job(cmd, rid, self)
        if refusal:
            return self._fail(rid, *refusal)
        threading.Thread(target=self._run_job, args=(job, req, handler), name=f"castmymovie-{cmd}", daemon=True).start()

    def _run_job(self, job: Job, req: dict, handler) -> None:
        try:
            message = self._outcome_of(job.rid, lambda: handler(req, job), job)
            with self._lock:  # free the slot before the reply: the app may send the next job the moment it reads it
                self._job = None
            self.send(message)
            if job.after and message.get("ok"):
                job.after()
        finally:
            with self._lock:
                if self._job is job:  # only when the reply could not be built: never leave the slot taken
                    self._job = None
            job.done.set()  # last: whoever waits for the job (close_movie, shutdown) goes on after its reply is out

    def _cancel_job(self, job: Job) -> None:
        """Cancel `job`, and kill the ffmpeg runs that have no progress bar to notice it (probe, decode test, subtitle
        export). Only while it is still the job: a later one must not be killed by a late cancel."""
        job.cancel()
        with self._lock:
            if self._job is job:
                engine.kill_children()

    def shutdown(self) -> None:
        """Stop the cast, cancel the job, delete the on-the-fly folder. Safe to call more than once."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            job = self._job
        if self.watchdog:
            threading.Thread(target=self._watch, args=(self.watchdog,), name="castmymovie-watchdog", daemon=True).start()
        try:
            if job:
                self._cancel_job(job)  # before the wait: it would last as long as the decode
                job.done.wait(JOIN_TIMEOUT)
            self._forget_movie()
        finally:
            self._cleaned.set()

    def _watch(self, delay: float) -> None:
        """A shutdown that does not end (a TV that never answers `stop`, a stuck join): kill what can be killed, remove
        the on-the-fly folder, and leave. Reads the state without the lock, which a stuck thread may hold."""
        if self._cleaned.wait(delay):
            return
        print(f"service: the cleanup took more than {delay:g} s; leaving", file=sys.stderr)

        def last_words():
            engine.kill_children()
            playing, outcome = self._cast, self._outcome
            stream = getattr(getattr(playing, "session", None), "stream", None)
            for stop in (getattr(stream, "close", None), getattr(outcome, "cleanup", None)):
                try:
                    if stop:
                        stop()
                except Exception:  # noqa: BLE001 - leaving matters more
                    traceback.print_exc()
        helper = threading.Thread(target=last_words, name="castmymovie-last-words", daemon=True)
        helper.start()
        helper.join(5.0)
        sys.stderr.flush()
        os._exit(0)

    # --- the state
    def _forget_movie(self) -> None:
        """Stop the cast and drop the movie with everything made for it. Receivers are kept: the TVs are still there."""
        self._stop_cast(user=True)
        with self._lock:
            outcome, self._outcome = self._outcome, None
            self._scan = self._analysis = None
            self._subtitles = []
        if getattr(outcome, "on_the_fly", False):  # the encoded segments are not kept
            outcome.cleanup()

    def _retire(self, outcome) -> None:
        """An on-the-fly outcome that has been replaced: its cast cannot go on without its folder, so stop it first."""
        if not getattr(outcome, "on_the_fly", False):
            return
        with self._lock:
            running = self._cast
        if running is not None and running.outcome is outcome:
            self._stop_cast(user=False, reason="The cast stopped because the movie was converted.")
        outcome.cleanup()

    def _need_scan(self) -> engine.Scan:
        with self._lock:
            if self._scan is None:
                raise ServiceError("bad_request", MESSAGES["no_movie"])
            return self._scan

    def _need_analysis(self) -> tuple:
        with self._lock:
            if self._scan is None or self._analysis is None:
                raise ServiceError("bad_request", MESSAGES["no_analysis"])
            return self._scan, self._analysis

    def stream_prepare(self, sc: engine.Scan, an: engine.Analysis, progress):
        """Get the on-the-fly cast ready (audio pass, subtitles). Imported late: the mode is optional."""
        if self._stream_prepare is None:
            from . import onthefly
            self._stream_prepare = onthefly.prepare
        return self._stream_prepare(sc, an, progress)

    # --- text helpers
    def _home(self) -> Path:
        return Path(self.home) if self.home else Path.home()

    def _folder_text(self, folder: Path) -> str:
        home = self._home()
        return "~" if folder == home else f"~/{folder.relative_to(home)}" if home in folder.parents else str(folder)

    @staticmethod
    def _receiver_info(r: cast.Receiver) -> dict:
        return {"id": r.uid or r.host, "name": r.name, "model": r.model, "host": r.host, "port": r.port,
                "label": r.label}

    @staticmethod
    def _subtitle_result(paths) -> list:
        return [{"path": str(p), "name": Path(p).name} for p in paths]

    @staticmethod
    def _subtitle_failed(outcome, an: engine.Analysis) -> str | None:
        """The label of the subtitles asked for when none could be converted, else None."""
        return an.subtitles[0].label if an.subtitles and not outcome.subtitles else None

    # --- argument checks
    @staticmethod
    def _text(req: dict, key: str) -> str:
        value = req.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ServiceError("bad_request", f"\"{key}\" must be a non-empty text.")
        return value

    @staticmethod
    def _int_or_none(req: dict, key: str) -> int | None:
        value = req.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ServiceError("bad_request", f"\"{key}\" must be a whole number or null.")
        return value

    @staticmethod
    def _flag(req: dict, key: str) -> bool:
        value = req.get(key, False)
        if not isinstance(value, bool):
            raise ServiceError("bad_request", f"\"{key}\" must be true or false.")
        return value

    @staticmethod
    def _number(req: dict, key: str, default: float | None = None, positive: bool = False) -> float:
        value = req.get(key)
        if value is None:
            if default is None:
                raise ServiceError("bad_request", f"\"{key}\" is missing.")
            return default
        if not _finite(value) or (value <= 0 if positive else value < 0):
            raise ServiceError("bad_request", f"\"{key}\" must be a number {'above' if positive else 'of at least'} 0.")
        return float(value)

    def _audio_choice(self, req: dict, sc: engine.Scan) -> int | None:
        index = self._int_or_none(req, "audio_index")
        if index is not None and all(a["index"] != index for a in sc.audios):
            raise ServiceError("bad_request", f"This movie has no audio track #{index}.")
        return index

    # ------------------------------------------------------------ commands
    def cmd_hello(self, req: dict) -> dict:
        return self.environment()

    def cmd_find_movies(self, req: dict) -> dict:
        home = self._home()
        roots = [home / name for name in SEARCH_FOLDERS if (home / name).is_dir()]
        movies = []
        for f in self.find_videos(roots):
            movies.append({"path": str(f.path), "name": f.path.name, "size": f.size, "size_text": engine.fmt_size(f.size),
                           "folder": self._folder_text(f.path.parent), "mtime": f.mtime,
                           "converted": engine.output_path(f.path).exists()})
        return {"movies": movies}

    # --- 1: the movie
    def cmd_scan(self, req: dict, job: Job) -> dict:
        path = self._text(req, "path")
        src = Path(path).expanduser()
        if not src.is_file():
            raise ServiceError("bad_request", f"That is not a file: {path}")
        self._forget_movie()
        sc = engine.scan(src, job.progress)
        found = engine.subtitle_choices(sc, finder.subtitle_files(sc.path))
        with self._lock:
            job.check()
            self._scan, self._subtitles, self._analysis, self._outcome = sc, found, None, None
        return self._scan_result(sc, found)

    def _scan_result(self, sc: engine.Scan, found: list) -> dict:
        v = sc.video
        fps = round(engine.fps_of(v), 3)
        default = engine.pick_audio(sc.audios, None)
        audios = [{"index": a["index"], "label": engine.audio_label(a), "lang": a.get("tags", {}).get("language", "und")}
                  for a in sc.audios]
        subtitles = [{"id": i, "label": s.label, "lang": s.lang, "kind": "file" if s.file else "track",
                      "file": str(s.file) if s.file else None} for i, s in enumerate(found)]
        out = engine.output_path(sc.path)
        return {"path": str(sc.path), "name": sc.path.name, "folder": self._folder_text(sc.path.parent),
                "size": sc.path.stat().st_size, "size_text": engine.fmt_size(sc.path.stat().st_size),
                "duration": sc.duration, "duration_text": engine.fmt_dur(sc.duration),
                "video": {"codec": v.get("codec_name", "unknown").upper(), "width": v.get("width"),
                          "height": v.get("height"), "fps": fps,
                          "text": f"{v.get('codec_name', 'unknown').upper()} {v.get('width')}×{v.get('height')}  {fps:.5g} fps"},
                "audios": audios, "default_audio": default["index"] if default else None,
                "bitrate": {"avg_mbps": round(sc.video_avg_bps() / 1e6, 2), "peak_mbps": round(sc.video_peak_bps() / 1e6, 2)},
                "subtitles": subtitles, "subtitle_summary": engine.subtitle_summary(found),
                "output_path": str(out), "output_exists": out.exists()}

    # --- 2: the quality
    def cmd_options(self, req: dict) -> dict:
        sc = self._need_scan()
        audio_index, force_h264 = self._audio_choice(req, sc), self._flag(req, "force_h264")
        presets = []
        for key, (name, mbps, who) in zip(engine.PRESET_KEYS, engine.PRESETS):
            an = engine.analyze(sc, mbps, force_h264=force_h264, audio_index=audio_index)
            presets.append({"key": key, "name": name, "mbps": mbps, "limit_text": engine.limit_text(mbps), "who": who,
                            "preview": engine.preview(an), "mode": an.plan.mode})
        return {"hevc_question": engine.asks_hevc(sc, audio_index), "presets": presets}

    def cmd_analyze(self, req: dict) -> dict:
        sc = self._need_scan()
        audio_index, force_h264 = self._audio_choice(req, sc), self._flag(req, "force_h264")
        max_mbps = self._number(req, "max_mbps", positive=True)
        sub_id = self._int_or_none(req, "subtitle_id")
        with self._lock:
            found = self._subtitles
        if sub_id is not None and not 0 <= sub_id < len(found):
            raise ServiceError("bad_request", f"This movie has no subtitles #{sub_id}.")
        an = engine.analyze(sc, max_mbps, force_h264=force_h264, audio_index=audio_index,
                            subtitles=[found[sub_id]] if sub_id is not None else [])
        with self._lock:
            if self._scan is sc:  # the movie may have been closed meanwhile
                self._analysis = an
        out = engine.output_path(sc.path)
        return {"checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in an.checks],
                "plan": {"mode": an.plan.mode, "video": an.plan.video, "audio": an.plan.audio,
                         "changes": an.plan.changes, "steps": an.plan.steps, "preview": engine.preview(an)},
                "can_stream": an.plan.video == "encode",
                "output_path": str(out), "output_exists": out.exists()}

    # --- 3: getting it ready
    def cmd_convert(self, req: dict, job: Job) -> dict:
        existing = req.get("existing", "ask")
        if existing not in ("ask", "use", "overwrite"):
            raise ServiceError("bad_request", "\"existing\" must be \"ask\", \"use\" or \"overwrite\".")
        sc, an = self._need_analysis()
        if existing == "use" and an.plan.changes and engine.output_path(sc.path).exists():
            outcome = engine.reuse_existing(sc, an, job.progress)
        else:  # also "use" when there is nothing to use: it is converted the usual way
            outcome = engine.convert(sc, an, job.progress, overwrite=existing == "overwrite")
        with self._lock:
            job.check()  # a file made just as the job was cancelled stays on disk; "use" finds it next time
            previous, self._outcome = self._outcome, outcome
        self._retire(previous)  # from here on a movie cast on the fly is an ordinary converted file
        v = outcome.verification
        return {"kind": "file", "video": str(outcome.video), "name": outcome.video.name,
                "size_text": engine.fmt_size(outcome.video.stat().st_size), "seconds": round(outcome.seconds, 1),
                "seconds_text": engine.fmt_dur(outcome.seconds), "converted": outcome.converted,
                "as_is": outcome.video == sc.path, "duration": outcome.duration,
                "duration_text": engine.fmt_dur(outcome.duration),
                "verification": {"ok": v.ok, "verdict": v.verdict, "decode_speed": v.decode_speed,
                                 "problems": list(v.problems)} if v else None,
                "subtitles": self._subtitle_result(outcome.subtitles),
                "subtitle_failed": self._subtitle_failed(outcome, an)}

    def cmd_prepare_stream(self, req: dict, job: Job) -> dict:
        sc, an = self._need_analysis()
        if an.plan.video != "encode":
            raise ServiceError("bad_request", "Only a movie whose video must be re-encoded can be cast on the fly.")
        outcome = self.stream_prepare(sc, an, job.progress)
        try:
            with self._lock:
                job.check()
                previous, self._outcome = self._outcome, outcome
        except BaseException:  # cancelled just as it finished: nobody will use the folder
            outcome.cleanup()
            raise
        self._retire(previous)
        return {"kind": "stream", "name": outcome.video.name, "seconds": round(outcome.seconds, 1),
                "duration": outcome.duration, "duration_text": engine.fmt_dur(outcome.duration),
                "subtitles": self._subtitle_result(outcome.subtitles),
                "subtitle_failed": self._subtitle_failed(outcome, an)}

    # --- 4: the TV
    def cmd_discover(self, req: dict) -> dict:
        timeout = min(self._number(req, "timeout", default=DISCOVER_TIMEOUT, positive=True), MAX_DISCOVER_TIMEOUT)
        found = self.discover(timeout)
        with self._lock:
            for r in found:
                self._receivers[r.uid or r.host] = r
        return {"receivers": [self._receiver_info(r) for r in found]}

    def cmd_receiver_from_ip(self, req: dict) -> dict:
        typed = req.get("ip")
        if not isinstance(typed, str):
            raise ServiceError("bad_request", "\"ip\" must be text.")
        ip = cast.lan_address(typed)
        if not ip:
            raise ServiceError("bad_ip", f"{typed.strip()} is not an address on your home network. Type the TV's address "
                                         "as four numbers, like 192.168.1.20 (your router lists it).")
        receiver = cast.Receiver(name=ip, host=ip)
        with self._lock:
            self._receivers[ip] = receiver
        return {"receiver": self._receiver_info(receiver)}

    def cmd_cast_start(self, req: dict, job: Job) -> dict:
        receiver_id = self._text(req, "receiver_id")
        start = self._number(req, "start", default=0.0)
        with self._lock:
            outcome, receiver = self._outcome, self._receivers.get(receiver_id)
        if outcome is None:
            raise ServiceError("bad_request", MESSAGES["no_outcome"])
        if receiver is None:
            raise ServiceError("bad_request", "That TV is not known. Search for TVs again.")
        if outcome.duration and start >= outcome.duration:
            raise ServiceError("bad_request", f"That is past the end of the movie ({engine.fmt_dur(outcome.duration)}).")
        self._stop_cast(user=True)  # a new attempt replaces the one that is running
        streaming = getattr(outcome, "on_the_fly", False)
        stream = outcome.make_stream() if streaming else None  # a new encoder for every attempt
        try:
            session = self.caster(receiver, outcome.video, start, subtitles=outcome.subtitles,
                                  duration=outcome.duration, **({"stream": stream} if streaming else {}))
        except BaseException:
            if stream is not None:
                stream.close()
            raise
        job.on_cancel(session.stop)  # cancelling a start that is waiting for the TV: stopping it ends the wait
        playing = Casting(session, receiver, outcome)
        playing.thread = threading.Thread(target=self._play, args=(playing,), name="castmymovie-player", daemon=True)
        try:
            job.check()
            session.start()
            with self._lock:
                job.check()
                self._cast = playing
                playing.thread.start()
        except BaseException:  # a CastError, a cancel or a kill: the half-started cast must not outlive us
            session.stop()
            raise
        job.after = playing.gate.set  # the player's first event follows the reply, not the other way round
        return {"receiver": self._receiver_info(receiver)}

    # --- the player
    def _live(self) -> Casting:
        with self._lock:
            playing = self._cast
        if playing is None or playing.stop.is_set():
            raise ServiceError("no_cast", MESSAGES["no_cast"])
        return playing

    def cmd_toggle_pause(self, req: dict) -> dict:
        self._live().session.toggle_pause()
        return {}

    def cmd_seek_by(self, req: dict) -> dict:
        if not _finite(req.get("delta")):
            raise ServiceError("bad_request", "\"delta\" must be a number of seconds.")
        self._live().session.seek_by(float(req["delta"]))
        return {}

    def cmd_seek_to(self, req: dict) -> dict:
        seconds = self._number(req, "seconds")
        self._live().session.seek_to(seconds)
        return {}

    def cmd_cast_stop(self, req: dict) -> dict:
        playing = self._live()
        playing.stopped_by_user = True
        playing.stop.set()
        playing.gate.set()
        return {}

    def _stop_cast(self, user: bool, reason: str = "") -> None:
        """End the running cast, if any, and wait until its player has said so (`cast_ended`)."""
        with self._lock:
            playing = self._cast
        if playing is None:
            return
        playing.stopped_by_user = playing.stopped_by_user or user
        playing.reason = playing.reason or reason
        playing.stop.set()
        playing.gate.set()
        if playing.thread is not None and playing.thread is not threading.current_thread():
            playing.thread.join(JOIN_TIMEOUT)

    def _player_event(self, session, st: cast.PlayState, snap: Snapshot | None, telemetry_on: bool,
                      ended: bool) -> dict:
        """What `Wizard.render_cast` shows, as data."""
        tv_buffering = snap is not None and snap.tv_state == "BUFFERING" and not st.paused
        state = ("ended" if ended else "paused" if st.paused
                 else "buffering" if (st.buffering or tv_buffering) else "playing")
        encoder = None
        try:
            read = getattr(session, "encoder_status", None)
            encoder = encoder_info(read() if callable(read) else None, st.position)
        except Exception:  # noqa: BLE001 - a panel row is not worth the cast
            traceback.print_exc()
        buffer, link = buffer_info(snap), link_info(snap)
        return {"event": "player", "position": st.position, "length": st.length,
                "position_text": engine.fmt_dur(st.position), "length_text": engine.fmt_dur(st.length),
                "state": state, "notice": getattr(session, "notice", "") or "", "buffer": buffer, "link": link,
                "encoder": encoder, "measuring": telemetry_on and buffer is None and link is None and encoder is None}

    def _play(self, playing: Casting) -> None:
        """Run the player until the cast is over, then always stop it: `Wizard.cast_to` and `live_controls`."""
        session, last, sent_end, tele = playing.session, None, False, None
        try:
            playing.gate.wait(JOIN_TIMEOUT)
            try:
                tele = self.telemetry(session, playing.receiver, playing.outcome.curve) if self.telemetry else None
                if tele:
                    tele.start()
            except Exception:  # noqa: BLE001 - the cast plays without the health rows
                traceback.print_exc()
                tele = None
            measurable = callable(getattr(session, "link_sample", None))
            while True:
                st = last = session.state()
                if tele:
                    tele.position = st.position
                ended = not st.alive or playing.stop.is_set()
                self.send(self._player_event(session, st, tele.latest if tele else None,
                                             tele is not None and measurable, ended))
                if ended:
                    sent_end = True
                    break
                playing.stop.wait(self.tick)
        except Exception:  # noqa: BLE001 - a bug here must end the cast cleanly, not leave the TV playing
            traceback.print_exc()
        finally:
            if not sent_end:
                self.send(self._player_event(session, last or cast.PlayState(0.0, 0.0, False, False, False), None,
                                             False, True))
            for stop in (tele.stop if tele else None, session.stop):
                try:
                    if stop:
                        stop()
                except Exception:  # noqa: BLE001 - the session must be stopped, and cast_ended sent, whatever happens
                    traceback.print_exc()
            message = getattr(session, "notice", "") or playing.reason
            with self._lock:  # forgotten before it is announced: the app may start another cast the moment it hears
                if self._cast is playing:
                    self._cast = None
            self.send({"event": "cast_ended", "failed": bool(getattr(session, "failed", False)),
                       "stopped_by_user": playing.stopped_by_user, "message": message})

    # --- leaving a movie, or a job
    def cmd_close_movie(self, req: dict) -> dict:
        with self._lock:
            job = self._job
        if job:  # a job would put its result back after the movie was forgotten
            self._cancel_job(job)
            job.done.wait(JOIN_TIMEOUT)
        self._forget_movie()
        return {}

    def cmd_cancel(self, req: dict) -> dict:
        with self._lock:
            job = self._job
        if job:
            self._cancel_job(job)
        return {"cancelled": job is not None}

    def cmd_quit(self, req: dict) -> dict:
        self._quit.set()  # the reading loop sees it after this reply has gone out, and cleans up
        return {}


def _os_message(e: OSError) -> str:
    where = f" ({Path(e.filename).name})" if e.filename else ""
    return f"{e.strerror or e}{where}"


# ---------------------------------------------------------------- the process

def install_signal_handlers(service: Service | None = None) -> None:
    """Turn `kill` and a hangup into a normal exit, so that `serve`'s cleanup stops the cast and ffmpeg. Only the first
    one: once the cleanup is under way (a signal, stdin closing or `quit`), another must not raise into it and
    abandon it halfway, with the on-the-fly folder still on disk."""
    def leave(signum, frame):
        if service is not None:
            if service.leaving.is_set() or service._closed:
                print(f"service: signal {signum} ignored, the cleanup is under way", file=sys.stderr)
                return
            service.leaving.set()
        raise SystemExit(0)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, leave)


def main() -> int:
    protocol = os.fdopen(os.dup(1), "wb", buffering=0)  # the real stdout, kept for the protocol alone
    os.dup2(2, 1)                                       # fd 1 is now the log: a stray print or a child cannot reach it
    sys.stdout = sys.stderr
    service = Service(LineWriter(protocol))
    service.watchdog = WATCHDOG_SECONDS
    install_signal_handlers(service)
    try:
        return service.serve(iter(sys.stdin.buffer.readline, b""))
    except SystemExit:  # SIGTERM or SIGHUP: serve's `finally` has already cleaned up
        return 0


if __name__ == "__main__":
    code = main()
    sys.stderr.flush()
    os._exit(code)  # a thread of a library (zeroconf) must not keep a finished backend alive
