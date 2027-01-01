"""Optional second detector pass for drinks. Off by default; no accuracy is claimed here."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np

from coffee_ops import video_overlay
from coffee_ops.cli import parser
from coffee_ops.config import Config
from coffee_ops.detector import YOLODetector, _rtdetr_worker
from coffee_ops.event_engine import EventEngine
from coffee_ops.reporting import current_status
from coffee_ops.schema import Observation, now
from coffee_ops.storage import SQLiteStore
from coffee_ops.tiles import object_pixels

ROOT = Path(__file__).resolve().parents[1]
DRINK_PASS = {"image_size": 960, "classes": ["coffee_cup"]}


def option_config(**drink_pass) -> Config:
    """The example shop with RT-DETR, the option on and no other non-person class."""
    config = Config.load(ROOT / "config/example.json")
    config.data["model"].update(backend="rtdetr_v2", checkpoint_directory="x", image_size=512,
                                drink_pass={**DRINK_PASS, **drink_pass})
    config.data["classes"][2]["enabled"] = False
    return config


def seen(track_id, class_id, box, missed=False):
    return Observation(track_id, class_id, box, .9, 0, 0, 3, missed, int(missed))


PERSON = seen(1, 0, (20, 20, 50, 80))
CUP = seen(2, 1, (60, 60, 70, 70))
SECOND_CUP = seen(3, 1, (90, 60, 100, 70))


class ConfigTests(unittest.TestCase):
    def test_the_option_loads_and_is_absent_by_default(self):
        option_config().validate()
        self.assertNotIn("drink_pass", Config.load(ROOT / "config/example.json").data["model"])

    def test_invalid_option_settings_are_rejected(self):
        def yolo(data): data["model"]["backend"] = "yolo"
        def crops(data): data["cameras"][0]["crops"] = [[0, 0, 100, 100]]
        def other_class(data): data["classes"][2]["enabled"] = True
        def disabled_drink(data): data["classes"][1]["enabled"] = False
        def unknown(data): data["model"]["drink_pass"]["classes"] = ["tea"]
        def not_a_product(data): data["model"]["drink_pass"]["classes"] = ["person"]
        def empty(data): data["model"]["drink_pass"]["classes"] = []
        def size(data): data["model"]["drink_pass"]["image_size"] = 31
        def extra(data): data["model"]["drink_pass"]["threshold"] = .1
        for change in (yolo, crops, other_class, disabled_drink, unknown, not_a_product, empty, size, extra):
            with self.subTest(change.__name__):
                config = option_config()
                data = copy.deepcopy(config.data)
                change(data)
                with self.assertRaises(ValueError):
                    Config(data, config.root).validate()

    def test_size_check_uses_the_size_at_which_drinks_are_detected(self):
        config = option_config()
        self.assertEqual(object_pixels(config, "shop", 600)["image_size"], 960)

    def test_prepare_video_has_the_flag_off_by_default(self):
        base = ["prepare-video", "--source", "a", "--directory", "b"]
        self.assertFalse(parser().parse_args(base).drinks_at_960)
        self.assertTrue(parser().parse_args([*base, "--drinks-at-960"]).drinks_at_960)


@unittest.skipUnless(importlib.util.find_spec("av"), "Optional PyAV video environment required")
class PrepareVideoTests(unittest.TestCase):
    def test_option_disables_food_and_tables_and_changes_no_threshold(self):
        from coffee_ops.video_review import prepare_video
        names = ["person", "bottle", "wine glass", "cup", "bowl", "sandwich", "pizza", "donut", "cake", "diningtable"]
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
            prepare_video(str(root / "clip.avi"), root / "off", root / "model")
            prepare_video(str(root / "clip.avi"), root / "on", root / "model", drinks_at_960=True)
            off, on = (Config.load(root / name / "config.json") for name in ("off", "on"))
        self.assertNotIn("drink_pass", off.data["model"])
        self.assertEqual(on.data["model"]["drink_pass"], {"image_size": 960, "classes": ["bottle", "wine glass", "cup"]})
        self.assertEqual(on.data["model"]["image_size"], 512)
        self.assertEqual({c["name"] for c in on.catalog.values() if c["enabled"]},
                         {"person", "bottle", "wine glass", "cup"})
        self.assertEqual({c["name"]: c["threshold"] for c in on.catalog.values()},
                         {c["name"]: c["threshold"] for c in off.catalog.values()})
        self.assertEqual(on.camera("video")["thresholds"], off.camera("video")["thresholds"])


class TableOutputTests(unittest.TestCase):
    def table(self, config, reliable=True, doubtful=None, tracks=(PERSON, CUP, SECOND_CUP)):
        _, tables = EventEngine(config, "shop", "r").update(list(tracks), 0, 0, reliable, doubtful)
        return tables[0]

    def test_option_counts_drinks_per_table_and_reports_no_food(self):
        table = self.table(option_config())
        self.assertEqual((table["people"], table["drinks"], table["food"]), (1, 2, "not available"))

    def test_one_object_seen_as_two_drink_classes_counts_once(self):
        config = option_config()
        config.data["classes"][2].update(enabled=True, kind="product")  # a second drink class
        config.data["model"]["drink_pass"]["classes"] = ["coffee_cup", "table"]
        same_box = seen(4, 2, (60, 60, 70, 71))
        table = self.table(config, tracks=(PERSON, CUP, same_box, SECOND_CUP))
        self.assertEqual(table["drinks"], 2)

    def test_records_are_unchanged_when_the_option_is_off(self):
        table = self.table(Config.load(ROOT / "config/example.json"))
        self.assertNotIn("drinks", table)
        self.assertNotIn("food", table)

    def test_an_unreliable_frame_has_unknown_drinks_not_zero(self):
        table = self.table(option_config(), reliable=False, tracks=())
        self.assertIsNone(table["drinks"])
        self.assertEqual(table["food"], "not available")

    def test_doubt_about_a_person_does_not_hide_the_drinks(self):
        table = self.table(option_config(), doubtful=[(20, 20, 50, 80)], tracks=(CUP,))
        self.assertIsNone(table["people"])
        self.assertEqual(table["drinks"], 1)

    def test_stopped_worker_reports_drinks_unknown(self):
        stamp = now()
        base = {"camera_id": "shop", "run_id": "r", "timestamp": stamp}
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteStore(Path(folder) / "db.sqlite3")
            try:
                store.append("occupancy", "o", stamp, {**base, "tables": [
                    {"zone_id": "T1", "status": "occupied", "people": 2, "full": None, "confidence": .9,
                     "drinks": 2, "food": "not available"}]})
                table = current_status(store, "shop")["tables"][0]
            finally:
                store.close()
        self.assertIsNone(table["drinks"])
        self.assertEqual(table["food"], "not available")


class OverlayTests(unittest.TestCase):
    def labels(self, config, table):
        written = []
        real = cv2.putText
        def record(image, message, *arguments):
            written.append(message)
            return real(image, message, *arguments)
        with mock.patch.object(video_overlay.cv2, "putText", record):
            video_overlay.render(np.zeros((240, 320, 3), np.uint8), config, "shop", 0, 0.0,
                                 {"tables": [table], "tracks": []}, [], True, [])
        return written

    def test_counts_are_written_at_the_table(self):
        table = {"zone_id": "T1", "status": "occupied", "people": 2, "drinks": 3, "food": "not available"}
        written = self.labels(option_config(), table)
        self.assertIn("T1 people 2 drinks 3", written)
        self.assertIn("food: not available", written)

    def test_unknown_counts_are_written_as_a_question_mark(self):
        table = {"zone_id": "T1", "status": "unknown", "people": None, "drinks": None, "food": "not available"}
        self.assertIn("T1 people ? drinks ?", self.labels(option_config(), table))

    def test_track_and_event_text_does_not_crowd_the_counts(self):
        config = option_config()
        track = {"track_id": 7, "class_id": 0, "bbox": [20, 20, 50, 80], "missed": False, "hits": 3, "confidence": .9}
        event = {"seconds": 0.0, "kind": "product_visible", "status": "observed", "confidence": .9}
        written = []
        real = cv2.putText
        def record(image, message, *arguments):
            written.append(message)
            return real(image, message, *arguments)
        with mock.patch.object(video_overlay.cv2, "putText", record):
            video_overlay.render(np.zeros((240, 320, 3), np.uint8), config, "shop", 0, 0.0,
                                 {"tables": [], "tracks": [track]}, [], True, [event])
        self.assertFalse([m for m in written if "#7" in m or "product_visible" in m])

    def test_labels_of_neighbouring_tables_do_not_cover_each_other(self):
        config = option_config()
        first = config.data["cameras"][0]["zones"][0]
        config.data["cameras"][0]["zones"].append({**first, "id": "T2"})
        boxes = []
        real = cv2.rectangle
        def record(image, start, end, color, thickness):
            if thickness == -1:
                boxes.append((*start, *end))
            return real(image, start, end, color, thickness)
        with mock.patch.object(video_overlay.cv2, "rectangle", record):
            video_overlay.render(np.zeros((240, 320, 3), np.uint8), config, "shop", 0, 0.0,
                                 {"tables": [], "tracks": []}, [], True, [])
        (a, b) = boxes
        self.assertTrue(a[3] < b[1] or b[3] < a[1] or a[2] < b[0] or b[2] < a[0], boxes)

    def test_overlay_is_unchanged_when_the_option_is_off(self):
        table = {"zone_id": "T1", "status": "occupied", "people": 2}
        written = self.labels(Config.load(ROOT / "config/example.json"), table)
        self.assertIn("T1 (table)", written)
        self.assertIn("T1: occupied people=2", written)
        self.assertNotIn("food: not available", written)


class _Pipe:
    """The worker's end of the pipe, so that it can run in this process."""
    def __init__(self, frame):
        self.incoming, self.sent = [frame, None], []

    def send(self, message):
        self.sent.append(message)

    def recv(self):
        return self.incoming.pop(0)

    def close(self):
        pass


class WorkerArgumentTests(unittest.TestCase):
    def test_the_configured_option_reaches_the_worker_process(self):
        started = []

        class Context:
            """Stops at the process boundary: other tests spawn real detectors."""
            def Pipe(self):
                return mock.Mock(), mock.Mock()

            def Process(self, target, args, daemon):
                started.append((target, args))
                raise InterruptedError

        for drink_pass, expected in ((DRINK_PASS, (960, {1})), (None, None)):
            config = option_config()
            if drink_pass is None:
                del config.data["model"]["drink_pass"]
            with mock.patch("coffee_ops.detector.validate_metadata", return_value={}), \
                    mock.patch("coffee_ops.detector.mp.get_context", return_value=Context()), \
                    self.assertRaises(InterruptedError):
                YOLODetector(config, "shop")
            target, arguments = started[-1]
            self.assertIs(target, _rtdetr_worker)
            self.assertEqual((arguments[4], arguments[7], arguments[9]), ({0, 1}, 512, expected))


@unittest.skipUnless(importlib.util.find_spec("transformers"), "Optional RT-DETR backend is not installed")
class TwoPassWorkerTests(unittest.TestCase):
    def test_people_come_from_the_first_pass_and_drinks_from_the_second(self):
        import torch
        from test_rtdetr_backend import tiny_checkpoint
        torch.manual_seed(0)
        with tempfile.TemporaryDirectory() as folder:
            config, names, _ = tiny_checkpoint(Path(folder), num_queries=80)
            frame = (np.arange(240*320*3).reshape(240, 320, 3) % 251).astype(np.uint8)

            def run(size, drink_pass=None):
                pipe = _Pipe(frame)
                with mock.patch.object(sys, "stdout", sys.stdout), mock.patch.dict(os.environ):
                    _rtdetr_worker(pipe, folder, config.data["model"]["weights"], names, {1, 2},
                                   "cpu", 0, size, False, drink_pass)
                status, payload = pipe.sent[-1]
                self.assertEqual(status, "ok", payload)
                return payload

            # The untrained model never scores class 0, so class 1 stands in for people and 2 for drinks.
            small, large, both = run(64), run(96), run(64, (96, {2}))
            for key in ("detections", "proposals"):
                people = [d for d in small[key] if d.class_id == 1]
                drinks = [d for d in large[key] if d.class_id == 2]
                self.assertTrue(people and drinks)
                self.assertNotEqual(people, [d for d in large[key] if d.class_id == 1], "sizes must differ")
                self.assertEqual(both[key], people + drinks)


if __name__ == "__main__":
    unittest.main()
