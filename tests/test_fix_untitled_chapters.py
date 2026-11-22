"""A movie whose chapters have no titles (common in MKV rips) came out with a chapter reference to a track ffmpeg never
wrote, so every read of the .cast.mp4 printed "Referenced QT chapter track not found" and the decode test failed it.
Untitled chapters are now left out; titled ones are kept."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from castmymovie import engine  # noqa: E402
from common import AAC, H264, HAVE_FFMPEG, audio_src, ff, video_src  # noqa: E402


def chapters_file(d: Path, titles: list) -> Path:
    meta = d / "chapters.txt"
    meta.write_text(";FFMETADATA1\n" + "".join(
        f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={i * 1000}\nEND={(i + 1) * 1000}\n" + (f"title={t}\n" if t else "")
        for i, t in enumerate(titles)))
    return meta


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Chapters(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="castmymovie-chapters-"))
        self.addCleanup(shutil.rmtree, self.d, True)

    def convert(self, titles: list):
        movie = self.d / "Movie.mkv"
        # H.264/AAC in Matroska: only a remux to MP4 is needed
        ff(*video_src("320x180", 3), *audio_src(dur=3), "-i", str(chapters_file(self.d, titles)),
           "-map", "0:v", "-map", "1:a", "-map_chapters", "2", *H264, *AAC, str(movie))
        sc = engine.scan(movie)
        out = engine.convert(sc, engine.analyze(sc))
        self.assertTrue(out.converted)
        return out

    def warnings(self, path: Path) -> str:
        return subprocess.run(["ffprobe", "-v", "error", str(path)], capture_output=True, text=True).stderr.strip()

    def test_untitled_chapters_are_dropped_and_the_output_reads_cleanly(self):
        out = self.convert(["", "", ""])
        self.assertEqual(out.verification.problems, [])
        self.assertEqual(self.warnings(out.video), "")
        self.assertEqual(engine.probe(out.video)["chapters"], [])

    def test_titled_chapters_are_kept(self):
        out = self.convert(["Opening", "", "Finale"])
        self.assertEqual(out.verification.problems, [])
        self.assertEqual(self.warnings(out.video), "")
        titles = [c.get("tags", {}).get("title", "") for c in engine.probe(out.video)["chapters"]]
        # ffmpeg reads the untitled middle chapter back with its neighbour's title; only the named ones matter here
        self.assertEqual(len(titles), 3)
        self.assertEqual((titles[0], titles[-1]), ("Opening", "Finale"))


if __name__ == "__main__":
    unittest.main()
