import unittest

from scripts.verify_gpu_parity import compare, reference_detections


class ParityComparison(unittest.TestCase):
    def test_the_reference_is_suppressed_like_the_product(self):
        saved = {7: {"predictions": [{"class_id": 47, "bbox": [0, 0, 10, 10], "confidence": .9},
                                     {"class_id": 47, "bbox": [1, 0, 11, 10], "confidence": .8},
                                     {"class_id": 47, "bbox": [50, 0, 60, 10], "confidence": .2}]}}
        self.assertEqual(reference_detections(saved, [{"id": 7}]), {7: [("cup", [0, 0, 10, 10], .9)]})

    def test_identical_passes_and_missing_extra_or_drift_fails(self):
        base = {1: [("cup", [0, 0, 10, 10], .8)]}
        self.assertTrue(compare(base, base)["passed"])
        self.assertFalse(compare(base, {1: []})["passed"])
        self.assertFalse(compare(base, {1: base[1] + [("cup", [20, 20, 30, 30], .7)]})["passed"])
        self.assertFalse(compare(base, {1: [("cup", [0, 0, 10, 10], .75)]})["passed"])
        self.assertFalse(compare(base, {1: [("person", [0, 0, 10, 10], .8)]})["passed"])

    def test_a_box_below_the_overlap_floor_passes_only_when_every_edge_is_within_half_a_pixel(self):
        small = {1: [("bottle", [0, 0, 19, 50], .8)]}
        near = compare(small, {1: [("bottle", [0, 0, 19.5, 50], .8)]})
        self.assertLess(near["minimum_box_iou"], .99)
        self.assertTrue(near["passed"])
        self.assertEqual(near["boxes_passed_on_edge_tolerance"], 1)
        self.assertFalse(compare(small, {1: [("bottle", [0, 0, 19.6, 50], .8)]})["passed"])
        large = {1: [("person", [0, 0, 400, 800], .9)]}
        self.assertTrue(compare(large, {1: [("person", [0, 0, 401, 800], .9)]})["passed"])


if __name__ == "__main__":
    unittest.main()
