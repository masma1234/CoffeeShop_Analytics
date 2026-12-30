"""One object, one box: same-class suppression of overlapping detections."""
import unittest

from coffee_ops.schema import Detection
from coffee_ops.tiles import suppress_duplicates


def box(x1, confidence, class_id=0, width=100):
    return Detection(class_id, (x1, 0, x1 + width, 100), confidence)


class SuppressDuplicates(unittest.TestCase):
    def test_the_weaker_of_two_overlapping_boxes_of_one_class_goes(self):
        weak, strong = box(2, .6), box(0, .9)
        self.assertEqual(suppress_duplicates([weak, strong], .7), [strong])

    def test_another_class_at_the_same_place_stays(self):
        both = [box(0, .9, class_id=0), box(0, .8, class_id=1)]
        self.assertEqual(suppress_duplicates(both, .7), both)

    def test_overlap_up_to_the_limit_stays(self):
        # 100 x 100 boxes 25 px apart overlap at IoU 0.6.
        both = [box(0, .9), box(25, .8)]
        self.assertEqual(suppress_duplicates(both, .6), both)
        self.assertEqual(suppress_duplicates(both, .59), both[:1])

    def test_a_suppressed_box_suppresses_nothing_and_order_is_kept(self):
        # Neighbours overlap at 0.82; the outer two at 0.67.
        first, middle, last = box(20, .7), box(10, .8), box(0, .9)
        self.assertEqual(suppress_duplicates([first, middle, last], .75), [first, last])

    def test_no_boxes(self):
        self.assertEqual(suppress_duplicates([], .5), [])


if __name__ == "__main__":
    unittest.main()
