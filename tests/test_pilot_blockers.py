"""Acceptance tests for defects that stop CoffAI working on real cafe data.

Reproduced on commit 3f31343 (18 Nov 2026), where the BLOCKER tests fail and the
GUARD tests pass. Copy to tests/test_pilot_blockers.py. Synthetic input only: a
pass proves software behaviour, never cafe accuracy.
"""
import copy
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import cv2
import numpy as np

from coffee_ops.config import Config
from coffee_ops.dataset import split_manifest, validate_dataset
from coffee_ops.pipeline import Pipeline
from coffee_ops.pos_adapter import MockPOSAdapter, import_orders
from coffee_ops.schema import Detection
from coffee_ops.storage import SQLiteStore
from coffee_ops.video_input import VideoInput

ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 1920, 1080
START = "2026-01-01T09:00:00Z"
FFMPEG = shutil.which("ffmpeg")


def full_hd_config():
    base = Config.load(ROOT / "config/example.json")
    data = copy.deepcopy(base.data)
    data["cameras"][0].update(width=WIDTH, height=HEIGHT, zones=[
        {"id": "counter", "kind": "counter", "polygon": [[0, 0], [900, 0], [900, HEIGHT], [0, HEIGHT]]},
        {"id": "pickup", "kind": "pickup", "polygon": [[1000, 0], [WIDTH, 0], [WIDTH, HEIGHT], [1000, HEIGHT]]}],
        crossing_lines=[{"id": "door", "start": [0, 540], "end": [WIDTH, 540], "inside_side": "positive",
                         "anchor": "center", "hysteresis_pixels": 20, "dwell_seconds": .4, "max_gap_seconds": 1}])
    data["rules"]["authorized_product_zones"] = {}
    data["rules"]["movement_seconds"] = .5
    config = Config(data, base.root)
    config.validate()
    return config


class TempCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.stores = []

    def tearDown(self):
        for store in self.stores:
            store.close()
        self.temp.cleanup()

    def pipeline(self, config):
        store = SQLiteStore(self.root / f"{len(self.stores)}.db")
        self.stores.append(store)
        return Pipeline(config, store, "shop", "run", START, "synthetic", {"version": "fixture"})


class TrackingAndEvents(TempCase):
    def move_cup(self, speed, fps=10):
        """A cup rests on the counter for 4 s, then moves 700 px to pickup. Detector is perfect."""
        pipe, events = self.pipeline(full_hd_config()), []
        duration = 700 / speed
        for i in range(int((4 + duration + 3) * fps)):
            t = i / fps
            x = 600 + 700 * min(1, max(0, (t - 4) / duration))
            events += pipe.process(i, t, [Detection(1, (x - 13, 487, x + 13, 513), .9)])["events"]
        return pipe, events

    def test_blocker_resting_cup_keeps_its_identity_when_it_moves(self):
        for speed in (350, 500, 700):
            with self.subTest(pixels_per_second=speed):
                pipe, events = self.move_cup(speed)
                self.assertEqual(pipe.tracker.next_id - 1, 1, "one physical cup must be one track")
                moves = [(e["source_zone"], e["destination_zone"]) for e in events if e["kind"] == "transferred"]
                self.assertEqual(moves, [("counter", "pickup")])
                self.assertFalse([e for e in events if e["kind"] == "disappeared"])

    def cross_door(self, missed=(), fps=10):
        pipe, events = self.pipeline(full_hd_config()), []
        for i in range(9 * fps):
            y = 100 + 880 * min(1, max(0, (i / fps - 3) / 3))
            box = (910, max(0, y - 90), 1010, min(HEIGHT, y + 90))
            events += pipe.process(i, i / fps, [] if i in missed else [Detection(0, box, .9)])["events"]
        return [e["kind"] for e in events if e["kind"] in {"person_entered", "person_exited"}]

    def test_guard_unbroken_crossing_is_counted_once(self):
        self.assertEqual(self.cross_door(), ["person_entered"])

    def test_blocker_one_missed_detection_does_not_lose_a_crossing(self):
        # The centre crosses the line at frame 45. max_gap_seconds is 1; each gap here is 0.1 s.
        for frame in (44, 45, 46, 47):
            with self.subTest(missed_frame=frame):
                self.assertEqual(self.cross_door({frame}), ["person_entered"])

    def test_guard_gap_longer_than_limit_is_not_bridged(self):
        self.assertEqual(self.cross_door(set(range(38, 55))), [])


class CameraMotion(TempCase):
    @staticmethod
    def background():
        noise = cv2.GaussianBlur((np.random.default_rng(1).random((480, 640)) * 255).astype(np.float32), (0, 0), 6)
        scaled = (noise - noise.min()) / (noise.max() - noise.min()) * 200 + 20
        return cv2.cvtColor(scaled.astype(np.uint8), cv2.COLOR_GRAY2BGR)

    def latched(self, frames, detections=None):
        pipe = self.pipeline(Config.load(ROOT / "config/example.json"))
        for i, image in enumerate(frames):
            pipe.process(i, i * .2, detections[i] if detections else [], image=image)
        return pipe.motion_latched

    def test_guard_static_scene_does_not_latch(self):
        self.assertFalse(self.latched([self.background()[100:340, 100:420].copy()] * 20))

    def test_blocker_slow_drift_is_detected(self):
        # 1 px/frame until zones are wrong by 62% of the frame width; motion_threshold is 0.15.
        scene = self.background()
        self.assertTrue(self.latched([scene[100:340, 100 + i:420 + i].copy() for i in range(200)]))

    def test_blocker_large_person_under_static_camera_does_not_latch(self):
        frames, detections = [], []
        for i in range(7):
            image, x = np.full((240, 320, 3), 128, np.uint8), -100 + 60 * i
            cv2.rectangle(image, (x, 20), (x + 110, 220), (15, 15, 15), -1)
            cv2.rectangle(image, (x + 20, 40), (x + 90, 120), (230, 230, 230), -1)
            left, right = max(0, x), min(320, x + 111)
            frames.append(image)
            detections.append([Detection(0, (left, 20, right, 221), .9)] if right - left > 5 else [])
        self.assertFalse(self.latched(frames, detections))


class SingleCafeDataset(TempCase):
    def manifest(self, policy=None):
        rng, rows = np.random.default_rng(0), []
        for session in range(10):
            for frame in range(3):
                name = f"s{session}_{frame}"
                cv2.imwrite(str(self.root / f"{name}.png"), rng.integers(0, 255, (20, 40, 3), np.uint8))
                (self.root / f"{name}.txt").write_text("0 0.5 0.5 0.5 0.5\n")
                rows.append({"image": f"{name}.png", "label": f"{name}.txt", "width": 40, "height": 20,
                             "camera_id": "cam1", "environment_id": "shop1", "video_id": f"session{session}",
                             "split": "train" if session < 6 else "val" if session < 8 else "test"})
        data = {"dataset_version": "v1", "classes": {"0": "cup"}, "images": rows}
        if policy:
            data["split_policy"] = policy
        path = self.root / f"manifest-{policy}.json"
        path.write_text(json.dumps(data))
        return path

    def test_blocker_one_cafe_can_be_split_and_validated_by_session(self):
        path = self.manifest("session")
        result = split_manifest(str(path))
        self.assertEqual({r["split"] for r in result["images"]}, {"train", "val", "test"})
        by_session = {}
        for row in result["images"]:
            by_session.setdefault(row["video_id"], set()).add(row["split"])
        self.assertTrue(all(len(s) == 1 for s in by_session.values()))
        report = validate_dataset(str(path), 1)
        self.assertTrue(report["valid"], report["errors"])
        self.assertEqual(report["generalization_scope"], "within_camera")

    def test_guard_strict_policy_remains_the_default(self):
        self.assertFalse(validate_dataset(str(self.manifest()), 1)["valid"])

    def test_guard_session_policy_still_rejects_session_leakage(self):
        path = self.manifest("session")
        data = json.loads(path.read_text())
        data["images"][0]["split"] = "test"
        path.write_text(json.dumps(data))
        self.assertFalse(validate_dataset(str(path), 1)["valid"])


class RealPosExport(TempCase):
    """Real exports know terminals and prices. They do not know cameras, zones or our SKU map."""
    row = {"order_id": "A1", "line_id": "1", "timestamp": START, "sku": "COFFEE", "quantity": "1.0",
           "payment_status": "paid", "terminal_id": "POS-1", "unit_price": "3.50", "discount": "0.50"}

    def settings(self):
        base = Config.load(ROOT / "config/example.json")
        data = copy.deepcopy(base.data)
        data["pos"].update(terminals={"POS-1": {"camera_id": "shop", "zone_id": "counter"}},
                           unmapped_sku="quarantine")
        config = Config(data, base.root)
        config.validate()
        return config.data["pos"]

    def test_blocker_export_without_camera_fields_or_full_sku_map_imports(self):
        store = SQLiteStore(self.root / "pos.db")
        self.stores.append(store)
        rows = [self.row, {**self.row, "line_id": "2", "sku": "TSHIRT"}]
        settings = self.settings()
        self.assertEqual(import_orders(store, MockPOSAdapter(rows), settings), 1)
        line = next(iter(store.order_lines()))
        self.assertEqual((line["camera_id"], line["zone_id"], line["quantity"]), ("shop", "counter", 1))
        self.assertEqual([r["sku"] for r in store.records("pos_quarantine")], ["TSHIRT"])
        raw = [r["payload"] for r in store.records("pos_raw")]
        self.assertIn(self.row, raw, "allowlisted columns, prices included, are kept as received")
        self.assertEqual(import_orders(store, MockPOSAdapter(rows), settings), 0, "re-import is idempotent")
        self.assertEqual(len(store.records("pos_quarantine")), 1)

    def test_blocker_columns_outside_the_allowlist_are_never_stored(self):
        store = SQLiteStore(self.root / "private.db")
        self.stores.append(store)
        private = {"customer_name": "Amira Ben Salah", "phone": "+216 20 000 000", "note": "ring twice",
                   "camera_id": "shop", "zone_id": "counter", "revision": "1"}
        rows = [{**self.row, **private}, {**self.row, "line_id": "2", "sku": "TSHIRT", **private}]
        with self.assertLogs("coffee_ops", "WARNING") as logs:
            self.assertEqual(import_orders(store, MockPOSAdapter(rows), self.settings()), 1)
        kept = [r["payload"] for r in store.records("pos_raw")]
        kept += [r["payload"] for r in store.records("pos_quarantine")]
        self.assertEqual([sorted(row) for row in kept], [sorted(self.row)] * 3)
        dumped = "\n".join(store.db.iterdump())  # every table, and the record ids
        message = "\n".join(logs.output)
        for name in ("customer_name", "phone", "note"):
            self.assertIn(name, message)
            self.assertNotIn(private[name], dumped)
            self.assertNotIn(private[name], message)
        # The record id must not be a fingerprint of what was dropped.
        changed = [{**row, "customer_name": "Someone Else"} for row in rows]
        self.assertEqual(import_orders(store, MockPOSAdapter(changed), self.settings()), 0)
        self.assertEqual((len(store.records("pos_raw")), len(store.records("pos_quarantine"))), (2, 1))

    def test_blocker_an_allowed_column_cannot_smuggle_a_nested_object(self):
        store = SQLiteStore(self.root / "nested.db")
        self.stores.append(store)
        for column in ("discount", "channel"):
            with self.subTest(column=column), self.assertRaises(ValueError) as caught:
                import_orders(store, MockPOSAdapter([{**self.row, column: {"customer": "Amira"}}]), self.settings())
            self.assertNotIn("Amira", str(caught.exception))
        self.assertEqual(store.records("pos_raw") + store.records("orders"), [])

    def test_guard_unmapped_sku_is_still_rejected_by_default(self):
        store = SQLiteStore(self.root / "strict.db")
        self.stores.append(store)
        settings = Config.load(ROOT / "config/example.json").data["pos"]
        row = {**self.row, "quantity": "1", "sku": "TSHIRT", "camera_id": "shop", "zone_id": "counter"}
        with self.assertRaises(ValueError):
            import_orders(store, MockPOSAdapter([row]), settings)


@unittest.skipUnless(FFMPEG and importlib.util.find_spec("av"), "ffmpeg and PyAV are required for CCTV-style clips")
class CctvVideoFiles(TempCase):
    def ffmpeg(self, *arguments):
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", *arguments], check=True)

    def clip(self, name="full.mp4"):
        path = self.root / name
        self.ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=10",
                    "-c:v", "libx264", "-movflags", "+faststart", str(path))
        return path

    @staticmethod
    def read(reader, position):
        try:
            return [float(item[position]) for item in reader]
        finally:
            reader.close()

    def readers(self):
        from coffee_ops.video_io import PTSVideoInput
        yield "replay", VideoInput, 1
        yield "annotate-video", PTSVideoInput, 3

    def test_blocker_stream_copied_trim_is_accepted(self):
        # The usual way to export a CCTV excerpt. The edit list hides 83 of 250 stored frames.
        trimmed = self.root / "trimmed.mp4"
        self.ffmpeg("-ss", "3.3", "-i", str(self.clip()), "-c", "copy", str(trimmed))
        for name, reader, position in self.readers():
            with self.subTest(reader=name):
                offsets = self.read(reader(str(trimmed)), position)
                self.assertGreaterEqual(len(offsets), 160)

    def test_guard_genuinely_truncated_file_still_fails(self):
        damaged = self.root / "damaged.mp4"
        content = self.clip().read_bytes()
        damaged.write_bytes(content[:int(len(content) * .6)])
        for name, reader, position in self.readers():
            with self.subTest(reader=name), self.assertRaises((OSError, ValueError)):
                self.read(reader(str(damaged)), position)

    def test_blocker_variable_frame_rate_replay_uses_real_timestamps(self):
        # 25 fps, dropping to 5 fps from 10 s to 20 s like motion-adaptive CCTV.
        path = self.root / "vfr.mp4"
        self.ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=30", "-vf",
                    "select='if(between(t,10,20),not(mod(n,5)),1)'", "-fps_mode", "vfr", "-c:v", "libx264", str(path))
        expected = [n / 25 for n in range(750) if not 250 <= n <= 500 or n % 5 == 0]
        offsets = self.read(VideoInput(str(path)), 1)
        self.assertEqual(len(offsets), len(expected))
        self.assertLess(max(abs(a - b) for a, b in zip(offsets, expected)), .05)


if __name__ == "__main__":
    unittest.main()
