"""Edges of the section 3 fixes that the acceptance tests do not reach. Synthetic only."""
import copy
import importlib.util
import json
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from coffee_ops.config import Config
from coffee_ops.event_engine import EventEngine
from coffee_ops.motion import CameraMotion
from coffee_ops.pipeline import Pipeline
from coffee_ops.pos_adapter import MockPOSAdapter, import_orders
from coffee_ops.schema import Detection, Observation
from coffee_ops.storage import SQLiteStore
from coffee_ops.video_input import _decode
from coffee_ops.video_review import prepare_video

ROOT = Path(__file__).resolve().parents[1]


def example():
    base = Config.load(ROOT / "config/example.json")
    return Config(copy.deepcopy(base.data), base.root)


def scene():
    noise = cv2.GaussianBlur((np.random.default_rng(1).random((480, 640)) * 255).astype(np.float32), (0, 0), 6)
    scaled = (noise - noise.min()) / (noise.max() - noise.min()) * 200 + 20
    return cv2.cvtColor(scaled.astype(np.uint8), cv2.COLOR_GRAY2BGR)


class CameraShift(unittest.TestCase):
    def check(self, *images):
        motion = CameraMotion(example().camera("shop")["motion_threshold"])
        return [motion.check(image, []) for image in images]

    def test_one_off_shift_of_one_eighth_of_the_width_is_detected(self):
        image = scene()
        self.assertEqual(self.check(image[100:340, 100:420], image[100:340, 140:460])[-1], "moved")

    def test_blank_view_after_a_usable_reference_is_unknown_not_still(self):
        image = scene()[100:340, 100:420]
        self.assertEqual(self.check(image, image, np.zeros_like(image))[1:], ["still", "unknown"])

    def test_view_that_stays_unverifiable_makes_frames_unreliable(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteStore(Path(folder) / "ops.db")
            try:
                pipe = Pipeline(example(), store, "shop", "run", "2026-01-01T00:00:00Z", "synthetic", {"version": "fixture"})
                image = scene()[100:340, 100:420].copy()
                pipe.process(0, 0, [], image=image)
                for i in range(1, 8):
                    pipe.process(i, i * .5, [], image=np.zeros_like(image))
                reliable = [row["reliable"] for row in store.records("frames")]
                self.assertEqual(reliable, [True] * 6 + [False] * 2)
                self.assertFalse(pipe.motion_latched)
            finally:
                store.close()


class LowFrameRate(unittest.TestCase):
    def test_fast_cup_keeps_one_identity_at_five_frames_per_second(self):
        data = example()
        data.data["cameras"][0].update(width=1920, height=1080, zones=[])
        data.data["rules"]["authorized_product_zones"] = {}
        for speed in (500, 700, 900):
            with self.subTest(pixels_per_second=speed), tempfile.TemporaryDirectory() as folder:
                store = SQLiteStore(Path(folder) / "ops.db")
                try:
                    pipe = Pipeline(data, store, "shop", "run", "2026-01-01T00:00:00Z", "synthetic", {"version": "fixture"})
                    for i in range(40):
                        x = 100 + speed * min(1.5, max(0, i / 5 - 4))
                        pipe.process(i, i / 5, [Detection(1, (x, 500, x + 26, 526), .9)])
                    self.assertEqual(pipe.tracker.next_id - 1, 1)
                finally:
                    store.close()


class PosEdges(unittest.TestCase):
    row = {"order_id": "A1", "line_id": "1", "timestamp": "2026-01-01T09:00:00Z", "sku": "COFFEE",
           "quantity": "1", "payment_status": "paid", "terminal_id": "POS-1"}

    def settings(self):
        config = example()
        config.data["pos"].update(terminals={"POS-1": {"camera_id": "shop", "zone_id": "counter"}},
                                  unmapped_sku="quarantine")
        config.validate()
        return config.data["pos"]

    def test_bad_rows_still_abort_the_whole_file(self):
        for change in ({"quantity": "1.5"}, {"quantity": "0"}, {"terminal_id": "POS-9"},
                       {"sku": "TSHIRT", "quantity": "-1"}, {"payment_status": "maybe"}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                store = SQLiteStore(Path(folder) / "pos.db")
                try:
                    rows = [self.row, {**self.row, "line_id": "2", **change}]
                    with self.assertRaises(ValueError):
                        import_orders(store, MockPOSAdapter(rows), self.settings())
                    self.assertEqual(store.records("pos_raw") + store.records("orders"), [])
                finally:
                    store.close()

    def test_terminal_must_map_to_a_configured_zone(self):
        config = example()
        config.data["pos"]["terminals"] = {"POS-1": {"camera_id": "shop", "zone_id": "nowhere"}}
        with self.assertRaises(ValueError):
            config.validate()


class Defaults(unittest.TestCase):
    def exit_events(self, **rules):
        config = example()
        config.data["rules"].update(rules)
        config.validate()
        engine = EventEngine(config, "shop", "run")
        events = []
        for i, box in enumerate([(20, 20, 50, 80)] * 2 + [(240, 20, 270, 80)] * 2):
            events += engine.update([Observation(1, 0, box, .9, 0, i, 3, False, 1)], i, i)[0]
        return [e["kind"] for e in events]

    def test_possible_unpaid_exit_is_off_unless_enabled(self):
        self.assertNotIn("possible_unpaid_exit", self.exit_events())
        self.assertIn("possible_unpaid_exit", self.exit_events(possible_unpaid_exit=True))

    @unittest.skipUnless(importlib.util.find_spec("av"), "Optional PyAV video environment required")
    def test_prepared_config_states_which_thresholds_it_uses(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "model").mkdir()
            (root / "model/config.json").write_text(json.dumps(
                {"model_type": "rt_detr_v2", "id2label": {"0": "person", "1": "bottle", "2": "cup", "3": "cake"}}))
            (root / "model/model.safetensors").write_bytes(b"not loaded by prepare-video")
            (root / "model/preprocessor_config.json").write_text("{}")
            writer = cv2.VideoWriter(str(root / "clip.avi"), cv2.VideoWriter.fourcc(*"MJPG"), 5, (64, 48))
            writer.write(np.zeros((48, 64, 3), np.uint8))
            writer.release()
            for policy, expected in (("measured", [.55, .45, .55, .25]), ("uniform", [.25] * 4)):
                prepare_video(str(root / "clip.avi"), root / policy, root / "model", thresholds=policy)
                config = Config.load(root / policy / "config.json")
                self.assertEqual([config.catalog[i]["threshold"] for i in range(4)], expected)
                self.assertEqual(config.camera("video")["thresholds"],
                                 {str(i): expected[i] for i in range(3)})
                info = json.loads((root / policy / "video_info.json").read_text())
                self.assertEqual(info["threshold_policy"], policy)

    @unittest.skipUnless(importlib.util.find_spec("av"), "Optional PyAV video environment required")
    def test_prepared_config_counts_people_tables_drinks_and_food(self):
        products = ["bottle", "wine glass", "cup", "bowl", "sandwich", "pizza", "donut", "cake"]
        names = ["person", *products, "diningtable", "chair"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "model").mkdir()
            (root / "model/config.json").write_text(json.dumps(
                {"model_type": "rt_detr_v2", "id2label": {str(i): n for i, n in enumerate(names)}}))
            (root / "model/model.safetensors").write_bytes(b"not loaded by prepare-video")
            (root / "model/preprocessor_config.json").write_text("{}")
            writer = cv2.VideoWriter(str(root / "clip.avi"), cv2.VideoWriter.fourcc(*"MJPG"), 5, (64, 48))
            writer.write(np.zeros((48, 64, 3), np.uint8))
            writer.release()
            prepare_video(str(root / "clip.avi"), root / "out", root / "model")
            classes = {c["name"]: c for c in Config.load(root / "out/config.json").catalog.values()}
            self.assertEqual({n: c["kind"] for n, c in classes.items() if c["enabled"]},
                             {"person": "person", "diningtable": "other", **dict.fromkeys(products, "product")})
            # Measured thresholds are unchanged; every class without one keeps the default.
            self.assertEqual({n: classes[n]["threshold"] for n in names},
                             {**dict.fromkeys(names, .25), "person": .55, "bottle": .45, "cup": .55})


class ReplayWithoutPyAV(unittest.TestCase):
    def test_recorded_file_falls_back_to_opencv(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "clip.avi")
            writer = cv2.VideoWriter(path, cv2.VideoWriter.fourcc(*"MJPG"), 5, (64, 48))
            for _ in range(3):
                writer.write(np.zeros((48, 64, 3), np.uint8))
            writer.release()
            output = queue.Queue()
            with patch("coffee_ops.video_input.importlib.util.find_spec", return_value=None):
                _decode(path, False, output, threading.Event(), None)
            items = [output.get_nowait() for _ in range(output.qsize())]
            self.assertEqual([item[1][1] for item in items if item[0] == "frame"], [0.0, 0.2, 0.4])
            self.assertEqual(items[-1], ("eof", 3))


if __name__ == "__main__":
    unittest.main()
