"""Crop coordinate mapping, duplicate merging, latency reporting and the size check."""
import copy
from pathlib import Path
import unittest

import numpy as np

from coffee_ops.config import Config
from coffee_ops.detector import YOLODetector
from coffee_ops.schema import Detection
from coffee_ops.tiles import merge, object_pixels

ROOT = Path(__file__).resolve().parents[1]


def config(**camera):
    base = Config.load(ROOT / "config/example.json")
    data = copy.deepcopy(base.data)
    data["cameras"][0].update(camera)
    if "zones" in camera:
        data["rules"]["authorized_product_zones"] = {}
    result = Config(data, base.root)
    result.validate()
    return result


class Merging(unittest.TestCase):
    def test_crop_boxes_are_mapped_to_the_frame(self):
        result = merge([((0, 0, 320, 240), []), ((100, 50, 200, 150), [Detection(1, (10, 20, 30, 40), .9)])], 320, 240)
        self.assertEqual([d.bbox for d in result], [(110, 70, 130, 90)])

    def test_same_object_seen_twice_is_kept_once(self):
        full = ((0, 0, 320, 240), [Detection(1, (110, 70, 130, 90), .6)])
        crop = ((100, 50, 200, 150), [Detection(1, (10, 20, 30, 40), .9)])
        self.assertEqual([d.confidence for d in merge([full, crop], 320, 240)], [.9])

    def test_fragment_cut_by_a_tile_edge_yields_to_the_whole_box(self):
        # The object spans x 80..120; the right tile starts at 100 and sees only 100..120.
        left = ((0, 0, 140, 240), [Detection(1, (80, 100, 120, 130), .7)])
        right = ((100, 0, 320, 240), [Detection(1, (0, 100, 20, 130), .9)])
        self.assertEqual([d.bbox for d in merge([left, right], 320, 240)], [(80, 100, 120, 130)])

    def test_neighbouring_and_other_class_objects_survive(self):
        full = ((0, 0, 320, 240), [Detection(0, (0, 0, 200, 200), .9), Detection(1, (50, 50, 70, 70), .8),
                                   Detection(1, (90, 50, 110, 70), .8)])
        self.assertEqual(len(merge([full], 320, 240)), 3)


class Detector(unittest.TestCase):
    def test_each_crop_is_inferred_and_latency_reported(self):
        detector = YOLODetector.__new__(YOLODetector)
        detector.regions, detector.size = [(100, 50, 200, 150)], (320, 240)
        detector.last_model_metrics, detector.last_raw_detections = {}, []
        seen = []

        def fake(frame, index):
            seen.append(frame.shape[:2])
            detector.last_raw_detections = [Detection(1, (10, 20, 30, 40), .9)]
            return detector.last_raw_detections

        detector._infer = fake
        result = detector.detect(np.zeros((240, 320, 3), np.uint8), 0)
        self.assertEqual(seen, [(240, 320), (100, 100)])
        self.assertEqual(sorted(d.bbox for d in result), [(10, 20, 30, 40), (110, 70, 130, 90)])
        self.assertEqual(detector.last_model_metrics["inference_passes"], 2)
        self.assertGreaterEqual(detector.last_model_metrics["inference_ms"], 0)


class SizeCheck(unittest.TestCase):
    def camera(self, **extra):
        cfg = config(width=1920, height=1080, zones=[], **extra)
        cfg.data["model"].update(backend="rtdetr_v2", checkpoint_directory="x", image_size=512)
        return cfg

    def test_cup_in_a_six_metre_view_is_about_seven_pixels_and_warns(self):
        report = object_pixels(self.camera(), "shop", 600)
        self.assertEqual(report["regions"][0]["pixels"], 6.8)
        self.assertTrue(report["warnings"])

    def test_counter_crop_removes_the_warning(self):
        report = object_pixels(self.camera(crops=[[600, 300, 1240, 940]]), "shop", 600)
        self.assertEqual(report["regions"][1]["pixels"], 20.5)
        self.assertEqual(report["warnings"], [])

    def test_crops_must_lie_inside_the_frame(self):
        for bad in ([[0, 0, 400, 100]], [[50, 50, 50, 90]], [[0, 0, 10.5, 10]]):
            with self.subTest(crop=bad), self.assertRaises(ValueError):
                config(crops=bad)


if __name__ == "__main__":
    unittest.main()
