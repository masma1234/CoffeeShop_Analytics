"""AVI stores time slots, not presentation times: B-frames and dropped frames must still be timed right."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from coffee_ops.config import Config

ROOT = Path(__file__).resolve().parents[1]
FFMPEG = shutil.which("ffmpeg")
DROPPED = "select='not(between(n,20,29))'"  # 2 s at 25 fps without source frames 20-29


def read(path, skip=False):
    """(offset, pixels) from the decoder both recorded-file readers use, without starting a worker."""
    import av
    from coffee_ops.video_io import decode_frames
    with av.open(str(path)) as container:
        return [(float(offset), frame.to_ndarray(format="bgr24"))
                for _, frame, offset, _ in decode_frames(container, container.streams.video[0], skip)
                if frame is not None]


@unittest.skipUnless(FFMPEG and importlib.util.find_spec("av"), "ffmpeg and PyAV are required for AVI clips")
class AviTimestamps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import av
        cls.av_errors = av.error.FFmpegError
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def encode(self, name, bframes, *extra, size="160x120"):
        target = self.root / name
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc2=size={size}:rate=25:duration=2", *extra, "-c:v", "libx264", "-g", "25",
                        "-bf", str(bframes), "-sc_threshold", "0", "-b_strategy", "0", str(target)], check=True)
        return str(target)

    def copy(self, source, name):
        """Same packets in an AVI: its time slots come from the source's timestamps."""
        target = self.root / name
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", source, "-c", "copy",
                        str(target)], check=True)
        return str(target)

    def slots(self, path):
        """File position and size of every stored picture."""
        import av
        with av.open(path) as container:
            return [(p.pos, p.size) for p in container.demux(container.streams.video[0]) if p.size]

    def assert_seconds(self, frames, expected):
        self.assertEqual(len(frames), len(expected))
        self.assertLess(max(abs(offset - want) for (offset, _), want in zip(frames, expected)), .001)

    def test_b_frames_are_timed_by_presentation_order(self):
        for bframes in (1, 2, 3):
            with self.subTest(bframes=bframes):
                self.assert_seconds(read(self.encode(f"plain{bframes}.avi", bframes)), [n / 25 for n in range(50)])

    def test_both_readers_use_these_timestamps(self):
        from coffee_ops.video_input import VideoInput
        from coffee_ops.video_io import PTSVideoInput
        path = self.encode("readers.avi", 2)
        expected = [n / 25 for n in range(50)]
        for kind, at in ((VideoInput, 1), (PTSVideoInput, 3)):
            reader = kind(path)
            try:
                offsets = [float(item[at]) for item in reader]
            finally:
                reader.close()
            with self.subTest(kind.__name__):
                self.assertEqual(len(offsets), len(expected))
                self.assertLess(max(abs(a - b) for a, b in zip(offsets, expected)), .001)

    def test_dropped_frames_stay_real_gaps_on_the_right_pictures(self):
        kept = [n / 25 for n in range(50) if not 20 <= n < 30]
        for bframes in (0, 1, 2, 3):
            source = self.encode(f"drop{bframes}.mp4", bframes, "-vf", DROPPED, "-fps_mode", "passthrough")
            # Encoded straight to AVI one slot is one frame; copied from MP4 one frame spans several slots.
            direct = self.encode(f"drop{bframes}.avi", bframes, "-vf", DROPPED, "-fps_mode", "passthrough")
            reference = read(source)
            self.assert_seconds(reference, kept)
            for path in (direct, self.copy(source, f"copy{bframes}.avi")):
                with self.subTest(path=Path(path).name):
                    frames = read(path)
                    self.assert_seconds(frames, kept)
                    self.assertTrue(all((a == b).all() for (_, a), (_, b) in zip(frames, reference)))

    def test_cut_off_and_damaged_files_stay_refused(self):
        for bframes in (0, 2):
            path = self.encode(f"whole{bframes}.avi", bframes)
            data = bytearray(Path(path).read_bytes())
            places = self.slots(path)
            zeroed, headerless = data.copy(), data.copy()
            position, size = places[30]
            zeroed[position + 8:position + 8 + size] = bytes(size)
            headerless[position:position + 8 + size] = bytes(8 + size)
            piped = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                                    "testsrc2=size=160x120:rate=25:duration=2", "-c:v", "libx264", "-bf", str(bframes),
                                    "-f", "avi", "pipe:1"], check=True, capture_output=True).stdout
            cases = {"cut mid picture": data[:places[30][0] + places[30][1] // 2],
                     "cut between pictures": data[:places[30][0]],
                     "last picture missing": data[:places[-1][0]],
                     "payload zeroed": zeroed,
                     "picture and its header zeroed": headerless,
                     "header never finalised": piped,
                     "header never finalised, cut": piped[:len(piped) // 2]}
            for label, content in cases.items():
                target = self.root / f"refused-{bframes}-{label.replace(' ', '-')}.avi"
                target.write_bytes(content)
                for skip in (False, True):
                    # Without B-frames --skip-corrupt may record reported damage as a gap, as for MP4.
                    if skip and not bframes and label == "payload zeroed":
                        continue
                    with self.subTest(label, bframes=bframes, skip=skip), self.assertRaises((OSError, ValueError, self.av_errors)):
                        read(str(target), skip)

    def test_the_review_journal_holds_the_recovered_timestamps(self):
        from coffee_ops.video_review import review_video
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps({"purpose": "pipeline_fixture_not_model_accuracy",
                                       "frames": [{"frame": n, "detections": []} for n in range(40)]}), encoding="utf-8")
        path = self.encode("journal.avi", 2, "-vf", DROPPED, "-fps_mode", "passthrough", size="320x240")
        output = self.root / "review"
        review_video(Config.load(ROOT / "config/example.json"), path, output, "shop", "review", "2026-01-01T00:00:00Z",
                     database=self.root / "review.db", fixture=fixture)
        rows = [json.loads(line) for line in (output / "frames.jsonl").read_text(encoding="utf-8").splitlines()]
        first = rows[0]["source_pts"]
        self.assertEqual([round((row["source_pts"] - first) / 25, 3) for row in rows],
                         [round(row["seconds"], 3) for row in rows])
        self.assertAlmostEqual(rows[20]["seconds"] - rows[19]["seconds"], 11 / 25)


if __name__ == "__main__":
    unittest.main()
