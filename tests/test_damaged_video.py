"""Damaged recordings are refused by default; --skip-corrupt records each gap instead."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from coffee_ops.config import Config
from coffee_ops.schema import utc
from coffee_ops.storage import SQLiteStore

ROOT = Path(__file__).resolve().parents[1]
FFMPEG = shutil.which("ffmpeg")
START = "2026-01-01T00:00:00Z"


class NoDetections:
    def detect(self, frame, frame_index):
        return []

    def close(self):
        pass


@unittest.skipUnless(FFMPEG and importlib.util.find_spec("av"), "ffmpeg and PyAV are required for damaged clips")
class DamagedRecordings(unittest.TestCase):
    """8 s at 25 fps with a keyframe every 25 frames, so damage costs at most one second."""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        for name in ("clip.mp4", "clip.ts", "clip.mkv"):
            subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=320x240:rate=25:duration=8", "-c:v", "libx264", "-g", "25", "-bf", "2",
                            # A fixed picture order, so packet numbers mean the same frames on every FFmpeg.
                            "-sc_threshold", "0", "-b_strategy", "0",
                            "-movflags", "+faststart", str(cls.root / name)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def damaged(self, name, *packets, keep=1.0):
        """Overwrite the payload of the numbered packets and optionally cut the file short."""
        import av
        source = self.root / name
        with av.open(str(source)) as container:
            places = [(p.pos, p.size) for p in container.demux(container.streams.video[0]) if p.size]
        data = bytearray(source.read_bytes())
        for number in packets:
            position, size = places[number]
            if name.endswith(".ts"):  # leave the first transport packet's header so the stream still opens
                position += 188 * 2
            data[position:position + size] = b"\0" * len(data[position:position + size])
        label = f"{packets[0]}-{packets[-1]}-{len(packets)}" if packets else "none"
        target = self.root / f"damaged-{label}-{int(keep * 100)}-{name}"
        target.write_bytes(data[:int(len(data) * keep)])
        return str(target)

    def read(self, path, skip):
        """Offsets and gaps from both recorded-file readers, which must agree."""
        from coffee_ops.video_input import VideoInput
        from coffee_ops.video_io import PTSVideoInput
        results = []
        for reader, position in ((VideoInput(path, skip_corrupt=skip), 1), (PTSVideoInput(path, skip_corrupt=skip), 3)):
            try:
                offsets = [float(item[position]) for item in reader]
                results.append((offsets, [float(offset) for offset, _ in reader.gaps]))
            except (OSError, ValueError) as exc:
                results.append(type(exc))
            finally:
                reader.close()
        self.assertEqual(results[0], results[1])
        if isinstance(results[0], type):
            raise results[0](path)
        return results[0]

    def expect(self, result, lost, gaps):
        offsets, found = result
        expected = [n / 25 for n in range(200) if n not in lost]
        self.assertEqual(len(offsets), len(expected))
        self.assertLess(max(abs(a - b) for a, b in zip(offsets, expected)), .001)
        self.assertEqual(found, gaps)

    def test_refusing_the_file_stays_the_default(self):
        for name in ("clip.mp4", "clip.ts"):
            with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                self.read(self.damaged(name, 60), skip=False)

    def test_skipping_resumes_at_the_next_keyframe_and_records_the_gap(self):
        # MPEG-TS flags the access unit before the overwritten bytes, so its gap opens two frames earlier.
        for name, lost in (("clip.mp4", range(60, 75)), ("clip.ts", range(58, 75))):
            with self.subTest(name=name):
                # Frames between the damage and the keyframe would decode into plausible garbage.
                self.expect(self.read(self.damaged(name, 60), skip=True), lost, [3.0])

    def test_each_damaged_place_is_its_own_gap(self):
        self.expect(self.read(self.damaged("clip.mp4", 60, 130), skip=True),
                    [*range(60, 75), *range(129, 150)], [3.0, 6.0])  # packet 130 shows at frame 129

    def test_damage_at_the_start_keeps_the_original_timestamps(self):
        self.expect(self.read(self.damaged("clip.mp4", 0), skip=True), range(25), [1.0])

    def test_damage_after_the_last_keyframe_is_a_trailing_gap_not_truncation(self):
        self.expect(self.read(self.damaged("clip.mp4", 190), skip=True), range(189, 200), [8.0])  # packet 190 shows at frame 189

    def test_a_cut_off_file_still_fails_with_the_flag(self):
        cases = {"cut mp4": self.damaged("clip.mp4", keep=.6), "cut mkv": self.damaged("clip.mkv", keep=.6),
                 "cut ts": self.damaged("clip.ts", keep=.5), "damaged and cut": self.damaged("clip.mp4", 60, keep=.6),
                 "bad last packet": self.damaged("clip.mp4", 199),
                 # What a preallocated recording can look like after a power cut.
                 "zero-filled last packets": self.damaged("clip.mp4", *range(190, 200)),
                 "zero-filled tail": self.damaged("clip.mp4", *range(120, 200))}
        for label, path in cases.items():
            with self.subTest(label), self.assertRaises((OSError, ValueError)):
                self.read(path, skip=True)

    def test_a_replay_marks_the_frame_after_a_gap_unreliable(self):
        from coffee_ops.runtime import replay
        store = SQLiteStore(self.root / "replay.db")
        try:
            health = replay(Config.load(ROOT / "config/example.json"), store, NoDetections(),
                            self.damaged("clip.mp4", 60), "shop", "gap", START, {"version": "fixture"},
                            skip_corrupt=True)
            gaps = store.records("capture_gaps")
            frames = {row["frame"]: row["reliable"] for row in store.records("frames")}
        finally:
            store.close()
        self.assertEqual((health["status"], health["capture_gaps"], len(gaps)), ("completed", 1, 1))
        self.assertEqual(utc(gaps[0]["timestamp"]), utc("2026-01-01T00:00:03Z"))
        self.assertIn("damaged", gaps[0]["reason"])
        self.assertEqual([index for index, reliable in frames.items() if not reliable], [60])

    def test_an_annotated_review_records_the_gap(self):
        from coffee_ops.video_review import review_video
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps({"purpose": "pipeline_fixture_not_model_accuracy", 
                                       "frames": [{"frame": n, "detections": []} for n in range(200)]}), encoding="utf-8")
        database = self.root / "review.db"
        review_video(Config.load(ROOT / "config/example.json"), self.damaged("clip.mp4", 60), self.root / "review",
                     "shop", "review", START, database=database, fixture=fixture, skip_corrupt=True)
        store = SQLiteStore(database)
        try:
            self.assertEqual(len(store.records("capture_gaps")), 1)
        finally:
            store.close()

    def test_the_flag_is_refused_for_live_capture(self):
        from coffee_ops.video_input import VideoInput
        with self.assertRaises(ValueError):
            VideoInput(0, live=True, skip_corrupt=True)


if __name__ == "__main__":
    unittest.main()
