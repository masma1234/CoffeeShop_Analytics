"""Regressions found by the independent review of the footage-ready branch."""
import importlib.util
import json
import tempfile
from types import SimpleNamespace
import unittest
from collections import Counter
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from coffee_ops.video_io import _declared_end
from coffee_ops.cli import main
from coffee_ops.config import Config
from coffee_ops.pilot_evaluation import bootstrap, detection_stats, evaluate_sessions
from coffee_ops.pipeline import Pipeline
from coffee_ops.reporting import purge_frames
from coffee_ops.runtime import replay
from coffee_ops.schema import Detection
from coffee_ops.storage import SQLiteStore
from coffee_ops.tiles import merge
from coffee_ops.video_input import VideoInput
from test_live import Detector, camera
from test_pilot_blockers import full_hd_config
from test_pilot_evaluation import manifest, session

ROOT = Path(__file__).resolve().parents[1]
HAS_AV = importlib.util.find_spec("av") is not None


class TempCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def store(self, name="ops.db"):
        store = SQLiteStore(self.root / name)
        self.addCleanup(store.close)
        return store

    def pipeline(self, config, store=None, start="2026-01-01T09:00:00Z", run="run"):
        return Pipeline(config, store or self.store(), "shop", run, start, "synthetic", {"version": "fixture"})


class TwoObjects(TempCase):
    def test_another_object_appearing_elsewhere_does_not_inherit_the_identity(self):
        # One vanishes above the door line, a different one appears well below it 0.4 s later.
        for class_id, box in ((0, (900, 390, 1000, 570)), (1, (940, 487, 966, 513))):
            with self.subTest(class_id=class_id):
                pipe = self.pipeline(full_hd_config(), self.store(f"{class_id}.db"))
                events = []
                for i in range(40):
                    if i < 20:
                        detections = [Detection(class_id, box, .9)]
                    elif i < 23:
                        detections = []
                    else:
                        moved = (box[0], box[1] + 350, box[2], box[3] + 350)
                        detections = [Detection(class_id, moved, .9)]
                    events += pipe.process(i, i / 10, detections)["events"]
                self.assertEqual(pipe.tracker.next_id - 1, 2)
                self.assertFalse([e for e in events if e["kind"] in {"person_entered", "transferred"}])


class Crops(unittest.TestCase):
    def test_whole_box_keeps_the_best_score_and_every_fragment_is_removed(self):
        full = ((0, 0, 320, 240), [Detection(1, (80, 100, 160, 130), .12)])
        left = ((0, 0, 100, 240), [Detection(1, (80, 100, 100, 130), .5)])
        right = ((140, 0, 320, 240), [Detection(1, (0, 100, 20, 130), .9)])
        kept = merge([full, left, right], 320, 240)
        self.assertEqual([(d.bbox, d.confidence) for d in kept], [((80, 100, 160, 130), .9)])


@unittest.skipUnless(HAS_AV, "Optional PyAV video environment required")
class TruncatedMatroska(TempCase):
    def test_half_a_file_without_a_frame_count_is_rejected(self):
        import av
        path = self.root / "clip.mkv"
        with av.open(str(path), "w") as container:
            stream = container.add_stream("mpeg4", rate=10)
            stream.width, stream.height, stream.pix_fmt = 128, 96, "yuv420p"
            noise = np.random.default_rng(1).integers(0, 255, (96, 128, 3), np.uint8)
            for i in range(100):
                frame = av.VideoFrame.from_ndarray(np.roll(noise, i, 1), format="bgr24")
                frame.pts, frame.time_base = i, Fraction(1, 10)
                for packet in stream.encode(frame):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)

        def read(source):
            reader = VideoInput(str(source))
            try:
                return len(list(reader))
            finally:
                reader.close()

        self.assertEqual(read(path), 100)
        cut = self.root / "cut.mkv"
        cut.write_bytes(path.read_bytes()[:path.stat().st_size // 2])
        with self.assertRaisesRegex(OSError, "Truncated"):
            read(cut)

    def test_a_long_final_frame_is_not_truncation(self):
        import av
        path = self.root / "held.mkv"
        with av.open(str(path), "w") as container:
            stream = container.add_stream("mpeg4", rate=10)
            stream.width, stream.height, stream.pix_fmt = 128, 96, "yuv420p"
            stream.codec_context.time_base = Fraction(1, 1000)
            noise = np.random.default_rng(1).integers(0, 255, (96, 128, 3), np.uint8)
            packets = []
            for i in range(30):
                frame = av.VideoFrame.from_ndarray(np.roll(noise, i, 1), format="bgr24")
                frame.pts, frame.time_base = i * 100, Fraction(1, 1000)
                packets += stream.encode(frame)
            packets += stream.encode()
            for packet in packets:
                packet.duration = 8000 if packet is packets[-1] else 100  # held, as motion-triggered CCTV writes
                container.mux(packet)

        def read(source):
            reader = VideoInput(str(source))
            try:
                return len(list(reader))
            finally:
                reader.close()

        self.assertEqual(read(path), 30)
        cut = self.root / "held-cut.mkv"
        cut.write_bytes(path.read_bytes()[:path.stat().st_size * 3 // 4])  # past the keyframe
        with self.assertRaisesRegex(OSError, "Truncated"):
            read(cut)


class AfterPurge(TempCase):
    def test_footage_from_a_purged_day_is_refused(self):
        store, config = self.store(), Config.load(ROOT / "config/example.json")
        self.pipeline(config, store).process(0, 0, [])
        purge_frames(store, "2026-01-02", self.root / "backup.db")
        with self.assertRaisesRegex(ValueError, "purged"):
            self.pipeline(config, store, run="late")
        self.pipeline(config, store, start="2026-01-02T09:00:00Z", run="next")


class QuarantineIsReported(TempCase):
    def test_import_says_how_many_rows_were_set_aside(self):
        data = json.loads((ROOT / "config/example.json").read_text(encoding="utf-8"))
        data["pos"].update(mode="file", unmapped_sku="quarantine",
                           terminals={"POS-1": {"camera_id": "shop", "zone_id": "counter"}})
        (self.root / "config.json").write_text(json.dumps(data))
        (self.root / "pos.csv").write_text(
            "order_id,line_id,timestamp,sku,quantity,payment_status,terminal_id\n"
            "A1,1,2026-01-01T09:00:00Z,COFFEE,1,paid,POS-1\nA1,2,2026-01-01T09:00:00Z,TSHIRT,1,paid,POS-1\n")
        output = self.root / "result.json"
        self.assertEqual(main(["--config", str(self.root / "config.json"), "--db", str(self.root / "pos.db"),
                               "--output", str(output), "import-pos", "--file", str(self.root / "pos.csv")]), 0)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")),
                         {"imported_lines": 1, "quarantined_lines": 1})


class Intervals(TempCase):
    def test_a_resample_without_an_event_kind_counts_as_zero(self):
        classes = {1: "coffee_cup"}
        stats = detection_stats([], classes, {1: .5})[0]
        sessions = [{"detection": stats, "tracking": {}, "coverage": Counter(), "proposals_supplied": True,
                     "events": {"exposure": 3600, "kinds": {"removed": Counter(fp=1)} if i == 0 else {}}}
                    for i in range(5)]
        interval = bootstrap(sessions, classes, 500, 42)["events.removed.false_events_per_hour"]
        self.assertEqual(interval[0], 0)

    def test_average_precision_needs_raw_proposals(self):
        entry = session(self.root, "a")
        del entry["detections"]
        report = evaluate_sessions(Config.load(ROOT / "config/example.json"), manifest(self.root, [entry]),
                                   self.root / "out")
        cup = report["pooled"]["detection"]["per_class"]["coffee_cup"]
        self.assertEqual((cup["AP50"], cup["AP50_95"]), (None, None))
        self.assertIsNone(report["pooled"]["detection"]["mAP50"])
        self.assertEqual(report["precision_recall_curves"], {})

    def test_coverage_is_unknown_without_reviewed_events(self):
        entry = session(self.root, "a")
        truth = json.loads((self.root / entry["truth"]).read_text())
        del truth["events"]
        (self.root / entry["truth"]).write_text(json.dumps(truth))
        report = evaluate_sessions(Config.load(ROOT / "config/example.json"), manifest(self.root, [entry]),
                                   self.root / "out")
        self.assertIsNone(report["pooled"]["coverage"]["coverage"])


class LiveRunIdentity(TempCase):
    def test_reusing_a_run_id_fails_at_once_instead_of_reconnecting(self):
        store, config, waits = self.store(), Config.load(ROOT / "config/example.json"), []
        for attempt in range(2):
            reader, opened = camera(([10.0], None))
            with patch("coffee_ops.runtime.VideoInput", reader), patch("coffee_ops.runtime.time.sleep", waits.append):
                arguments = (config, store, Detector(), "0", "shop", "same", None, {"version": "fixture"})
                if not attempt:
                    replay(*arguments, live=True)
                    continue
                with self.assertRaisesRegex(ValueError, "immutable"):
                    replay(*arguments, live=True)
        self.assertEqual((len(opened), waits), (1, []))


class CameraCheck(TempCase):
    def test_health_says_when_camera_movement_cannot_be_checked(self):
        config = Config.load(ROOT / "config/example.json")
        noise = cv2.GaussianBlur(np.random.default_rng(1).integers(0, 255, (240, 320, 3), np.uint8), (0, 0), 3)
        noise = cv2.normalize(noise, None, 0, 255, cv2.NORM_MINMAX)
        for name, image, expected in (("blank", np.zeros((240, 320, 3), np.uint8), "unverifiable"),
                                      ("textured", noise, "still")):
            with self.subTest(name):
                pipe = self.pipeline(config, self.store(f"{name}.db"))
                for i in range(30):
                    pipe.process(i, i / 5, [], image=image)
                self.assertEqual(pipe.health("running")["camera_motion_check"], expected)


class DurationTag(unittest.TestCase):
    def test_an_unreadable_tag_is_ignored(self):
        container = SimpleNamespace(duration=None, streams=[])
        for tag in ("", "N/A", "12", "00:aa:00"):
            stream = SimpleNamespace(metadata={"DURATION": tag}, duration=None)
            self.assertIsNone(_declared_end(container, stream), tag)


if __name__ == "__main__":
    unittest.main()
