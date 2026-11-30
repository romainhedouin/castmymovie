"""Subtitles are asked for once, before converting, and default to none: only the chosen track or file becomes a .vtt,
where a movie with twelve subtitle languages used to get twelve. Besides the movie's own text tracks, the subtitle
files next to it are offered: those named after it, or all of them when it is alone in its folder. An old .srt in
Windows-1252 keeps its accents (read as UTF-8, ffmpeg drops those lines and still succeeds)."""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from castmymovie import engine, finder  # noqa: E402
from common import AAC, H264, HAVE_FFMPEG, audio_src, ff, video_src  # noqa: E402
from test_ui import TV, FakeNative, Script, found, make_wizard  # noqa: E402

ASK, WHICH = "Show subtitles on the TV?", "Which subtitles?"
SRT = "1\n00:00:01,000 --> 00:00:02,000\n{}\n\n"


def touch(folder, *names):
    for n in names:
        (folder / n).write_text("x")


class SubtitleFiles(unittest.TestCase):
    """finder.subtitle_files on empty files: only the names matter."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="castmymovie-subfiles-"))
        self.addCleanup(shutil.rmtree, self.d, True)

    def names(self, movie):
        return [p.name for p in finder.subtitle_files(self.d / movie)]

    def test_with_other_movies_around_only_the_files_named_after_it(self):
        touch(self.d, "Movie.mkv", "Other.mp4", "Movie.srt", "Movie.en.srt", "Movie.fr.forced.ass", "Other.srt",
              "Movie2.srt", "Movie.nfo")
        self.assertEqual(self.names("Movie.mkv"), ["Movie.en.srt", "Movie.fr.forced.ass", "Movie.srt"])

    def test_alone_in_its_folder_every_subtitle_file(self):
        movie = "Movie.2019.1080p.WEB.x264-GRP.mkv"
        touch(self.d, movie, "Movie.2019.1080p.WEB.x264-GRP.cast.mp4", "Movie.2019.WEB.srt", "English.vtt")
        self.assertEqual(self.names(movie), ["English.vtt", "Movie.2019.WEB.srt"])   # our .cast.mp4 is not a movie

    def test_not_the_vtt_files_we_export_nor_hidden_ones(self):
        touch(self.d, "Movie.mkv", "Movie.cast.eng.vtt", "Movie.cast.en-us2.vtt", "._Movie.srt", "Movie.eng.vtt")
        self.assertEqual(self.names("Movie.mkv"), ["Movie.eng.vtt"])

    def test_a_folder_that_cannot_be_read(self):
        self.assertEqual(self.names("gone/Movie.mkv"), [])


class Choices(unittest.TestCase):
    @staticmethod
    def scan(*subtitle_streams):
        streams = [{"index": 0, "codec_type": "video"}, *({"codec_type": "subtitle", **s} for s in subtitle_streams)]
        return engine.Scan(Path("/m/Movie.mkv"), {"streams": streams, "format": {}}, {}, 60.0)

    def test_text_tracks_first_then_files_with_the_language_their_name_gives(self):
        sc = self.scan({"index": 2, "codec_name": "subrip", "tags": {"language": "fre", "title": "Forced"}},
                       {"index": 3, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}},
                       {"index": 4, "codec_name": "ass"})
        files = [Path("/m", n) for n in ("Movie.srt", "Movie.en.srt", "Movie.FR.forced.srt", "Movie.sdh.eng.srt")]
        self.assertEqual([(s.lang, s.index, s.file and s.file.name, s.title)
                          for s in engine.subtitle_choices(sc, files)], [
            ("fre", 2, None, "Forced"), ("und", 4, None, ""),      # not the PGS track: it is pictures
            ("und", None, "Movie.srt", ""), ("eng", None, "Movie.en.srt", ""), ("fra", None, "Movie.FR.forced.srt", ""),
            ("eng", None, "Movie.sdh.eng.srt", "")])

    def test_a_file_named_otherwise_gives_its_last_word_only(self):
        files = [Path("/m", n) for n in ("It.2017.srt", "Other.Movie.WEB.srt", "Other.Movie.de.srt")]
        self.assertEqual([s.lang for s in engine.subtitle_choices(self.scan(), files)], ["und", "und", "deu"])

    def test_labels(self):
        self.assertEqual(engine.Subtitle("fre", index=2, title="Forced").label, "fre  in the movie (track #2)  Forced")
        self.assertEqual(engine.Subtitle("eng", file=Path("/m/Movie.en.srt")).label, "eng  Movie.en.srt")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class FromAFile(unittest.TestCase):
    """A movie ready as it is, alone in its folder with one subtitle file."""

    @classmethod
    def setUpClass(cls):
        cls.src = Path(tempfile.mkdtemp(prefix="castmymovie-subfile-"))
        cls.addClassCleanup(shutil.rmtree, cls.src, True)
        ff(*video_src("320x180", 3), *audio_src(dur=3), *H264, *AAC, "-movflags", "+faststart", str(cls.src / "m.mp4"))

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="castmymovie-subfile-"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.movie = self.d / "Movie.mp4"
        shutil.copy(self.src / "m.mp4", self.movie)

    def export(self, name, data: bytes) -> str:
        (self.d / name).write_bytes(data)
        sc = engine.scan(self.movie)
        choice, = engine.subtitle_choices(sc, finder.subtitle_files(self.movie))
        out = engine.convert(sc, engine.analyze(sc, subtitles=[choice]))
        vtt, = out.subtitles
        self.assertEqual(vtt.name, f"Movie.cast.{choice.lang}.vtt")
        return vtt.read_text()

    def test_a_windows_1252_srt_keeps_its_accents(self):
        self.assertIn("Déjà vu, “crème”", self.export("Movie.fr.srt", SRT.format("Déjà vu, “crème”").encode("cp1252")))

    def test_utf8_with_a_bom_and_utf16(self):
        self.assertIn("Déjà vu", self.export("Movie.srt", ("﻿" + SRT.format("Déjà vu")).encode("utf-8")))
        (self.d / "Movie.srt").unlink()
        self.assertIn("Déjà vu", self.export("Movie.srt", SRT.format("Déjà vu").encode("utf-16")))

    def test_a_vtt_file(self):
        self.assertIn("Hi there", self.export("Movie.en.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi there\n"))


class Recorder(Script):
    """A Script that also remembers the default of each yes/no question."""

    def confirm(self, message, default=True):
        self.defaults.setdefault(message, []).append(default)
        return super().confirm(message, default)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Wizard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = Path(tempfile.mkdtemp(prefix="castmymovie-subwiz-"))
        cls.addClassCleanup(shutil.rmtree, cls.src, True)
        srts = []
        for lang in ("English", "Français"):
            srts.append(cls.src / f"{len(srts)}.srt")
            srts[-1].write_text(SRT.format(lang))
        # both ready as they are; one with an English and a French track (#2 and #3), one without subtitles
        ff(*video_src("320x180", 3), *audio_src(dur=3), "-i", str(srts[0]), "-i", str(srts[1]),
           "-map", "0:v", "-map", "1:a", "-map", "2:s", "-map", "3:s", *H264, *AAC, "-c:s", "mov_text",
           "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=fra", "-movflags", "+faststart",
           str(cls.src / "tracks.mp4"))
        ff(*video_src("320x180", 3), *audio_src(dur=3), *H264, *AAC, "-movflags", "+faststart", str(cls.src / "plain.mp4"))

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="castmymovie-subwiz-"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.movie = self.d / "Movie.mp4"

    def run_wizard(self, source, *answers):
        shutil.copy(self.src / source, self.movie)
        script = Recorder(self.movie, *answers)
        w, out = make_wizard(script, found=[found(self.movie)])
        self.assertEqual(w.run(), 0)
        return script, out.getvalue()

    def files(self):
        return sorted(p.name for p in self.d.iterdir())

    def test_no_is_the_default_and_then_nothing_is_exported(self):
        script, text = self.run_wizard("tracks.mp4", False, 6.0, True, TV, "", "done", False)
        self.assertEqual(script.defaults[ASK], [False])
        self.assertNotIn(WHICH, script.asked)
        self.assertEqual(FakeNative.instances[0].subtitles, [])
        self.assertEqual(self.files(), ["Movie.mp4"])
        self.assertIn("2 in the movie (eng, fra)", text)

    def test_only_the_chosen_track_is_exported_and_cast_every_time(self):
        fra = engine.Subtitle("fra", index=3)
        script, text = self.run_wizard("tracks.mp4", True, fra, 6.0, True, TV, "", "again", "", "done", False)
        self.assertEqual(script.choices[WHICH], ["eng  in the movie (track #2)", "fra  in the movie (track #3)"])
        vtt = self.d / "Movie.cast.fra.vtt"
        self.assertEqual(self.files(), ["Movie.cast.fra.vtt", "Movie.mp4"])
        self.assertIn("Français", vtt.read_text())
        self.assertEqual([s.subtitles for s in FakeNative.instances], [[vtt], [vtt]])
        self.assertEqual(script.asked.count(ASK), 1)
        self.assertIn("fra  in the movie (track #3) → .vtt file for the TV", text)
        self.assertIn("Subtitles: Movie.cast.fra.vtt", text)

    def test_a_single_file_next_to_the_movie_needs_no_second_question(self):
        (self.d / "Movie.en.srt").write_text(SRT.format("Next to it"))
        script, text = self.run_wizard("plain.mp4", True, 6.0, True, TV, "", "done", False)
        self.assertNotIn(WHICH, script.asked)
        vtt = self.d / "Movie.cast.eng.vtt"
        self.assertEqual(FakeNative.instances[0].subtitles, [vtt])
        self.assertIn("Next to it", vtt.read_text())
        self.assertIn("1 file next to it", text)

    def test_no_question_when_there_is_nothing_to_show(self):
        script, text = self.run_wizard("plain.mp4", 6.0, True, TV, "", "done", False)
        self.assertNotIn(ASK, script.asked)
        self.assertEqual(FakeNative.instances[0].subtitles, [])
        self.assertRegex(text, r"Subtitles\s+none")

    def test_subtitles_that_cannot_be_converted_are_reported(self):
        (self.d / "Movie.srt").write_text("this is not a subtitle file\n")
        script, text = self.run_wizard("plain.mp4", True, 6.0, False, False)
        self.assertIn("could not be converted, none will show", text)
        self.assertEqual(self.files(), ["Movie.mp4", "Movie.srt"])


if __name__ == "__main__":
    unittest.main()
