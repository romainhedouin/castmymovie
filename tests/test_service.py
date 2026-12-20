"""The Mac app's backend (castmymovie/service.py): every command, every error code, the events, and one run of the
real process. The service is driven in process, with a fake TV, fake discovery and fake telemetry, over a "wire" that
parses every line as strict JSON, so a NaN that slipped into a message would fail the test as it would fail the app.
The conversions that run are tiny real ones (the fixture clips)."""

import contextlib
import io
import itertools
import json
import math
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from castmymovie import __version__, cast, engine, finder, service  # noqa: E402
from castmymovie.telemetry import Snapshot  # noqa: E402
from common import HAVE_FFMPEG, fixtures  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TV = cast.Receiver("Living Room TV", "192.168.8.63", "Google TV", uid="a1b2c3")
TV2 = cast.Receiver("Bedroom TV", "192.168.8.70")
Status = namedtuple("Status", "frontier_s speed slow")
NAN, INF = float("nan"), float("inf")


def _no_constant(name):
    raise ValueError(f"{name} is not JSON")


class Wire:
    """Stands in for the protocol pipe: every line written must be strict JSON (no NaN, no Infinity)."""

    def __init__(self):
        self.messages, self.cv = [], threading.Condition()

    def write(self, data: bytes) -> int:
        for line in filter(None, data.decode("utf-8").split("\n")):  # not splitlines(): U+2028 is legal in a string
            message = json.loads(line, parse_constant=_no_constant)
            with self.cv:
                self.messages.append(message)
                self.cv.notify_all()
        return len(data)

    def flush(self):
        pass


class Feed:
    """Lines for `Service.serve`, handed over one at a time; `close()` is the end of stdin."""

    def __init__(self):
        self.q = queue.Queue()

    def __iter__(self):
        return self

    def __next__(self):
        line = self.q.get()
        if line is None:
            raise StopIteration
        return line

    def put(self, line):
        self.q.put(line)

    def close(self):
        self.q.put(None)


class FakeStream:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeStreamOutcome:
    """The public surface of onthefly.StreamOutcome."""
    on_the_fly = True
    curve = None

    def __init__(self, sc, an, subtitles=()):
        self.video, self.duration, self.subtitles = sc.path, sc.duration, list(subtitles)
        self.scan, self.analysis, self.seconds = sc, an, 1.5
        self.streams, self.cleaned = [], 0

    def make_stream(self):
        self.streams.append(FakeStream())
        return self.streams[-1]

    def cleanup(self):
        self.cleaned += 1


class FakeSession:
    """A cast session: the constructor of nativecast.NativeCast, scripted. It stays alive for `alive_for` calls of
    state() (forever when None) and moves 5 s a call."""

    def __init__(self, receiver, media, start=0.0, subtitles=(), duration=0.0, stream=None, *, fail_start=None,
                 block_start=False, alive_for=None, notice="", failed=False, encoder=None, positions=None):
        self.args = (receiver, media, start)
        self.subtitles, self.duration, self.stream = list(subtitles), duration, stream
        self.fail_start, self.block_start, self.alive_for = fail_start, block_start, alive_for
        self.notice, self.failed, self.encoder, self.positions = notice, failed, encoder, positions
        self.calls, self.n, self.paused, self.buffering = [], 0, False, False
        self.starting, self.stopped = threading.Event(), threading.Event()

    def start(self, timeout=40.0):
        self.calls.append("start")
        self.starting.set()
        if self.block_start:
            self.stopped.wait(10)
            raise engine.CastError("stopped while starting")
        if self.fail_start:
            raise engine.CastError(self.fail_start)

    def state(self):
        self.n += 1
        pos = self.positions(self.n) if self.positions else self.args[2] + 5.0 * self.n
        alive = (self.alive_for is None or self.n <= self.alive_for) and not self.stopped.is_set()
        return cast.PlayState(pos, self.duration, self.paused, self.buffering, alive)

    def toggle_pause(self):
        self.calls.append("pause")
        self.paused = not self.paused

    def seek_by(self, delta):
        self.calls.append(("seek_by", delta))

    def seek_to(self, seconds):
        self.calls.append(("seek_to", seconds))

    def stop(self):
        self.calls.append("stop")
        self.stopped.set()

    def encoder_status(self):
        return self.encoder

    def tv_status(self):
        return None

    def link_sample(self):
        return None


class FakeCaster:
    """Makes FakeSessions and remembers them."""

    def __init__(self, **behaviour):
        self.behaviour, self.sessions = behaviour, []

    def __call__(self, receiver, media, start=0.0, subtitles=(), duration=0.0, **extra):
        session = FakeSession(receiver, media, start, subtitles, duration, extra.pop("stream", None), **self.behaviour)
        self.sessions.append(session)
        return session


class FakeTele:
    """Stands in for the telemetry thread: serves a fixed snapshot."""

    def __init__(self, snap):
        self.latest, self.position, self.started, self.stopped = snap, 0.0, False, False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


GOOD = Snapshot(tv_state="PLAYING", tv_position=100.0, buffer_s=56.0, delivered_mbps=1.0, needed_mbps=0.7, rtt_ms=12.0)


class Harness:
    """A Service wired to a strict-JSON wire. Requests go in as lines, replies and events come back as dicts."""

    def __init__(self, serving=False, **services):
        self.wire = Wire()
        services.setdefault("find_videos", lambda roots: [])
        services.setdefault("discover", lambda timeout: [TV, TV2])
        services.setdefault("caster", FakeCaster())
        services.setdefault("telemetry", None)
        services.setdefault("tick", 0.01)
        self.svc = service.Service(service.LineWriter(self.wire), **services)
        self.ids, self.feed, self.code = itertools.count(1), None, None
        if serving:
            self.feed = Feed()
            self.thread = threading.Thread(target=lambda: setattr(self, "code", self.svc.serve(self.feed)), daemon=True)
            self.thread.start()

    @property
    def messages(self):
        with self.wire.cv:
            return list(self.wire.messages)

    def send(self, cmd, **args) -> int:
        rid = next(self.ids)
        line = json.dumps({"id": rid, "cmd": cmd, **args})
        self.feed.put(line) if self.feed else self.svc.handle_line(line)
        return rid

    def wait(self, pred, timeout=60.0):
        deadline = time.monotonic() + timeout
        with self.wire.cv:
            while True:
                hit = next((m for m in self.wire.messages if pred(m)), None)
                if hit is not None:
                    return hit
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"timed out; messages so far: {self.wire.messages[-8:]}")
                self.wire.cv.wait(left)

    def reply(self, rid, timeout=60.0):
        return self.wait(lambda m: m.get("id") == rid, timeout)

    def call(self, cmd, **args):
        return self.reply(self.send(cmd, **args))

    def ok(self, cmd, **args):
        reply = self.call(cmd, **args)
        assert reply["ok"], reply
        return reply["result"]

    def err(self, cmd, code, **args):
        reply = self.call(cmd, **args)
        assert not reply["ok"] and reply["code"] == code, reply
        assert reply["error"], reply
        return reply

    def until(self, cond, timeout=30.0):
        deadline = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > deadline:
                raise AssertionError("timed out waiting for a condition")
            time.sleep(0.01)

    def event(self, name, **fields):
        return self.wait(lambda m: m.get("event") == name and all(m.get(k) == v for k, v in fields.items()))

    def events(self, name):
        return [m for m in self.messages if m.get("event") == name]

    def finish(self):
        if self.feed:
            self.feed.close()
            self.thread.join(20)
        self.svc.shutdown()


def tidy(d: Path):
    for f in d.glob("*.cast.*"):
        f.unlink(missing_ok=True)


class ServiceCase(unittest.TestCase):
    """Makes a Harness per test and stops it, whatever the test did."""

    def harness(self, **kw) -> Harness:
        h = Harness(**kw)
        self.addCleanup(h.finish)
        return h


# ================================================================ pieces

class Cleaning(unittest.TestCase):
    def test_non_finite_numbers_become_null_everywhere(self):
        got = service.clean({"a": NAN, "b": [INF, -INF, 1.5], "c": {"d": (NAN,)}, "e": 3, "f": True, "g": "x"})
        self.assertEqual(got, {"a": None, "b": [None, None, 1.5], "c": {"d": [None]}, "e": 3, "f": True, "g": "x"})

    def test_a_lone_surrogate_in_a_file_name_cannot_break_the_line(self):
        got = service.clean({"name": "bad\udcff.mkv"})["name"]
        got.encode("utf-8")
        self.assertTrue(got.startswith("bad") and got.endswith(".mkv"))

    def test_the_writer_emits_strict_json_lines(self):
        buf = io.BytesIO()
        service.LineWriter(buf)({"event": "player", "position": NAN, "text": "≈ 5 s\nnew line", "x": INF})
        data = buf.getvalue()
        self.assertTrue(data.endswith(b"\n") and data.count(b"\n") == 1)
        self.assertEqual(json.loads(data.decode("utf-8"), parse_constant=_no_constant),
                         {"event": "player", "position": None, "text": "≈ 5 s\nnew line", "x": None})

    def test_a_closed_pipe_drops_the_writes_instead_of_raising(self):
        class Broken:
            def write(self, data):
                raise BrokenPipeError

            def flush(self):
                pass

        writer = service.LineWriter(Broken())
        writer({"a": 1})
        writer({"a": 2})
        self.assertTrue(writer.closed)

    def test_a_message_that_cannot_be_encoded_is_dropped_not_fatal(self):
        buf = io.BytesIO()
        writer = service.LineWriter(buf)
        with mock.patch.object(service.json, "dumps", side_effect=ValueError("no")), \
                contextlib.redirect_stderr(io.StringIO()) as log:
            writer({"a": 1})
        self.assertIn("could not encode", log.getvalue())
        writer({"a": 2})
        self.assertEqual(json.loads(buf.getvalue()), {"a": 2})


class Clock:
    def __init__(self):
        self.now, self.sent = 0.0, []

    def clock(self):
        return self.now

    def send(self, message):
        self.sent.append(message)


class Bars(unittest.TestCase):
    def bar(self, total=100.0):
        stub = Clock()
        job = service.Job("convert", 1, stub)
        return stub, job, service.Bar(stub, job, "Encoding", total)

    def test_at_most_four_events_a_second_and_a_last_one(self):
        stub, _, bar = self.bar()
        for i in range(1, 101):  # 10 s of media in one second of wall time, 100 updates
            stub.now = i * 0.01
            bar.update(i / 10)
        n = len(stub.sent)
        self.assertTrue(4 <= n <= 5, n)
        bar.finish()
        self.assertEqual(stub.sent[-1], {"event": "progress_end", "label": "Encoding", "status": "finished"})
        last = stub.sent[-2]
        self.assertEqual((last["event"], last["done"], last["fraction"]), ("progress", 100.0, 1.0))

    def test_the_first_update_goes_out_at_once_and_has_no_speed_yet(self):
        stub, _, bar = self.bar()
        stub.now = 0.05
        bar.update(1.0)
        self.assertEqual(len(stub.sent), 1)
        self.assertIsNone(stub.sent[0]["speed"])
        self.assertIsNone(stub.sent[0]["eta"])

    def test_speed_is_media_seconds_per_wall_second_and_eta_follows(self):
        stub, _, bar = self.bar(total=1000.0)
        for t in range(1, 21):  # 8 x real time
            stub.now = float(t)
            bar.update(8.0 * t)
        event = stub.sent[-1]
        self.assertAlmostEqual(event["speed"], 8.0)
        self.assertAlmostEqual(event["eta"], (1000.0 - 160.0) / 8.0)
        self.assertAlmostEqual(event["fraction"], 0.16)

    def test_speed_follows_recent_progress_not_the_whole_run(self):
        stub, _, bar = self.bar(total=10_000.0)
        done = 0.0
        for t in range(1, 41):
            stub.now = float(t)
            done += 2.0 if t <= 20 else 10.0
            bar.update(done)
        self.assertAlmostEqual(stub.sent[-1]["speed"], 10.0)

    def test_the_extra_text_is_whatever_the_engine_set(self):
        stub, _, bar = self.bar()
        bar.extra = "412 MB"
        stub.now = 1.0
        bar.update(5)
        self.assertEqual(stub.sent[0]["extra"], "412 MB")

    def test_a_stalled_or_zero_total_bar_has_no_speed_and_no_division_by_zero(self):
        stub, _, bar = self.bar(total=0.0)
        stub.now = 1.0
        bar.update(0.0)
        self.assertEqual((stub.sent[0]["fraction"], stub.sent[0]["speed"], stub.sent[0]["eta"]), (0.0, None, None))

    def test_abort_says_aborted(self):
        stub, _, bar = self.bar()
        bar.abort()
        self.assertEqual(stub.sent, [{"event": "progress_end", "label": "Encoding", "status": "aborted"}])

    def test_update_raises_a_base_exception_once_cancelled(self):
        stub, job, bar = self.bar()
        job.cancel()
        self.assertTrue(issubclass(service.Cancelled, BaseException) and not issubclass(service.Cancelled, Exception))
        with self.assertRaises(service.Cancelled):
            bar.update(1.0)
        self.assertEqual(stub.sent, [])

    def test_a_hook_registered_after_the_cancel_still_runs(self):
        _, job, _ = self.bar()
        job.cancel()
        ran = []
        job.on_cancel(lambda: ran.append(1))
        self.assertEqual(ran, [1])


class Rows(unittest.TestCase):
    """The player's rows say what the terminal panel says, with its thresholds."""

    def snap(self, **kw):
        return Snapshot(**kw)

    def test_buffer_words_and_rounding(self):
        cases = [(3.0, "≈ 3 s", "critical"), (4.6, "≈ 5 s", "critical"), (5.0, "≈ 5 s", "low"), (9.4, "≈ 9 s", "low"),
                 (12.0, "≈ 10 s", "low"), (14.9, "≈ 15 s", "low"), (15.0, "≈ 15 s", "comfortable"),
                 (56.0, "≈ 55 s", "comfortable")]
        for secs, text, word in cases:
            with self.subTest(secs):
                self.assertEqual(service.buffer_info(self.snap(buffer_s=secs)), {"seconds": secs, "text": text, "word": word})

    def test_a_refilling_buffer_says_so_whatever_its_size(self):
        self.assertEqual(service.buffer_info(self.snap(buffer_s=2.0, refilling=True))["word"], "refilling")

    def test_buffer_is_none_when_unknown_or_not_a_number(self):
        for snap in (None, self.snap(), self.snap(buffer_s=NAN), self.snap(buffer_s=INF)):
            self.assertIsNone(service.buffer_info(snap))

    def test_link_text_and_verdict(self):
        snap = self.snap(delivered_mbps=1.0, needed_mbps=0.7, rtt_ms=12.0, buffer_s=56.0)
        self.assertEqual(service.link_info(snap), {"text": "1.0 Mbit/s (needs 0.7) · 12 ms", "verdict": "good"})
        snap = self.snap(delivered_mbps=0.3, retx_pct=6.0, tv_state="BUFFERING")
        self.assertEqual(service.link_info(snap), {"text": "0.3 Mbit/s · 6.0% retransmits", "verdict": "poor"})
        self.assertEqual(service.link_info(self.snap(rtt_ms=300.0, buffer_s=40.0))["verdict"], "fair")
        self.assertEqual(service.link_info(self.snap(rtt_ms=9.0, buffer_s=2.0, refilling=True))["verdict"], "refilling")

    def test_link_is_none_with_nothing_to_show_and_skips_non_finite_readings(self):
        self.assertIsNone(service.link_info(None))
        self.assertIsNone(service.link_info(self.snap(buffer_s=30.0)))
        self.assertIsNone(service.link_info(self.snap(delivered_mbps=NAN, rtt_ms=INF, retx_pct=-INF)))
        self.assertEqual(service.link_info(self.snap(delivered_mbps=NAN, rtt_ms=20.0))["text"], "20 ms")

    def test_encoder_text_matches_the_terminal(self):
        got = service.encoder_info(Status(2480.0, 8.4, False), 1460.0)
        self.assertEqual(got, {"frontier": 2480.0, "speed": 8.4, "ahead": 1020.0, "slow": False,
                               "text": "encoded to 41:20 (8.4x)  17 min ahead"})
        got = service.encoder_info(Status(100.0, None, True), 70.0)
        self.assertEqual(got["text"], "encoded to 01:40  30 s ahead  slow: the picture may stall")
        self.assertTrue(got["slow"])
        self.assertEqual(service.encoder_info(Status(10.0, 2.0, False), 500.0)["ahead"], 0.0)

    def test_encoder_is_none_without_status_and_cleans_odd_numbers(self):
        self.assertIsNone(service.encoder_info(None, 0.0))
        self.assertIsNone(service.encoder_info(Status(NAN, 1.0, False), 0.0))
        got = service.encoder_info(Status(60.0, INF, False), NAN)
        self.assertIsNone(got["speed"])
        self.assertEqual(got["ahead"], 0.0)


class SharedHelpers(unittest.TestCase):
    """What moved from the wizard into the engine, so that both front ends say the same thing."""

    def test_the_wizards_names_still_work(self):
        from castmymovie import ui
        self.assertIs(ui.PRESETS, engine.PRESETS)
        self.assertEqual([p[0] for p in engine.PRESETS], ["Weak Wi-Fi", "Good Wi-Fi", "Great Wi-Fi", "Original"])
        self.assertEqual(engine.PRESET_KEYS, ("weak", "good", "great", "original"))

    def test_preview_wording(self):
        def preview(**plan):
            return engine.preview(engine.Analysis([], engine.Plan(**plan), 6.0, 0.0, 0.0, None))
        self.assertEqual(preview(), "ready as is")
        self.assertEqual(preview(remux=True), "instant remux")
        self.assertEqual(preview(audio="encode"), "remux + audio")
        self.assertEqual(preview(video="encode"), "re-encode (slow)")

    def test_limit_text_and_labels(self):
        self.assertEqual(engine.limit_text(6.0), "6 Mbit/s")
        self.assertEqual(engine.limit_text(12.5), "12.5 Mbit/s")
        self.assertEqual(engine.limit_text(engine.NO_CAP_MBPS), "no cap")
        audio = {"index": 2, "codec_name": "aac", "channel_layout": "5.1(side)", "tags": {"language": "fre", "title": "Dub"}}
        self.assertEqual(engine.audio_label(audio), "#2  fre  AAC 5.1(side)  (Dub)")
        self.assertEqual(engine.audio_label({"index": 1, "channel_layout": "stereo"}), "#1  und  UNKNOWN stereo")
        subs = [engine.Subtitle("eng", index=3), engine.Subtitle("fra", file=Path("a.srt")), engine.Subtitle("deu", file=Path("b.srt"))]
        self.assertEqual(engine.subtitle_summary(subs), "1 in the movie (eng) · 2 files next to it")
        self.assertEqual(engine.subtitle_summary([]), "none")

    def test_the_service_does_not_pull_in_the_terminal_libraries(self):
        code = ("import sys; import castmymovie.service; "
                "bad = [m for m in ('castmymovie.ui', 'rich', 'questionary', 'prompt_toolkit') if m in sys.modules]; "
                "sys.exit(1 if bad else 0)")
        done = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(REPO)},
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


# ================================================================ the protocol

class Requests(ServiceCase):
    def test_bad_lines_are_answered_never_fatal(self):
        h = self.harness()
        for line in ("", "   "):
            h.svc.handle_line(line)
        self.assertEqual(h.messages, [], "a blank line is not a request")
        for line in ("not json", "[1, 2]", "42", '"hello"', "{", b"\xff\xfe\x00"):
            h.svc.handle_line(line)
        replies = h.messages
        self.assertEqual(len(replies), 6)
        for r in replies:
            self.assertEqual((r["ok"], r["code"]), (False, "bad_request"))
            self.assertNotIn("id", r)
        self.assertEqual(h.ok("hello")["version"], __version__)  # and it is still working

    def test_a_request_without_a_usable_id_gets_no_id_back(self):
        h = self.harness()
        for line in ('{"cmd": "hello"}', '{"id": 0, "cmd": "hello"}', '{"id": -3, "cmd": "hello"}',
                     '{"id": "7", "cmd": "hello"}', '{"id": 7.5, "cmd": "hello"}', '{"id": true, "cmd": "hello"}',
                     '{"id": null, "cmd": "hello"}'):
            h.svc.handle_line(line)
        self.assertEqual(len(h.messages), 7)
        for r in h.messages:
            self.assertEqual((r["ok"], r["code"]), (False, "bad_request"))
            self.assertNotIn("id", r)

    def test_unknown_or_missing_command_is_bad_request_with_the_id(self):
        h = self.harness()
        for line, rid in (('{"id": 5, "cmd": "launch_missiles"}', 5), ('{"id": 6}', 6), ('{"id": 7, "cmd": 12}', 7),
                          ('{"id": 8, "cmd": "__class__"}', 8), ('{"id": 9, "cmd": "cmd_hello"}', 9)):
            h.svc.handle_line(line)
            r = h.reply(rid)
            self.assertEqual((r["ok"], r["code"]), (False, "bad_request"))
            self.assertTrue(r["error"])
        self.assertIn("launch_missiles", h.reply(5)["error"])

    def test_every_reply_is_exactly_one_line_with_ok_and_the_id(self):
        h = self.harness()
        r = h.call("hello")
        self.assertEqual(set(r), {"id", "ok", "result"})
        r = h.call("options")
        self.assertEqual(set(r), {"id", "ok", "code", "error"})

    def test_hello_and_ready_say_what_is_installed(self):
        h = self.harness()
        env = h.ok("hello")
        self.assertEqual(set(env), {"version", "python", "ffmpeg", "ffmpeg_path", "ffprobe_path"})
        self.assertEqual(env["version"], __version__)
        with mock.patch.object(service.shutil, "which", side_effect=lambda n: "/x/ffmpeg" if n == "ffmpeg" else None):
            env = h.ok("hello")
        self.assertEqual((env["ffmpeg"], env["ffmpeg_path"], env["ffprobe_path"]), (False, None, None))
        with mock.patch.object(service.shutil, "which", side_effect=lambda n: f"/x/{n}"):
            env = h.ok("hello")
        self.assertEqual((env["ffmpeg"], env["ffmpeg_path"], env["ffprobe_path"]), (True, "/x/ffmpeg", "/x/ffprobe"))

    def test_serve_says_ready_first_then_answers_until_quit(self):
        h = self.harness()
        lines = [json.dumps({"id": 1, "cmd": "hello"}), "garbage", json.dumps({"id": 2, "cmd": "quit"}),
                 json.dumps({"id": 3, "cmd": "hello"})]
        self.assertEqual(h.svc.serve(lines), 0)
        first = h.messages[0]
        self.assertEqual(first["event"], "ready")
        self.assertEqual(first["version"], __version__)
        self.assertEqual(h.reply(2), {"id": 2, "ok": True, "result": {}})
        self.assertEqual([m.get("id") for m in h.messages if "id" in m], [1, 2], "nothing after quit is read")
        self.assertTrue(h.svc._closed)

    def test_a_huge_whole_number_is_a_bad_request_not_an_internal_error(self):
        h = self.harness()
        big = "1" + "0" * 400
        self.assertFalse(service._finite(10 ** 400))
        self.assertFalse(service._finite(-10 ** 400))
        self.assertIsNone(service.buffer_info(Snapshot(buffer_s=10 ** 400)))
        for cmd, field in (("seek_by", "delta"), ("seek_to", "seconds"), ("discover", "timeout"),
                           ("cast_start", "start")):
            for sign in ("", "-"):
                extra = ', "receiver_id": "a1b2c3"' if cmd == "cast_start" else ""
                h.svc.handle_line('{"id": 41, "cmd": "%s", "%s": %s%s%s}' % (cmd, field, sign, big, extra))
                r = h.reply(41)
                self.assertEqual((r["ok"], r["code"]), (False, "bad_request"), (cmd, sign, r))
                h.wire.messages.clear()
        h.svc.handle_line('{"id": 42, "cmd": "hello", "x": %s}' % big)
        self.assertTrue(h.reply(42)["ok"], "and it is not an error where the number is not used")

    def test_ready_matches_hello(self):
        h = self.harness()
        h.svc.serve([])
        ready = dict(h.messages[0])
        ready.pop("event")
        self.assertEqual(ready, h.svc.environment())

    def test_commands_are_not_mixed_up_by_their_arguments(self):
        h = self.harness()
        h.err("scan", "bad_request")                                   # no path
        h.err("scan", "bad_request", path=5)
        h.err("scan", "bad_request", path="")
        self.assertEqual(h.err("scan", "bad_request", path="/no/such/file.mkv")["error"][:19], "That is not a file:")
        h.err("scan", "bad_request", path=str(tempfile.gettempdir()))  # a folder


class Ordering(ServiceCase):
    def test_steps_out_of_order_are_bad_request_not_a_crash(self):
        h = self.harness()
        self.assertEqual(h.err("options", "bad_request")["error"], "Choose a movie first.")
        h.err("analyze", "bad_request", max_mbps=6)
        h.err("convert", "bad_request")
        h.err("prepare_stream", "bad_request")
        h.err("cast_start", "bad_request", receiver_id="x")
        self.assertEqual(h.messages[-1]["ok"], False)

    def test_player_commands_without_a_cast_are_no_cast(self):
        h = self.harness()
        h.err("toggle_pause", "no_cast")
        h.err("seek_by", "no_cast", delta=10)
        h.err("seek_to", "no_cast", seconds=10)
        h.err("cast_stop", "no_cast")

    def test_cancel_with_nothing_running_and_close_movie_with_nothing_open(self):
        h = self.harness()
        self.assertEqual(h.ok("cancel"), {"cancelled": False})
        self.assertEqual(h.ok("close_movie"), {})

    def test_quit_replies_and_flags_the_loop(self):
        h = self.harness()
        self.assertEqual(h.ok("quit"), {})
        self.assertTrue(h.svc._quit.is_set())


class Finding(ServiceCase):
    def home(self, *folders):
        d = Path(tempfile.mkdtemp(prefix="cmm-home-"))
        self.addCleanup(shutil.rmtree, d, True)
        for f in folders:
            (d / f).mkdir(parents=True)
        return d

    def test_it_searches_the_four_folders_that_exist_and_never_the_working_directory(self):
        home, elsewhere = self.home("Downloads", "Movies", "Documents"), self.home()
        calls = []
        h = self.harness(home=home, find_videos=lambda roots: calls.append(list(roots)) or [])
        old = os.getcwd()
        os.chdir(elsewhere)
        self.addCleanup(os.chdir, old)
        self.assertEqual(h.ok("find_movies"), {"movies": []})
        self.assertEqual(calls, [[home / "Downloads", home / "Movies", home / "Documents"]])
        self.assertNotIn(elsewhere, calls[0])

    def test_with_no_folder_at_all_the_roots_are_empty_not_the_cwd(self):
        calls = []
        h = self.harness(home=self.home(), find_videos=lambda roots: calls.append(list(roots)) or [])
        h.ok("find_movies")
        self.assertEqual(calls, [[]])

    def test_the_default_finder_is_given_the_roots(self):
        home = self.home("Movies")
        with mock.patch.object(finder, "find_videos", return_value=[]) as fv:
            h = Harness(home=home, find_videos=finder.find_videos)
            self.addCleanup(h.finish)
            h.ok("find_movies")
        fv.assert_called_once_with([home / "Movies"])

    def test_a_movie_is_described_for_the_list(self):
        home = self.home("Movies", "Downloads/sub")
        a, b = home / "Movies" / "My Movie (2020).mp4", home / "Downloads" / "sub" / "B.mkv"
        (home / "Movies" / "My Movie (2020).cast.mp4").write_bytes(b"x")
        found = [finder.Found(a, 2_110_000_000, 1765000000.0), finder.Found(b, 80_000_000, 1.0),
                 finder.Found(Path("/elsewhere/C.mkv"), 5, 2.0)]
        h = self.harness(home=home, find_videos=lambda roots: found)
        movies = h.ok("find_movies")["movies"]
        self.assertEqual(movies[0], {"path": str(a), "name": "My Movie (2020).mp4", "size": 2110000000,
                                     "size_text": "2.11 GB", "folder": "~/Movies", "mtime": 1765000000.0,
                                     "converted": True})
        self.assertEqual((movies[1]["folder"], movies[1]["size_text"], movies[1]["converted"]), ("~/Downloads/sub", "80 MB", False))
        self.assertEqual(movies[2]["folder"], "/elsewhere")
        self.assertEqual([m["name"] for m in movies], ["My Movie (2020).mp4", "B.mkv", "C.mkv"], "the finder's order is kept")

    def test_a_folder_that_is_the_home_is_a_tilde(self):
        home = self.home()
        h = self.harness(home=home, find_videos=lambda roots: [finder.Found(home / "X.mkv", 1, 1.0)])
        self.assertEqual(h.ok("find_movies")["movies"][0]["folder"], "~")


class Discovery(ServiceCase):
    def test_discover_lists_receivers_and_remembers_them(self):
        seen = []
        h = self.harness(discover=lambda timeout: seen.append(timeout) or [TV, TV2])
        got = h.ok("discover")["receivers"]
        self.assertEqual(seen, [4.0])
        self.assertEqual(got[0], {"id": "a1b2c3", "name": "Living Room TV", "model": "Google TV", "host": "192.168.8.63",
                                  "port": 8009, "label": "Living Room TV  (Google TV, 192.168.8.63)"})
        self.assertEqual(got[1]["id"], "192.168.8.70", "no uid: the host is the id")
        self.assertEqual(set(h.svc._receivers), {"a1b2c3", "192.168.8.70"})

    def test_the_timeout_is_taken_checked_and_capped(self):
        seen = []
        h = self.harness(discover=lambda timeout: seen.append(timeout) or [])
        h.ok("discover", timeout=1.5)
        h.ok("discover", timeout=9999)
        self.assertEqual(seen, [1.5, service.MAX_DISCOVER_TIMEOUT])
        for bad in (0, -1, "4", True, NAN):
            h.err("discover", "bad_request", timeout=bad)

    def test_a_search_failure_is_a_cast_error(self):
        def broken(timeout):
            raise engine.CastError("the 'zeroconf' package is missing (pip install zeroconf)")
        h = self.harness(discover=broken)
        self.assertIn("zeroconf", h.err("discover", "cast_error")["error"])

    def test_receiver_from_ip(self):
        h = self.harness()
        got = h.ok("receiver_from_ip", ip="192.168.1.20")["receiver"]
        self.assertEqual(got, {"id": "192.168.1.20", "name": "192.168.1.20", "model": "", "host": "192.168.1.20",
                               "port": 8009, "label": "192.168.1.20  (192.168.1.20)"})
        self.assertIn("192.168.1.20", h.svc._receivers)

    def test_a_public_or_odd_address_is_bad_ip_with_the_wizards_words(self):
        h = self.harness()
        for ip in ("8.8.8.8", "tv.local", "", "010.0.0.1", "192.168.1", " 8.8.8.8 "):
            r = h.err("receiver_from_ip", "bad_ip", ip=ip)
            self.assertIn("is not an address on your home network", r["error"])
        h.err("receiver_from_ip", "bad_request")
        h.err("receiver_from_ip", "bad_request", ip=5)

    def test_discovery_runs_while_a_job_runs(self):
        h = self.harness()
        gate = threading.Event()
        def scan(*a, **k):
            gate.wait(10)
            raise engine.CastError("stopped")

        with mock.patch.object(engine, "scan", scan):
            rid = h.send("scan", path=__file__)
            self.assertEqual(len(h.ok("discover")["receivers"]), 2)
            h.ok("hello")
            gate.set()
            h.reply(rid)


# ================================================================ with real movies

@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Movies(ServiceCase):
    @classmethod
    def setUpClass(cls):
        cls.d = fixtures()

    def tearDown(self):
        tidy(self.d)

    def scan(self, h, name):
        return h.ok("scan", path=str(self.d / name))

    def prepare(self, h, name="good.mp4", mbps=6.0, **choices):
        self.scan(h, name)
        h.ok("analyze", max_mbps=mbps, **choices)
        return h.ok("convert")


class Scanning(Movies):
    def test_scan_describes_the_movie(self):
        h = self.harness()
        got = self.scan(h, "plain.mkv")
        self.assertEqual(got["path"], str(self.d / "plain.mkv"))
        self.assertEqual((got["name"], got["size_text"]), ("plain.mkv", engine.fmt_size(got["size"])))
        self.assertAlmostEqual(got["duration"], 6.0, delta=0.1)
        self.assertEqual(got["duration_text"], "00:06")
        self.assertEqual(got["video"], {"codec": "H264", "width": 640, "height": 360, "fps": 24.0,
                                        "text": "H264 640×360  24 fps"})
        self.assertEqual(len(got["audios"]), 1)
        self.assertEqual(got["default_audio"], got["audios"][0]["index"])
        self.assertTrue(got["audios"][0]["label"].startswith("#1  und  AAC"))
        self.assertEqual(set(got["bitrate"]), {"avg_mbps", "peak_mbps"})
        self.assertGreater(got["bitrate"]["peak_mbps"], 0)
        self.assertEqual((got["subtitles"], got["subtitle_summary"]), ([], "none"))
        self.assertEqual((got["output_path"], got["output_exists"]), (str(self.d / "plain.cast.mp4"), False))

    def test_scan_progress_is_the_analyzing_bar(self):
        h = self.harness()
        self.scan(h, "good.mp4")
        progress = h.events("progress")
        self.assertTrue(progress and {p["label"] for p in progress} == {"Analyzing"})
        self.assertEqual(progress[-1]["fraction"], 1.0)
        self.assertEqual(h.events("progress_end"), [{"event": "progress_end", "label": "Analyzing", "status": "finished"}])

    def test_every_audio_track_is_listed_with_the_default_picked_as_the_wizard_does(self):
        h = self.harness()
        got = self.scan(h, "dual.mkv")
        self.assertEqual([a["lang"] for a in got["audios"]], ["eng", "fra"])
        self.assertEqual([a["index"] for a in got["audios"]], [1, 2])
        self.assertEqual(got["default_audio"], 1)
        self.assertEqual(got["audios"][1]["label"], "#2  fra  AAC mono")

    def test_subtitles_get_ids_kinds_and_a_summary(self):
        h = self.harness()
        got = self.scan(h, "subs.mkv")   # a track, and subs.srt next to it
        track, file = got["subtitles"]
        self.assertEqual(track, {"id": 0, "label": "eng  in the movie (track #2)", "lang": "eng", "kind": "track", "file": None})
        self.assertEqual((file["id"], file["kind"], file["file"]), (1, "file", str(self.d / "subs.srt")))
        self.assertEqual(file["label"], "und  subs.srt")
        self.assertEqual(got["subtitle_summary"], "1 in the movie (eng) · 1 file next to it")

    def test_an_existing_output_is_reported(self):
        (self.d / "plain.cast.mp4").write_bytes(b"x")
        h = self.harness()
        self.assertTrue(self.scan(h, "plain.mkv")["output_exists"])

    def test_a_file_that_is_not_a_movie_is_a_cast_error(self):
        h = self.harness()
        junk = self.d / "Not a movie.mkv"
        self.addCleanup(junk.unlink, True)
        junk.write_text("this is not a movie")
        r = h.err("scan", "cast_error", path=str(junk))
        self.assertIn("ffprobe could not read", r["error"])
        h.err("options", "bad_request")

    def test_a_new_scan_forgets_the_previous_movie(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        self.scan(h, "good.mp4")
        h.err("convert", "bad_request")   # the analysis was of the other movie
        self.assertEqual(h.svc._scan.path.name, "good.mp4")

    def test_a_bad_path_keeps_the_movie_that_is_open(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.err("scan", "bad_request", path="/no/such.mkv")
        h.ok("options")

    def test_a_tilde_path_is_expanded(self):
        h = self.harness()
        h.err("scan", "bad_request", path="~/definitely/not/here.mkv")


class Options(Movies):
    def test_every_preset_says_what_it_would_do(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        got = h.ok("options", audio_index=None, force_h264=False)
        self.assertFalse(got["hevc_question"])
        self.assertEqual([p["key"] for p in got["presets"]], ["weak", "good", "great", "original"])
        weak, _, _, original = got["presets"]
        self.assertEqual(weak, {"key": "weak", "name": "Weak Wi-Fi", "mbps": 6.0, "limit_text": "6 Mbit/s",
                                "who": "2.4 GHz or far from the router (safest)", "preview": "instant remux", "mode": "remux"})
        self.assertEqual((original["mbps"], original["limit_text"], original["name"]), (1000.0, "no cap", "Original"))
        self.assertEqual([(p["name"], p["mbps"], p["who"]) for p in got["presets"]], list(engine.PRESETS))

    def test_previews_follow_the_movie(self):
        h = self.harness()
        for name, previews in (("good.mp4", ["ready as is"] * 4), ("plain.mkv", ["instant remux"] * 4),
                               ("uhd.mkv", ["re-encode (slow)"] * 4)):
            with self.subTest(name):
                self.scan(h, name)
                self.assertEqual([p["preview"] for p in h.ok("options")["presets"]], previews)
        self.scan(h, "burst.mkv")   # a quality cap decides what the video needs
        got = h.ok("options")["presets"]
        self.assertEqual((got[0]["preview"], got[3]["preview"]), ("re-encode (slow)", "instant remux"))

    def test_the_hevc_question_is_asked_when_the_wizard_would_ask_it(self):
        h = self.harness()
        for name, asked in (("hevc_ac3.mkv", True), ("plain.mkv", False), ("good.mp4", False)):
            with self.subTest(name):
                self.scan(h, name)
                self.assertEqual(h.ok("options")["hevc_question"], asked)
        self.scan(h, "hevc_ac3.mkv")
        self.assertTrue(h.ok("options", force_h264=True)["hevc_question"], "the question does not depend on the answer")

    def test_the_audio_choice_reaches_the_analysis(self):
        h = self.harness()
        self.scan(h, "dual_aac.mp4")
        with mock.patch.object(engine, "analyze", wraps=engine.analyze) as an:
            h.ok("options", audio_index=2)
        self.assertTrue(an.call_args_list and all(c.kwargs["audio_index"] == 2 for c in an.call_args_list))

    def test_bad_arguments(self):
        h = self.harness()
        self.scan(h, "dual.mkv")
        h.err("options", "bad_request", audio_index=7)
        h.err("options", "bad_request", audio_index="1")
        h.err("options", "bad_request", audio_index=1.5)
        h.err("options", "bad_request", audio_index=True)
        h.err("options", "bad_request", force_h264="yes")
        h.ok("options")   # both are optional


class Analyzing(Movies):
    def test_a_huge_max_mbps_is_a_bad_request(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.err("analyze", "bad_request", max_mbps=10 ** 400)
        h.err("analyze", "bad_request", max_mbps=-10 ** 400)
        h.ok("analyze", max_mbps=6)

    def test_analysis_result(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        got = h.ok("analyze", audio_index=None, force_h264=False, max_mbps=6, subtitle_id=None)
        self.assertEqual(got["plan"], {"mode": "remux", "video": "copy", "audio": "copy", "changes": True,
                                       "steps": ["MKV → MP4"], "preview": "instant remux"})
        self.assertEqual([c["name"] for c in got["checks"]][:2], ["Container", "Video codec"])
        container = got["checks"][0]
        self.assertEqual((container["ok"], container["detail"]), (False, "MKV is not supported by Chrome/Cast (needs MP4)"))
        self.assertFalse(got["can_stream"])
        self.assertEqual((got["output_path"], got["output_exists"]), (str(self.d / "plain.cast.mp4"), False))

    def test_check_oks_are_true_false_or_null(self):
        h = self.harness()
        self.scan(h, "hdr.mkv")
        oks = {c["ok"] for c in h.ok("analyze", max_mbps=6)["checks"]}
        self.assertTrue(oks <= {True, False, None})
        self.assertIn(False, oks)

    def test_can_stream_only_when_the_video_is_re_encoded(self):
        h = self.harness()
        for name, can in (("good.mp4", False), ("plain.mkv", False), ("uhd.mkv", True), ("odd.avi", True)):
            with self.subTest(name):
                self.scan(h, name)
                got = h.ok("analyze", max_mbps=6)
                self.assertEqual((got["can_stream"], got["plan"]["video"] == "encode"), (can, can))

    def test_as_is_plan(self):
        h = self.harness()
        self.scan(h, "good.mp4")
        got = h.ok("analyze", max_mbps=6)
        self.assertEqual((got["plan"]["mode"], got["plan"]["changes"], got["plan"]["steps"]), ("as-is", False, []))

    def test_the_choices_are_what_engine_analyze_receives(self):
        h = self.harness()
        self.scan(h, "subs.mkv")
        with mock.patch.object(engine, "analyze", wraps=engine.analyze) as an:
            h.ok("analyze", audio_index=1, force_h264=True, max_mbps=8.5, subtitle_id=1)
            h.ok("analyze", max_mbps=6, subtitle_id=0)
            h.ok("analyze", max_mbps=6)
        (c1, c2, c3) = an.call_args_list
        self.assertEqual(c1.args[1:], (8.5,))
        self.assertEqual((c1.kwargs["force_h264"], c1.kwargs["audio_index"]), (True, 1))
        sub = c1.kwargs["subtitles"]
        self.assertEqual(len(sub), 1)
        self.assertEqual(sub[0].file, self.d / "subs.srt")   # id 1 is the file
        self.assertEqual((c2.kwargs["subtitles"][0].index, c2.kwargs["subtitles"][0].file), (2, None))
        self.assertEqual(c3.kwargs["subtitles"], [])
        self.assertEqual((c3.kwargs["force_h264"], c3.kwargs["audio_index"]), (False, None))

    def test_the_chosen_subtitles_are_exported_by_convert(self):
        h = self.harness()
        self.scan(h, "subs.mkv")
        h.ok("analyze", max_mbps=6, subtitle_id=0)
        got = h.ok("convert")
        self.assertEqual(got["subtitles"], [{"path": str(self.d / "subs.cast.eng.vtt"), "name": "subs.cast.eng.vtt"}])
        self.assertIsNone(got["subtitle_failed"])
        self.assertTrue((self.d / "subs.cast.eng.vtt").exists())

    def test_no_subtitle_chosen_exports_none(self):
        h = self.harness()
        self.scan(h, "subs.mkv")
        h.ok("analyze", max_mbps=6, subtitle_id=None)
        self.assertEqual(h.ok("convert")["subtitles"], [])
        self.assertEqual(list(self.d.glob("subs.cast.*.vtt")), [])

    def test_subtitles_that_cannot_be_converted_are_reported_by_label(self):
        h = self.harness()
        self.scan(h, "subs.mkv")
        h.ok("analyze", max_mbps=6, subtitle_id=0)
        with mock.patch.object(engine, "export_subtitles", return_value=[]):
            got = h.ok("convert", existing="overwrite")
        self.assertEqual((got["subtitles"], got["subtitle_failed"]), ([], "eng  in the movie (track #2)"))

    def test_bad_arguments(self):
        h = self.harness()
        self.scan(h, "subs.mkv")
        h.err("analyze", "bad_request")                                   # max_mbps is required
        for bad in (0, -5, "6", None, True, NAN, [6]):
            h.err("analyze", "bad_request", max_mbps=bad)
        h.err("analyze", "bad_request", max_mbps=6, subtitle_id=2)
        h.err("analyze", "bad_request", max_mbps=6, subtitle_id=-1)
        h.err("analyze", "bad_request", max_mbps=6, subtitle_id="0")
        h.err("analyze", "bad_request", max_mbps=6, audio_index=9)
        h.err("analyze", "bad_request", max_mbps=6, force_h264=1)
        h.err("convert", "bad_request")   # none of the failed attempts left an analysis behind

    def test_a_non_finite_max_mbps_sent_as_a_json_constant_is_refused(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.svc.handle_line('{"id": 99, "cmd": "analyze", "max_mbps": Infinity}')
        self.assertEqual(h.reply(99)["code"], "bad_request")


class Converting(Movies):
    def test_a_remux_reports_its_bars_and_the_verification(self):
        h = self.harness()
        got = self.prepare(h, "plain.mkv")
        self.assertEqual((got["kind"], got["name"], got["converted"], got["as_is"]), ("file", "plain.cast.mp4", True, False))
        self.assertEqual(got["video"], str(self.d / "plain.cast.mp4"))
        self.assertTrue((self.d / "plain.cast.mp4").exists())
        self.assertEqual((got["size_text"], got["duration_text"]), (engine.fmt_size((self.d / "plain.cast.mp4").stat().st_size), "00:06"))
        self.assertAlmostEqual(got["duration"], 6.0, delta=0.1)
        self.assertEqual(got["seconds_text"], engine.fmt_dur(got["seconds"]))
        v = got["verification"]
        self.assertEqual((v["ok"], v["problems"]), (True, []))
        self.assertTrue(v["verdict"].startswith("peak ") and "limit 6" in v["verdict"])
        self.assertGreater(v["decode_speed"], 0)
        self.assertEqual((got["subtitles"], got["subtitle_failed"]), ([], None))
        ends = [(e["label"], e["status"]) for e in h.events("progress_end")]
        self.assertEqual(ends, [("Analyzing", "finished"), ("Remuxing", "finished"), ("Verifying", "finished")])
        for label in ("Remuxing", "Verifying"):
            self.assertEqual([p for p in h.events("progress") if p["label"] == label][-1]["fraction"], 1.0)

    def test_a_movie_that_plays_as_it_is_is_not_converted(self):
        h = self.harness()
        got = self.prepare(h, "good.mp4")
        self.assertEqual((got["video"], got["as_is"], got["converted"], got["verification"]),
                         (str(self.d / "good.mp4"), True, False, None))
        self.assertFalse((self.d / "good.cast.mp4").exists())

    def test_an_existing_output_is_asked_about_then_used_or_overwritten(self):
        h = self.harness()
        self.prepare(h, "plain.mkv")
        asked = h.err("convert", "output_exists")
        self.assertEqual(asked["path"], str(self.d / "plain.cast.mp4"))
        self.assertEqual(asked["error"], "plain.cast.mp4 already exists.")
        h.err("convert", "output_exists", existing="ask")
        mtime = (self.d / "plain.cast.mp4").stat().st_mtime_ns

        before = len(h.events("progress_end"))
        used = h.ok("convert", existing="use")
        self.assertEqual((used["converted"], used["as_is"]), (False, False))
        self.assertEqual((self.d / "plain.cast.mp4").stat().st_mtime_ns, mtime, "an existing file is not touched")
        self.assertEqual([e["label"] for e in h.events("progress_end")[before:]], ["Verifying"])

        done = h.ok("convert", existing="overwrite")
        self.assertTrue(done["converted"])
        self.assertGreater((self.d / "plain.cast.mp4").stat().st_mtime_ns, mtime)

    def test_use_with_nothing_to_use_converts(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        self.assertTrue(h.ok("convert", existing="use")["converted"])

    def test_a_remembered_choice_of_existing_is_checked(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        h.err("convert", "bad_request", existing="sure")
        h.err("convert", "bad_request", existing=True)
        self.assertFalse((self.d / "plain.cast.mp4").exists())

    def test_convert_needs_analyze_even_after_options(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("options")
        h.err("convert", "bad_request")

    def test_an_engine_failure_is_a_cast_error_with_its_message(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        with mock.patch.object(engine, "convert", side_effect=engine.CastError("not enough disk space: need ~2.00 GB, have 1.00 GB")):
            r = h.err("convert", "cast_error")
        self.assertEqual(r["error"], "not enough disk space: need ~2.00 GB, have 1.00 GB")
        self.assertEqual(h.ok("cancel"), {"cancelled": False}, "the job slot is free again")

    def test_an_os_error_is_a_cast_error_not_a_bug(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        with mock.patch.object(engine, "convert", side_effect=PermissionError(13, "Permission denied", "/Movies/x.part")):
            r = h.err("convert", "cast_error")
        self.assertEqual(r["error"], "Permission denied (x.part)")

    def test_a_bug_is_internal_and_the_service_carries_on(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        with mock.patch.object(engine, "convert", side_effect=RuntimeError("boom")), \
                mock.patch.object(service.traceback, "print_exc") as tb:
            r = h.err("convert", "internal")
        self.assertEqual(r["error"], "RuntimeError: boom")
        tb.assert_called_once()
        with mock.patch.object(engine, "analyze", side_effect=KeyError("x")), \
                mock.patch.object(service.traceback, "print_exc"):
            h.err("options", "internal")
        h.ok("options")
        self.assertTrue(h.ok("convert")["converted"])


class Cancelling(Movies):
    def slow_convert(self, started: threading.Event):
        """A convert that never ends by itself: a bar that is updated until the job is cancelled."""
        def convert(sc, an, progress=engine.NullProgress, overwrite=False):
            bar = progress("Encoding", 100.0)
            try:
                for i in range(100000):
                    bar.update(i * 0.01)
                    started.set()
                    time.sleep(0.01)
            except BaseException:
                bar.abort()
                raise
        return convert

    def test_cancel_stops_a_running_convert(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        started = threading.Event()
        with mock.patch.object(engine, "convert", self.slow_convert(started)):
            rid = h.send("convert")
            self.assertTrue(started.wait(10))
            h.event("progress", label="Encoding")
            self.assertEqual(h.ok("cancel"), {"cancelled": True})
            r = h.reply(rid)
        self.assertEqual((r["ok"], r["code"]), (False, "cancelled"))
        self.assertEqual(h.events("progress_end")[-1], {"event": "progress_end", "label": "Encoding", "status": "aborted"})
        self.assertEqual(h.ok("cancel"), {"cancelled": False})
        self.assertTrue(h.ok("convert")["converted"], "the next job runs")

    def test_cancel_kills_ffmpeg_and_leaves_no_partial_file(self):
        marker = f"cmm-cancel-test-{os.getpid()}"
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        part = self.d / "plain.cast.mp4.part"

        def convert(sc, an, progress=engine.NullProgress, overwrite=False):
            try:
                part.write_bytes(b"half")
                engine.run_ffmpeg(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-progress", "pipe:1", "-nostats",
                                   "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=3000",
                                   "-metadata", f"comment={marker}", "-c:v", "libx264", "-preset", "medium", "-f", "null", "-"],
                                  3000.0, "Encoding", progress)
            finally:
                part.unlink(missing_ok=True)

        with mock.patch.object(engine, "convert", convert):
            rid = h.send("convert")
            h.event("progress", label="Encoding")
            self.assertEqual(subprocess.run(["pgrep", "-f", marker], capture_output=True).returncode, 0, "ffmpeg runs")
            h.ok("cancel")
            self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertEqual(subprocess.run(["pgrep", "-f", marker], capture_output=True).returncode, 1, "ffmpeg is gone")
        self.assertFalse(part.exists())

    def test_the_real_convert_deletes_its_part_file_when_cancelled(self):
        h = self.harness()
        self.scan(h, "burst.mkv")
        h.ok("analyze", max_mbps=6)   # a re-encode: slow enough to catch
        real = engine.run_ffmpeg
        seen, cancelled = threading.Event(), threading.Event()

        def run_ffmpeg(cmd, duration, label, progress=engine.NullProgress):
            def bar(l, t):
                b = progress(l, t)
                original = b.update

                def update(done):   # hold the first update until the cancel is in: it must be the one that raises
                    seen.set()
                    cancelled.wait(20)
                    original(done)
                b.update = update
                return b
            return real(cmd, duration, label, bar)

        with mock.patch.object(engine, "run_ffmpeg", run_ffmpeg):
            rid = h.send("convert")
            self.assertTrue(seen.wait(20))
            h.ok("cancel")
            cancelled.set()
            self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertEqual(list(self.d.glob("burst.cast.mp4*")), [])

    def test_cancel_stops_a_scan_and_leaves_no_movie_open(self):
        h = self.harness()
        started = threading.Event()

        def scan(path, progress=engine.NullProgress):
            bar = progress("Analyzing", 100.0)
            try:
                while True:
                    bar.update(1.0)
                    started.set()
                    time.sleep(0.01)
            except BaseException:
                bar.abort()
                raise

        with mock.patch.object(engine, "scan", scan):
            rid = h.send("scan", path=str(self.d / "plain.mkv"))
            self.assertTrue(started.wait(10))
            h.ok("cancel")
            self.assertEqual(h.reply(rid)["code"], "cancelled")
        h.err("options", "bad_request")

    def test_a_job_that_finishes_after_the_cancel_is_still_cancelled_and_not_kept(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        release, reached = threading.Event(), threading.Event()
        real = engine.convert

        def convert(sc, an, progress=engine.NullProgress, overwrite=False):
            reached.set()
            release.wait(10)   # no progress bar to raise: the cancel can only be noticed afterwards
            return real(sc, an, progress, overwrite)

        with mock.patch.object(engine, "convert", convert):
            rid = h.send("convert")
            self.assertTrue(reached.wait(10))
            h.ok("cancel")
            release.set()
            self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertIsNone(h.svc._outcome)
        h.err("cast_start", "bad_request", receiver_id="x")


class Stuck(Movies):
    """ffmpeg runs that have no progress bar (the decode test, the subtitle export) must not hold up a cancel or a quit.
    A shim named ffmpeg, first on the PATH, hangs on the `-f <what>` it is told to and records its pid."""

    def hang_on(self, what):
        real = shutil.which("ffmpeg")
        shim = Path(tempfile.mkdtemp(prefix="cmm-shim-"))
        self.addCleanup(shutil.rmtree, shim, True)
        self.pidfile = shim / "pid"
        (shim / "ffmpeg").write_text(
            "#!/bin/bash\n"
            f'case "$*" in *"-f {what}"*) echo $$ > "{self.pidfile}"; exec sleep 60;; esac\n'
            f'exec "{real}" "$@"\n')
        (shim / "ffmpeg").chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{shim}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.reap)

    def reap(self):
        if self.pidfile.exists():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(self.pidfile.read_text()), signal.SIGKILL)

    def hung(self, h):
        """The pid of the ffmpeg that is hanging, once it is."""
        h.until(lambda: self.pidfile.exists() and self.pidfile.read_text().strip(), timeout=60)
        return int(self.pidfile.read_text())

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def gone(self, pid):
        """True once `pid` is no more (it is a grandchild of nobody: reaped by the engine that started it)."""
        deadline = time.monotonic() + 3
        while self.alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        return not self.alive(pid)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_cancel_during_the_decode_test_is_prompt_and_leaves_no_ffmpeg(self):
        self.hang_on("null")
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        rid = h.send("convert")
        pid = self.hung(h)
        started = time.monotonic()
        self.assertEqual(h.ok("cancel"), {"cancelled": True})
        r = h.reply(rid, timeout=10)
        self.assertLess(time.monotonic() - started, 3, "not after the whole decode")
        self.assertEqual((r["ok"], r["code"]), (False, "cancelled"))
        self.assertTrue(self.gone(pid), "the decode ffmpeg is gone")
        self.assertIsNone(h.svc._outcome)
        self.assertEqual(h.ok("cancel"), {"cancelled": False})

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_cancel_during_the_subtitle_export_is_prompt_and_is_not_an_ok_reply(self):
        self.hang_on("webvtt")
        h = self.harness()
        self.scan(h, "subs.mkv")
        h.ok("analyze", max_mbps=6, subtitle_id=0)
        rid = h.send("convert")
        pid = self.hung(h)
        h.ok("cancel")
        r = h.reply(rid, timeout=10)
        self.assertEqual((r["ok"], r["code"]), (False, "cancelled"))
        self.assertTrue(self.gone(pid))
        self.assertIsNone(h.svc._outcome)
        self.assertEqual(list(self.d.glob("subs.cast.*.vtt*")), [])

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_stdin_closing_during_the_decode_test_exits_promptly_with_no_orphan(self):
        self.hang_on("null")
        h = self.harness(serving=True)
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        rid = h.send("convert")
        pid = self.hung(h)
        started = time.monotonic()
        h.feed.close()
        h.thread.join(20)
        self.assertFalse(h.thread.is_alive())
        self.assertLess(time.monotonic() - started, 5, "not the 15 s wait, and not the whole decode")
        self.assertTrue(self.gone(pid), "no orphan")
        self.assertEqual(h.reply(rid)["code"], "cancelled")

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_the_next_job_after_a_cancel_may_run_ffmpeg_again(self):
        self.hang_on("null")
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        rid = h.send("convert")
        self.hung(h)
        h.ok("cancel")
        self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertTrue(h.ok("scan", path=str(self.d / "plain.mkv"))["duration"], "ffprobe is allowed again")

    def test_a_job_reply_is_out_before_what_waits_for_the_job_goes_on(self):
        caster = FakeCaster()
        h = self.harness(serving=True, caster=caster)
        self.prepare(h)
        h.ok("discover")
        h.ok("cast_start", receiver_id="a1b2c3")
        h.event("player")
        started = threading.Event()

        def convert(sc, an, progress=engine.NullProgress, overwrite=False):
            bar = progress("Encoding", 100.0)
            try:
                while True:
                    bar.update(1.0)
                    started.set()
                    time.sleep(0.01)
            except BaseException:
                bar.abort()
                raise

        write = h.wire.write

        def slow_write(data):  # the pipe is slow to take the cancelled reply
            if b'"cancelled"' in data:
                time.sleep(0.4)
            return write(data)
        h.wire.write = slow_write
        with mock.patch.object(engine, "convert", convert):
            rid = h.send("convert")
            self.assertTrue(started.wait(10))
            h.send("quit")
            h.thread.join(20)
        self.assertFalse(h.thread.is_alive())
        order = [m.get("id") or m.get("event") for m in h.messages if m.get("id") == rid or m.get("event") == "cast_ended"]
        self.assertEqual(order, [rid, "cast_ended"], "the job's own reply comes before cast_ended and the exit")

    def test_close_movie_replies_after_the_job_it_cancelled(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        started = threading.Event()

        def convert(sc, an, progress=engine.NullProgress, overwrite=False):
            bar = progress("Encoding", 100.0)
            try:
                while True:
                    bar.update(1.0)
                    started.set()
                    time.sleep(0.01)
            except BaseException:
                bar.abort()
                raise

        write = h.wire.write
        h.wire.write = lambda data: (time.sleep(0.4) if b'"cancelled"' in data else None) or write(data)
        with mock.patch.object(engine, "convert", convert):
            rid = h.send("convert")
            self.assertTrue(started.wait(10))
            closing = h.reply(h.send("close_movie"))
        self.assertTrue(closing["ok"])
        ids = [m["id"] for m in h.messages if "id" in m]
        self.assertLess(ids.index(rid), ids.index(closing["id"]))


class Busy(Movies):
    def test_a_second_job_is_refused_at_once_and_other_commands_are_answered(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        gate, started = threading.Event(), threading.Event()
        real = engine.convert

        def convert(sc, an, progress=engine.NullProgress, overwrite=False):
            started.set()
            gate.wait(20)
            return real(sc, an, progress, overwrite)

        with mock.patch.object(engine, "convert", convert):
            rid = h.send("convert")
            self.assertTrue(started.wait(10))
            for cmd, args in (("scan", {"path": str(self.d / "good.mp4")}), ("convert", {}), ("prepare_stream", {}),
                              ("cast_start", {"receiver_id": "x"})):
                with self.subTest(cmd):
                    r = h.err(cmd, "busy", **args)
                    self.assertEqual(r["error"], "Something else is still running. Wait for it to finish, or cancel it.")
            h.ok("hello")
            h.ok("options")
            h.ok("analyze", max_mbps=10)
            h.ok("discover")
            h.err("toggle_pause", "no_cast")
            gate.set()
            self.assertTrue(h.reply(rid)["ok"])
        self.assertTrue(h.ok("scan", path=str(self.d / "good.mp4")))

    def test_a_refused_job_changes_nothing(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        gate = threading.Event()
        def scan(*a, **k):
            gate.wait(20)
            raise engine.CastError("stopped")

        with mock.patch.object(engine, "scan", scan):
            rid = h.send("scan", path=str(self.d / "good.mp4"))
            h.err("scan", "busy", path=str(self.d / "dual.mkv"))
            gate.set()
            h.reply(rid)


# ================================================================ the TV

@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Casting(Movies):
    def cast_harness(self, caster=None, tele=None, **kw):
        caster = caster or FakeCaster()
        h = self.harness(caster=caster, telemetry=tele, **kw)
        return h, caster

    def ready(self, h, name="good.mp4", **choices):
        got = self.prepare(h, name, **choices)
        h.ok("discover")
        return got

    def test_cast_start_hands_the_wizards_arguments_to_the_caster(self):
        h, caster = self.cast_harness()
        got = self.ready(h, "subs.mkv", subtitle_id=0)
        reply = h.ok("cast_start", receiver_id="a1b2c3", start=754.0 / 200)
        self.assertEqual(reply["receiver"]["name"], "Living Room TV")
        (s,) = caster.sessions
        self.assertEqual(s.args, (TV, Path(got["video"]), 3.77))
        self.assertEqual([str(p) for p in s.subtitles], [str(self.d / "subs.cast.eng.vtt")])
        self.assertAlmostEqual(s.duration, got["duration"])
        self.assertIsNone(s.stream)
        self.assertEqual(s.calls[0], "start")

    def test_start_defaults_to_the_beginning_and_a_receiver_from_an_ip_works(self):
        h, caster = self.cast_harness()
        self.prepare(h)
        h.ok("receiver_from_ip", ip="192.168.1.20")
        h.ok("cast_start", receiver_id="192.168.1.20")
        self.assertEqual(caster.sessions[0].args[1:], (self.d / "good.mp4", 0.0))
        self.assertEqual(caster.sessions[0].args[0].host, "192.168.1.20")

    def test_player_events_follow_the_reply_and_come_every_tick(self):
        h, caster = self.cast_harness()
        self.ready(h)
        rid = h.send("cast_start", receiver_id="a1b2c3", start=2.0)
        h.reply(rid)
        h.wait(lambda m: m.get("event") == "player" and m["position"] > 40)
        msgs = h.messages
        first = next(i for i, m in enumerate(msgs) if m.get("event") == "player")
        self.assertGreater(first, next(i for i, m in enumerate(msgs) if m.get("id") == rid), "the reply comes first")
        p = h.events("player")[0]
        self.assertEqual(set(p), {"event", "position", "length", "position_text", "length_text", "state", "notice", "buffer",
                                  "link", "encoder", "measuring"})
        self.assertEqual((p["state"], p["position"], p["position_text"], p["notice"]), ("playing", 7.0, "00:07", ""))
        self.assertEqual((p["buffer"], p["link"], p["encoder"], p["measuring"]), (None, None, None, False))
        self.assertAlmostEqual(p["length"], 6.0, delta=0.1)
        self.assertEqual(p["length_text"], "00:06")

    def test_states_paused_buffering_and_the_tv_saying_buffering(self):
        h, caster = self.cast_harness(tele=lambda session, receiver, curve: FakeTele(GOOD))
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        (s,) = caster.sessions
        h.event("player", state="playing")
        h.ok("toggle_pause")
        self.assertEqual(s.calls[-1], "pause")
        h.event("player", state="paused")
        h.ok("toggle_pause")
        s.buffering = True
        h.event("player", state="buffering")

    def test_the_tv_saying_buffering_counts_unless_paused(self):
        buffering = Snapshot(tv_state="BUFFERING", buffer_s=2.0)
        h, caster = self.cast_harness(tele=lambda session, receiver, curve: FakeTele(buffering))
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        h.event("player", state="buffering")
        h.ok("toggle_pause")
        h.event("player", state="paused")

    def test_seek_commands_reach_the_session(self):
        h, caster = self.cast_harness()
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        h.ok("seek_by", delta=-10)
        h.ok("seek_by", delta=120.5)
        h.ok("seek_to", seconds=3)
        self.assertEqual(caster.sessions[0].calls[1:], [("seek_by", -10.0), ("seek_by", 120.5), ("seek_to", 3.0)])
        for bad in (None, "10", NAN, True):
            h.err("seek_by", "bad_request", delta=bad)
        for bad in (-1, "1", None, NAN):
            h.err("seek_to", "bad_request", seconds=bad)
        h.err("seek_by", "bad_request")

    def test_the_telemetry_gets_the_curve_and_the_position_and_is_stopped(self):
        made = []

        def tele(session, receiver, curve):
            made.append((session, receiver, curve, FakeTele(GOOD)))
            return made[-1][3]

        h, caster = self.cast_harness(tele=tele)
        got = self.ready(h, "plain.mkv")
        h.ok("cast_start", receiver_id="a1b2c3")
        h.wait(lambda m: m.get("event") == "player" and m["buffer"] is not None)
        (session, receiver, curve, t), = made
        self.assertIs(session, caster.sessions[0])
        self.assertEqual(receiver, TV)
        self.assertTrue(curve and len(curve) > 3, "the bitrate curve of the converted file")
        self.assertTrue(t.started)
        h.ok("cast_stop")
        h.event("cast_ended")
        self.assertTrue(t.stopped)
        self.assertGreater(t.position, 0.0)

    def test_the_rows_in_the_event(self):
        enc = Status(2480.0, 8.4, False)
        h, caster = self.cast_harness(caster=FakeCaster(encoder=enc, positions=lambda n: 1460.0),
                                      tele=lambda s, r, c: FakeTele(GOOD))
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3", start=1.0)
        p = h.event("player")
        self.assertEqual(p["buffer"], {"seconds": 56.0, "text": "≈ 55 s", "word": "comfortable"})
        self.assertEqual(p["link"], {"text": "1.0 Mbit/s (needs 0.7) · 12 ms", "verdict": "good"})
        self.assertEqual(p["encoder"], {"frontier": 2480.0, "speed": 8.4, "ahead": 1020.0, "slow": False,
                                        "text": "encoded to 41:20 (8.4x)  17 min ahead"})
        self.assertFalse(p["measuring"])

    def test_measuring_until_the_first_reading(self):
        h, caster = self.cast_harness(tele=lambda s, r, c: FakeTele(Snapshot()))
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        self.assertTrue(h.event("player")["measuring"])

    def test_nan_and_infinity_from_the_tv_never_reach_the_wire(self):
        snap = Snapshot(tv_state="PLAYING", tv_position=NAN, buffer_s=NAN, delivered_mbps=INF, needed_mbps=NAN, retx_pct=-INF,
                        rtt_ms=NAN)
        caster = FakeCaster(encoder=Status(NAN, INF, True), positions=lambda n: NAN if n < 3 else INF)
        h, _ = self.cast_harness(caster=caster, tele=lambda s, r, c: FakeTele(snap))
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        p = h.event("player")   # the Wire refuses NaN/Infinity: reaching here means none was sent
        self.assertIsNone(p["position"])
        self.assertEqual(p["position_text"], "00:00")
        self.assertEqual((p["buffer"], p["link"], p["encoder"]), (None, None, None))
        self.assertTrue(p["measuring"])
        h.wait(lambda m: m.get("event") == "player" and m["position"] is None and m["state"] == "playing")
        h.ok("cast_stop")
        h.event("cast_ended")

    def test_cast_stop_ends_with_a_last_ended_event_then_cast_ended(self):
        h, caster = self.cast_harness()
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        h.event("player", state="playing")
        self.assertEqual(h.ok("cast_stop"), {})
        ended = h.event("cast_ended")
        self.assertEqual(ended, {"event": "cast_ended", "failed": False, "stopped_by_user": True, "message": ""})
        msgs = h.messages
        last_player = max(i for i, m in enumerate(msgs) if m.get("event") == "player")
        self.assertEqual(msgs[last_player]["state"], "ended")
        self.assertLess(last_player, msgs.index(ended))
        self.assertEqual(sum(1 for m in msgs if m.get("event") == "player" and m["state"] == "ended"), 1)
        self.assertEqual(caster.sessions[0].calls.count("stop"), 1)
        h.err("toggle_pause", "no_cast")
        h.err("cast_stop", "no_cast")

    def test_a_cast_that_ends_on_its_own_says_so(self):
        h, caster = self.cast_harness(caster=FakeCaster(alive_for=3))
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        ended = h.event("cast_ended")
        self.assertEqual((ended["failed"], ended["stopped_by_user"], ended["message"]), (False, False, ""))
        states = [p["state"] for p in h.events("player")]
        self.assertEqual(states, ["playing"] * 3 + ["ended"])
        self.assertEqual(caster.sessions[0].calls[-1], "stop")
        h.err("toggle_pause", "no_cast")

    def test_a_session_that_gave_up_is_failed_with_its_notice(self):
        msg = "Lost the TV for 5 minutes and gave up. The movie stopped at about 00:03."
        h, caster = self.cast_harness(caster=FakeCaster(alive_for=2, failed=True, notice=msg))
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        ended = h.event("cast_ended")
        self.assertEqual((ended["failed"], ended["stopped_by_user"], ended["message"]), (True, False, msg))
        self.assertEqual(h.events("player")[0]["notice"], msg)

    def test_a_notice_shows_in_the_player(self):
        h, caster = self.cast_harness(caster=FakeCaster(notice="TV reconnected"))
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        self.assertEqual(h.event("player")["notice"], "TV reconnected")
        h.ok("cast_stop")
        self.assertEqual(h.event("cast_ended")["message"], "TV reconnected")

    def test_a_cast_can_be_restarted_the_moment_it_ended(self):
        h, caster = self.cast_harness(caster=FakeCaster(alive_for=2))
        self.ready(h)
        for n in (1, 2):
            h.ok("cast_start", receiver_id="a1b2c3")
            h.until(lambda: len(h.events("cast_ended")) >= n)
        self.assertEqual(len(caster.sessions), 2)

    def test_starting_another_cast_stops_the_running_one(self):
        h, caster = self.cast_harness()
        self.ready(h)
        h.ok("cast_start", receiver_id="a1b2c3")
        h.event("player")
        h.ok("cast_start", receiver_id="192.168.8.70", start=2.0)
        first, second = caster.sessions
        self.assertIn("stop", first.calls)
        ended = h.events("cast_ended")
        self.assertEqual(len(ended), 1)
        self.assertTrue(ended[0]["stopped_by_user"])
        self.assertNotIn("stop", second.calls)
        h.ok("cast_stop")
        h.until(lambda: len(h.events("cast_ended")) == 2)

    def test_a_failed_start_is_a_cast_error_with_the_sessions_message_and_nothing_keeps_running(self):
        text = "Living Room TV took the movie but never came to download it from this Mac."
        h, caster = self.cast_harness(caster=FakeCaster(fail_start=text))
        self.ready(h)
        r = h.err("cast_start", "cast_error", receiver_id="a1b2c3")
        self.assertEqual(r["error"], text)
        self.assertIn("stop", caster.sessions[0].calls)
        self.assertEqual(h.events("player"), [])
        h.err("toggle_pause", "no_cast")
        self.assertEqual(h.ok("cancel"), {"cancelled": False})

    def test_cancel_during_the_start_stops_the_session(self):
        h, caster = self.cast_harness(caster=FakeCaster(block_start=True))
        self.ready(h)
        rid = h.send("cast_start", receiver_id="a1b2c3")
        while not caster.sessions:
            time.sleep(0.01)
        self.assertTrue(caster.sessions[0].starting.wait(10))
        h.err("scan", "busy", path=str(self.d / "good.mp4"))
        self.assertEqual(h.ok("cancel"), {"cancelled": True})
        self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertIn("stop", caster.sessions[0].calls)
        self.assertEqual(h.events("player") + h.events("cast_ended"), [])
        h.err("toggle_pause", "no_cast")

    def test_a_cancel_just_after_the_tv_played_still_stops_the_session(self):
        h, caster = self.cast_harness()
        self.ready(h)
        released, real_start = threading.Event(), FakeSession.start

        def start(session, timeout=40.0):
            real_start(session, timeout)
            released.wait(10)   # the TV is playing; the cancel arrives before the job commits it

        with mock.patch.object(FakeSession, "start", start):
            rid = h.send("cast_start", receiver_id="a1b2c3")
            while not caster.sessions or not caster.sessions[0].starting.is_set():
                time.sleep(0.01)
            h.ok("cancel")
            released.set()
            self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertIn("stop", caster.sessions[0].calls)
        h.err("cast_stop", "no_cast")

    def test_cast_start_arguments(self):
        h, caster = self.cast_harness()
        h.err("cast_start", "bad_request", receiver_id="a1b2c3")        # nothing converted yet
        self.ready(h)
        h.err("cast_start", "bad_request")                               # no receiver_id
        h.err("cast_start", "bad_request", receiver_id=5)
        self.assertIn("not known", h.err("cast_start", "bad_request", receiver_id="nope")["error"])
        for bad in (-1, "5", True, NAN):
            h.err("cast_start", "bad_request", receiver_id="a1b2c3", start=bad)
        past = h.err("cast_start", "bad_request", receiver_id="a1b2c3", start=6.5)
        self.assertEqual(past["error"], "That is past the end of the movie (00:06).")
        self.assertEqual(caster.sessions, [], "no session for a request that was refused")

    def test_cast_start_of_an_unconverted_movie_says_to_get_it_ready(self):
        h, _ = self.cast_harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        h.ok("discover")
        self.assertIn("convert", h.err("cast_start", "bad_request", receiver_id="a1b2c3")["error"].lower())

    def test_a_bug_in_the_session_ends_the_cast_cleanly(self):
        class Broken(FakeSession):
            def state(self):
                raise RuntimeError("state blew up")

        sessions = []

        def caster(receiver, media, start=0.0, subtitles=(), duration=0.0, **extra):
            sessions.append(Broken(receiver, media, start, subtitles, duration))
            return sessions[-1]

        h = self.harness(caster=caster)
        self.ready(h)
        with mock.patch.object(service.traceback, "print_exc"):
            h.ok("cast_start", receiver_id="a1b2c3")
            ended = h.event("cast_ended")
        self.assertEqual(ended["failed"], False)
        self.assertEqual(h.events("player")[-1]["state"], "ended")
        self.assertIn("stop", sessions[0].calls)
        h.err("toggle_pause", "no_cast")

    def test_a_telemetry_that_fails_to_start_does_not_stop_the_cast(self):
        def tele(session, receiver, curve):
            raise OSError("no sockets")

        h, caster = self.cast_harness(tele=tele)
        self.ready(h)
        with mock.patch.object(service.traceback, "print_exc"):
            h.ok("cast_start", receiver_id="a1b2c3")
            h.event("player", state="playing")
        h.ok("cast_stop")
        h.event("cast_ended")


# ================================================================ cast on the fly

@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Streaming(Movies):
    def prepared(self, h, name="odd.avi", **kw):
        self.scan(h, name)
        h.ok("analyze", max_mbps=6, **kw)
        h.ok("discover")

    def fake_prepare(self, outcomes):
        def prepare(sc, an, progress):
            bar = progress("Converting audio", sc.duration)
            bar.update(1.0)
            bar.finish()
            outcomes.append(FakeStreamOutcome(sc, an))
            return outcomes[-1]
        return prepare

    def test_prepare_stream_needs_a_re_encode(self):
        h = self.harness(stream_prepare=self.fake_prepare([]))
        self.scan(h, "good.mp4")
        h.ok("analyze", max_mbps=6)
        self.assertIn("re-encoded", h.err("prepare_stream", "bad_request")["error"])
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        h.err("prepare_stream", "bad_request")

    def test_the_whole_flow_with_a_new_encoder_for_every_attempt(self):
        outcomes, caster = [], FakeCaster(alive_for=2)
        h = self.harness(stream_prepare=self.fake_prepare(outcomes), caster=caster)
        self.prepared(h)
        got = h.ok("prepare_stream")
        (out,) = outcomes
        self.assertEqual(got, {"kind": "stream", "name": "odd.avi", "seconds": 1.5, "duration": out.duration,
                               "duration_text": engine.fmt_dur(out.duration), "subtitles": [], "subtitle_failed": None})
        self.assertEqual([e["label"] for e in h.events("progress_end")], ["Analyzing", "Converting audio"])
        h.ok("cast_start", receiver_id="a1b2c3", start=1.0)
        h.event("cast_ended")
        h.ok("cast_start", receiver_id="a1b2c3")
        h.wait(lambda m: len(h.events("cast_ended")) == 2)
        a, b = caster.sessions
        self.assertEqual(len(out.streams), 2, "a new encoder for every attempt")
        self.assertIs(a.stream, out.streams[0])
        self.assertIs(b.stream, out.streams[1])
        self.assertEqual(a.args[1:], (out.video, 1.0))
        self.assertEqual(out.cleaned, 0, "the folder stays for another attempt")

    def test_a_failed_start_of_a_stream_cast_leaves_the_folder_for_another_try(self):
        outcomes, caster = [], FakeCaster(fail_start="The converter was too slow to start.")
        h = self.harness(stream_prepare=self.fake_prepare(outcomes), caster=caster)
        self.prepared(h)
        h.ok("prepare_stream")
        h.err("cast_start", "cast_error", receiver_id="a1b2c3")
        self.assertEqual(outcomes[0].cleaned, 0)
        caster.behaviour = {}
        h.ok("cast_start", receiver_id="a1b2c3")
        h.ok("cast_stop")

    def test_convert_after_a_stream_cast_converts_the_usual_way_and_deletes_the_folder(self):
        outcomes = []
        caster = FakeCaster(alive_for=1)
        h = self.harness(stream_prepare=self.fake_prepare(outcomes), caster=caster)
        self.prepared(h)
        h.ok("prepare_stream")
        h.ok("cast_start", receiver_id="a1b2c3")
        h.event("cast_ended")
        got = h.ok("convert")
        self.assertEqual((got["kind"], got["name"], got["converted"]), ("file", "odd.cast.mp4", True))
        self.assertIsNotNone(got["verification"])
        self.assertEqual(outcomes[0].cleaned, 1)
        self.assertEqual([e["label"] for e in h.events("progress_end")][2:], ["Encoding", "Verifying"])
        h.ok("cast_start", receiver_id="a1b2c3")   # now an ordinary file cast
        self.assertIsNone(caster.sessions[-1].stream)
        h.ok("cast_stop")

    def test_converting_while_the_stream_casts_stops_that_cast_first(self):
        outcomes, caster = [], FakeCaster()
        h = self.harness(stream_prepare=self.fake_prepare(outcomes), caster=caster)
        self.prepared(h)
        h.ok("prepare_stream")
        h.ok("cast_start", receiver_id="a1b2c3")
        h.event("player")
        h.ok("convert")
        ended = h.event("cast_ended")
        self.assertEqual((ended["stopped_by_user"], ended["failed"]), (False, False))
        self.assertIn("converted", ended["message"])
        self.assertEqual(outcomes[0].cleaned, 1)
        self.assertIn("stop", caster.sessions[0].calls)

    def test_a_cancelled_convert_keeps_the_stream_cast_possible(self):
        outcomes, caster = [], FakeCaster()
        h = self.harness(stream_prepare=self.fake_prepare(outcomes), caster=caster)
        self.prepared(h)
        h.ok("prepare_stream")
        started = threading.Event()

        def convert(sc, an, progress=engine.NullProgress, overwrite=False):
            bar = progress("Encoding", 100.0)
            try:
                while True:
                    bar.update(1.0)
                    started.set()
                    time.sleep(0.01)
            except BaseException:
                bar.abort()
                raise

        with mock.patch.object(engine, "convert", convert):
            rid = h.send("convert")
            self.assertTrue(started.wait(10))
            h.ok("cancel")
            self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertEqual(outcomes[0].cleaned, 0)
        h.ok("cast_start", receiver_id="a1b2c3")
        h.ok("cast_stop")

    def test_convert_failing_after_a_stream_cast_keeps_the_stream(self):
        outcomes = []
        h = self.harness(stream_prepare=self.fake_prepare(outcomes), caster=FakeCaster())
        self.prepared(h)
        h.ok("prepare_stream")
        with mock.patch.object(engine, "convert", side_effect=engine.CastError("no")):
            h.err("convert", "cast_error")
        self.assertEqual(outcomes[0].cleaned, 0)

    def test_preparing_again_replaces_the_stream_and_cleans_the_old_one(self):
        outcomes = []
        h = self.harness(stream_prepare=self.fake_prepare(outcomes))
        self.prepared(h)
        h.ok("prepare_stream")
        h.ok("prepare_stream")
        self.assertEqual([o.cleaned for o in outcomes], [1, 0])

    def test_a_cancelled_prepare_leaves_nothing(self):
        started = threading.Event()

        def prepare(sc, an, progress):
            bar = progress("Converting audio", sc.duration)
            try:
                while True:
                    bar.update(1.0)
                    started.set()
                    time.sleep(0.01)
            except BaseException:
                bar.abort()
                raise

        h = self.harness(stream_prepare=prepare)
        self.prepared(h)
        rid = h.send("prepare_stream")
        self.assertTrue(started.wait(10))
        h.ok("cancel")
        self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertEqual(h.events("progress_end")[-1]["status"], "aborted")
        h.err("cast_start", "bad_request", receiver_id="a1b2c3")

    def test_a_prepare_that_finishes_after_the_cancel_is_cleaned_up(self):
        outcomes, release, reached = [], threading.Event(), threading.Event()

        def prepare(sc, an, progress):
            reached.set()
            release.wait(10)
            outcomes.append(FakeStreamOutcome(sc, an))
            return outcomes[0]

        h = self.harness(stream_prepare=prepare)
        self.prepared(h)
        rid = h.send("prepare_stream")
        self.assertTrue(reached.wait(10))
        h.ok("cancel")
        release.set()
        self.assertEqual(h.reply(rid)["code"], "cancelled")
        self.assertEqual(outcomes[0].cleaned, 1)
        self.assertIsNone(h.svc._outcome)

    def test_a_prepare_failure_is_a_cast_error(self):
        def prepare(sc, an, progress):
            raise engine.CastError("not enough disk space for the video segments: need ~2.00 GB, have 1.00 GB")

        h = self.harness(stream_prepare=prepare)
        self.prepared(h)
        self.assertIn("not enough disk space", h.err("prepare_stream", "cast_error")["error"])

    def test_the_real_prepare_makes_a_folder_that_close_movie_deletes(self):
        h = self.harness()   # no stream_prepare: onthefly.prepare itself
        self.prepared(h)
        got = h.ok("prepare_stream")
        self.assertEqual((got["kind"], got["name"]), ("stream", "odd.avi"))
        folder = h.svc._outcome.folder
        self.assertTrue(folder.is_dir())
        self.assertEqual(h.ok("close_movie"), {})
        self.assertFalse(folder.exists())
        h.err("options", "bad_request")
        h.err("cast_start", "bad_request", receiver_id="a1b2c3")


# ================================================================ leaving

@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Leaving(Movies):
    def streaming(self, h, outcomes):
        self.scan(h, "odd.avi")
        h.ok("analyze", max_mbps=6)
        h.ok("discover")
        h.ok("prepare_stream")
        h.ok("cast_start", receiver_id="a1b2c3")
        h.event("player")

    def prepare_fn(self, outcomes):
        def prepare(sc, an, progress):
            outcomes.append(FakeStreamOutcome(sc, an))
            return outcomes[-1]
        return prepare

    def test_close_movie_stops_the_cast_cleans_the_stream_and_forgets_the_movie(self):
        outcomes, caster = [], FakeCaster()
        h = self.harness(stream_prepare=self.prepare_fn(outcomes), caster=caster)
        self.streaming(h, outcomes)
        self.assertEqual(h.ok("close_movie"), {})
        self.assertEqual(outcomes[0].cleaned, 1)
        self.assertIn("stop", caster.sessions[0].calls)
        ended = h.events("cast_ended")
        self.assertEqual(len(ended), 1)
        self.assertTrue(ended[0]["stopped_by_user"])
        for cmd in ("options", "convert", "prepare_stream"):
            h.err(cmd, "bad_request")
        h.err("toggle_pause", "no_cast")
        h.ok("close_movie")
        self.assertEqual(outcomes[0].cleaned, 1, "closing twice cleans once")

    def test_close_movie_keeps_the_known_tvs(self):
        h = self.harness()
        h.ok("discover")
        h.ok("close_movie")
        self.assertEqual(set(h.svc._receivers), {"a1b2c3", "192.168.8.70"})

    def test_close_movie_cancels_a_running_job_and_waits_for_it(self):
        h = self.harness()
        self.scan(h, "plain.mkv")
        h.ok("analyze", max_mbps=6)
        started = threading.Event()

        def convert(sc, an, progress=engine.NullProgress, overwrite=False):
            bar = progress("Encoding", 100.0)
            try:
                while True:
                    bar.update(1.0)
                    started.set()
                    time.sleep(0.01)
            except BaseException:
                bar.abort()
                raise

        with mock.patch.object(engine, "convert", convert):
            rid = h.send("convert")
            self.assertTrue(started.wait(10))
            self.assertEqual(h.ok("close_movie"), {})
            self.assertEqual(h.reply(rid)["code"], "cancelled")
        h.err("options", "bad_request")
        self.assertEqual(h.ok("cancel"), {"cancelled": False})

    def test_a_new_scan_stops_the_cast_and_cleans_the_stream(self):
        outcomes, caster = [], FakeCaster()
        h = self.harness(stream_prepare=self.prepare_fn(outcomes), caster=caster)
        self.streaming(h, outcomes)
        self.scan(h, "good.mp4")
        self.assertEqual(outcomes[0].cleaned, 1)
        self.assertIn("stop", caster.sessions[0].calls)
        self.assertEqual(len(h.events("cast_ended")), 1)

    def test_stdin_closing_cleans_up_like_quit(self):
        outcomes, caster = [], FakeCaster()
        h = self.harness(serving=True, stream_prepare=self.prepare_fn(outcomes), caster=caster)
        self.streaming(h, outcomes)
        h.feed.close()
        h.thread.join(20)
        self.assertFalse(h.thread.is_alive())
        self.assertEqual(h.code, 0)
        self.assertEqual(outcomes[0].cleaned, 1)
        self.assertIn("stop", caster.sessions[0].calls)
        self.assertEqual(len(h.events("cast_ended")), 1, "the app is told before the backend goes")

    def test_quit_replies_then_cleans_up(self):
        outcomes, caster = [], FakeCaster()
        h = self.harness(serving=True, stream_prepare=self.prepare_fn(outcomes), caster=caster)
        self.streaming(h, outcomes)
        self.assertEqual(h.ok("quit"), {})
        h.thread.join(20)
        self.assertEqual(h.code, 0)
        self.assertEqual(outcomes[0].cleaned, 1)
        self.assertEqual(len(h.events("cast_ended")), 1)

    def test_shutdown_cancels_a_job_in_flight_and_refuses_new_ones(self):
        h = self.harness()
        started = threading.Event()

        def scan(path, progress=engine.NullProgress):
            bar = progress("Analyzing", 10.0)
            try:
                while True:
                    bar.update(1.0)
                    started.set()
                    time.sleep(0.01)
            except BaseException:
                bar.abort()
                raise

        with mock.patch.object(engine, "scan", scan):
            rid = h.send("scan", path=str(self.d / "plain.mkv"))
            self.assertTrue(started.wait(10))
            h.svc.shutdown()
            self.assertEqual(h.reply(rid)["code"], "cancelled")
        h.err("scan", "bad_request", path=str(self.d / "plain.mkv"))
        h.svc.shutdown()   # and again: harmless


# ================================================================ the real process

class Process:
    """`python -m castmymovie.service` (or any program given as code), with its three pipes read on threads."""

    def __init__(self, code=None):
        env = {**os.environ, "PYTHONPATH": str(REPO), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        args = [sys.executable, "-c", code] if code else [sys.executable, "-m", "castmymovie.service"]
        self.cwd = tempfile.mkdtemp(prefix="cmm-cwd-")
        self.p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                  cwd=self.cwd)
        self.out, self.raw, self.err, self.ids = queue.Queue(), [], [], itertools.count(1)
        self.readers = [threading.Thread(target=self._read_out, daemon=True),
                        threading.Thread(target=lambda: self.err.extend(self.p.stderr), daemon=True)]
        for t in self.readers:
            t.start()
        self.events = []

    def finished(self, timeout=15):
        """Wait for the process to exit, and for everything it wrote to be read. Returns its exit code."""
        code = self.p.wait(timeout)
        for t in self.readers:
            t.join(5)
        return code

    def _read_out(self):
        for line in self.p.stdout:
            self.raw.append(line)
            self.out.put(line)
        self.out.put(None)

    def line(self, timeout=60):
        line = self.out.get(timeout=timeout)
        assert line is not None, f"the backend closed stdout; stderr: {b''.join(self.err)[-2000:]!r}"
        return json.loads(line, parse_constant=_no_constant)

    def call(self, cmd, **args):
        rid = next(self.ids)
        self.p.stdin.write((json.dumps({"id": rid, "cmd": cmd, **args}) + "\n").encode())
        self.p.stdin.flush()
        while True:
            m = self.line()
            if m.get("id") == rid:
                return m
            self.events.append(m)

    def close(self):
        if self.p.poll() is None:
            self.p.kill()
        self.finished()
        for f in (self.p.stdin, self.p.stdout, self.p.stderr):
            try:
                f.close()
            except OSError:
                pass
        shutil.rmtree(self.cwd, True)


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = fixtures() if HAVE_FFMPEG else None

    def tearDown(self):
        if self.d:
            tidy(self.d)

    def start(self, code=None):
        proc = Process(code)
        self.addCleanup(proc.close)
        return proc

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_scan_options_analyze_convert_then_stdin_closes(self):
        proc = self.start()
        ready = proc.line()
        self.assertEqual(ready["event"], "ready")
        self.assertEqual((ready["version"], ready["ffmpeg"]), (__version__, True))
        self.assertEqual(proc.call("hello")["result"], {k: v for k, v in ready.items() if k != "event"})

        scan = proc.call("scan", path=str(self.d / "plain.mkv"))
        self.assertTrue(scan["ok"], scan)
        self.assertEqual(scan["result"]["name"], "plain.mkv")
        options = proc.call("options", audio_index=None, force_h264=False)["result"]
        self.assertEqual([p["key"] for p in options["presets"]], ["weak", "good", "great", "original"])
        analysis = proc.call("analyze", audio_index=None, force_h264=False, max_mbps=6, subtitle_id=None)["result"]
        self.assertEqual(analysis["plan"]["mode"], "remux")
        done = proc.call("convert")
        self.assertTrue(done["ok"], done)
        self.assertTrue((self.d / "plain.cast.mp4").exists())
        self.assertEqual(done["result"]["verification"]["ok"], True)
        labels = [e["label"] for e in proc.events if e["event"] == "progress_end"]
        self.assertEqual(labels, ["Analyzing", "Remuxing", "Verifying"])
        self.assertEqual(proc.call("convert")["code"], "output_exists")
        self.assertEqual(proc.call("nonsense")["code"], "bad_request")

        started = time.monotonic()
        proc.p.stdin.close()
        self.assertEqual(proc.finished(), 0)
        self.assertLess(time.monotonic() - started, 10, "it exits promptly")
        self.assertEqual(proc.out.get(timeout=5), None, "and the protocol stream ends")

    def test_a_stray_print_or_child_process_never_reaches_the_protocol_stream(self):
        code = (
            "import os, subprocess, sys\n"
            "from castmymovie import service\n"
            "orig = service.Service.cmd_hello\n"
            "def noisy(self, req):\n"
            "    print('STRAY PRINT')\n"
            "    sys.stdout.write('STRAY WRITE\\n')\n"
            "    os.write(1, b'STRAY FD1\\n')\n"
            "    subprocess.run(['echo', 'STRAY CHILD'])\n"
            "    return orig(self, req)\n"
            "service.Service.cmd_hello = noisy\n"
            "sys.exit(service.main())\n")
        proc = self.start(code)
        self.assertEqual(proc.line()["event"], "ready")
        reply = proc.call("hello")
        self.assertTrue(reply["ok"])
        proc.p.stdin.close()
        self.assertEqual(proc.finished(), 0)
        for raw in proc.raw:
            self.assertIsInstance(json.loads(raw), dict, raw)   # every line on the protocol stream is a message
        log = b"".join(proc.err).decode()
        for stray in ("STRAY PRINT", "STRAY WRITE", "STRAY FD1", "STRAY CHILD"):
            self.assertIn(stray, log)
            self.assertNotIn(stray.encode(), b"".join(proc.raw))

    def test_sigterm_and_sighup_exit_zero_promptly(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig.name):
                proc = self.start()
                self.assertEqual(proc.line()["event"], "ready")
                self.assertTrue(proc.call("hello")["ok"])
                started = time.monotonic()
                proc.p.send_signal(sig)
                self.assertEqual(proc.finished(), 0)
                self.assertLess(time.monotonic() - started, 10)

    def leaving_code(self, folder, stop_forever=False):
        """A backend whose cast outcome owns `folder` and whose cleanup is slow to begin (or never ends)."""
        return (
            "import shutil, sys, time\n"
            "from pathlib import Path\n"
            "from castmymovie import service\n"
            f"folder = Path({str(folder)!r})\n"
            "class Outcome:\n"
            "    on_the_fly = True\n"
            "    def cleanup(self):\n"
            "        shutil.rmtree(folder, ignore_errors=True)\n"
            "init, stop = service.Service.__init__, service.Service._stop_cast\n"
            "def __init__(self, *a, **k):\n"
            "    init(self, *a, **k)\n"
            "    self._outcome = Outcome()\n"
            "def slow_stop(self, *a, **k):\n"
            f"    time.sleep({1000 if stop_forever else 1.5})\n"
            "    return stop(self, *a, **k)\n"
            "service.Service.__init__, service.Service._stop_cast = __init__, slow_stop\n"
            + ("service.WATCHDOG_SECONDS = 1.0\n" if stop_forever else "")
            + "sys.exit(service.main())\n")

    def test_a_second_sigterm_during_the_cleanup_does_not_abandon_it(self):
        folder = Path(tempfile.mkdtemp(prefix="cmm-otf-"))
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "seg-1").mkdir()
        proc = self.start(self.leaving_code(folder))
        self.assertEqual(proc.line()["event"], "ready")
        proc.p.send_signal(signal.SIGTERM)
        time.sleep(0.5)   # the cleanup is under way, and slow
        self.assertTrue(folder.exists())
        proc.p.send_signal(signal.SIGTERM)
        proc.p.send_signal(signal.SIGHUP)
        self.assertEqual(proc.finished(), 0)
        self.assertFalse(folder.exists(), "the on-the-fly folder was removed all the same")
        self.assertIn("ignored", b"".join(proc.err).decode())

    def test_a_cleanup_that_never_ends_is_cut_short_by_the_watchdog(self):
        folder = Path(tempfile.mkdtemp(prefix="cmm-otf-"))
        self.addCleanup(shutil.rmtree, folder, True)
        proc = self.start(self.leaving_code(folder, stop_forever=True))
        self.assertEqual(proc.line()["event"], "ready")
        started = time.monotonic()
        proc.p.stdin.close()
        self.assertEqual(proc.finished(), 0)
        self.assertLess(time.monotonic() - started, 10)
        self.assertFalse(folder.exists(), "it still removed the folder on its way out")

    def test_bad_input_never_kills_it(self):
        proc = self.start()
        proc.line()
        proc.p.stdin.write(b"\xff\xfe not json\n{\"id\": 1}\n\n[]\n")
        proc.p.stdin.flush()
        replies = [proc.line() for _ in range(3)]
        self.assertEqual([r["code"] for r in replies], ["bad_request"] * 3)
        self.assertEqual([r.get("id") for r in replies], [None, 1, None])
        self.assertTrue(proc.call("hello")["ok"])
        self.assertEqual(proc.call("quit")["result"], {})
        self.assertEqual(proc.finished(), 0)

    def test_it_works_with_a_root_working_directory_and_no_ffmpeg_on_the_path(self):
        env = {**os.environ, "PYTHONPATH": str(REPO), "PATH": "/nonexistent"}
        p = subprocess.Popen([sys.executable, "-m", "castmymovie.service"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env, cwd="/")
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.kill)
        ready = json.loads(p.stdout.readline())
        self.assertEqual((ready["ffmpeg"], ready["ffmpeg_path"], ready["ffprobe_path"]), (False, None, None))
        p.stdin.close()
        self.assertEqual(p.wait(15), 0)


if __name__ == "__main__":
    unittest.main()
