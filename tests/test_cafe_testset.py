"""Public cafe test set: labels, leakage and scoring rules."""
import io
import unittest
import urllib.error

from scripts.cafe_testset import (
    GROUPS,
    cafe_like,
    choose_thresholds,
    download,
    drink_checked,
    drop_leaks,
    evaluate,
    holdout_split,
    pre_labels,
    sample_ids,
    training_labels,
    truth_for,
)


def box(name, x1, y1, x2, y2, group_of=False, depiction=False):
    return {"name": name, "bbox": [x1, y1, x2, y2], "group_of": group_of, "depiction": depiction}


def prediction(name, x1, y1, x2, y2, confidence=.9):
    return {"name": name, "bbox": [x1, y1, x2, y2], "confidence": confidence}


def row(truth=(), predictions=(), verified=(), ignore=(), split="test"):
    return {"split": split, "truth": list(truth), "ignore": list(ignore),
            "verified": list(verified), "predictions": list(predictions)}


CUP = {"group": "drink", "bbox": [0, 0, .1, .1]}


class TruthTests(unittest.TestCase):
    def test_one_object_labelled_twice_is_one_truth_box(self):
        truth, ignore = truth_for([box("Man", .1, .1, .5, .9), box("Person", .1, .1, .5, .9),
                                   box("Coffee cup", .6, .6, .7, .7), box("Coffee (drink)", .6, .6, .7, .7)])
        self.assertEqual(sorted(t["group"] for t in truth), ["drink", "person"])
        self.assertEqual(ignore, [])

    def test_group_and_depiction_boxes_are_ignore_regions_not_objects(self):
        truth, ignore = truth_for([box("Person", 0, 0, 1, 1, group_of=True),
                                   box("Bottle", 0, 0, .2, .2, depiction=True),
                                   box("Chair", .2, .2, .3, .3)])
        self.assertEqual(truth, [])
        self.assertEqual(sorted(i["group"] for i in ignore), ["drink", "person"])

    def test_cafe_like_needs_a_table_and_something_served(self):
        table, cup, person = ({"group": g} for g in ("dining_table", "drink", "person"))
        self.assertTrue(cafe_like([table, cup]))
        self.assertFalse(cafe_like([table, person]))
        self.assertFalse(cafe_like([cup, person]))


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.thresholds = {"drink": .5, "person": .5, "dining_table": .5, "food": .5}

    def test_match_miss_and_false_box(self):
        result = evaluate([row([CUP, {"group": "drink", "bbox": [.5, .5, .6, .6]}],
                               [prediction("cup", 0, 0, .1, .1), prediction("bottle", .8, .8, .9, .9)],
                               verified=["Bottle", "Coffee cup"])], self.thresholds)["drink"]
        self.assertEqual((result["tp"], result["fp"], result["fn"]), (1, 1, 1))
        self.assertEqual((result["precision"], result["recall"]), (.5, .5))

    def test_unmatched_box_is_not_false_when_nobody_checked_that_class(self):
        found = [prediction("bottle", .8, .8, .9, .9)]
        unchecked = evaluate([row([CUP], found, verified=["Coffee cup"])], self.thresholds)["drink"]
        checked_absent = evaluate([row([CUP], found, verified=["Bottle"])], self.thresholds)["drink"]
        self.assertEqual((unchecked["fp"], unchecked["not_judged"]), (0, 1))
        self.assertEqual(checked_absent["fp"], 1)

    def test_box_inside_a_group_region_is_not_counted_either_way(self):
        result = evaluate([row([], [prediction("person", .1, .1, .2, .2)], verified=["Person"],
                               ignore=[{"group": "person", "bbox": [0, 0, .9, .9]}])], self.thresholds)["person"]
        self.assertEqual((result["tp"], result["fp"], result["not_judged"]), (0, 0, 1))

    def test_one_cup_found_as_cup_and_wine_glass_counts_once(self):
        result = evaluate([row([CUP], [prediction("cup", 0, 0, .1, .1), prediction("wine glass", 0, 0, .1, .1, .6)],
                               verified=["Coffee cup", "Wine glass"])], self.thresholds)["drink"]
        self.assertEqual((result["tp"], result["fp"]), (1, 0))

    def test_count_error_is_per_image_over_all_images(self):
        rows = [row([CUP], [], verified=["Coffee cup"]),
                row([CUP], [prediction("cup", 0, 0, .1, .1)], verified=["Coffee cup"])]
        self.assertEqual(evaluate(rows, self.thresholds)["drink"]["mean_count_error"], .5)

    def test_classes_a_model_cannot_name_are_not_supported(self):
        result = evaluate([row([{"group": "plate", "bbox": [0, 0, .1, .1]}])], self.thresholds)
        self.assertEqual(result["plate"]["supported"], False)
        self.assertIsNone(result["plate"]["recall"])
        self.assertEqual(GROUPS["plate"]["model_names"], set())

    def test_a_fine_tuned_model_names_the_groups_and_can_find_plates(self):
        plate = {"group": "plate", "bbox": [0, 0, .1, .1]}
        rows = [row([plate], [prediction("cafe:plate", 0, 0, .1, .1)], verified=["Plate"])]
        result = evaluate(rows, {"plate": .5}, supported=set(GROUPS))["plate"]
        self.assertEqual((result["supported"], result["tp"], result["recall"]), (True, 1, 1))
        false = [row([], [prediction("cafe:drink", 0, 0, .1, .1)], verified=["Mug"])]
        self.assertEqual(evaluate(false, {"drink": .5}, supported=set(GROUPS))["drink"]["fp"], 1)

    def test_judging_by_group_treats_a_coco_cup_and_a_fine_tuned_drink_alike(self):
        stray = [.5, .5, .6, .6]
        for name in ("cup", "cafe:drink"):
            rows = [row([CUP], [prediction(name, *stray)], verified=["Bottle"])]
            self.assertEqual(evaluate(rows, {"drink": .5}, by_group=True)["drink"]["fp"], 1, name)
        # Without it the COCO box is not judged, because nobody checked for cups.
        rows = [row([CUP], [prediction("cup", *stray)], verified=["Bottle"])]
        self.assertEqual(evaluate(rows, {"drink": .5})["drink"]["fp"], 0)

    def test_thresholds_are_chosen_on_validation_rows_only(self):
        rows = [row([CUP], [prediction("cup", 0, 0, .1, .1, .4), prediction("cup", .8, .8, .9, .9, .2)],
                    verified=["Coffee cup"], split="val")]
        self.assertEqual(choose_thresholds(rows)["drink"], .4)
        with self.assertRaisesRegex(ValueError, "validation"):
            choose_thresholds([row(split="test")])


class TrainingTests(unittest.TestCase):
    def test_only_cafe_images_without_unlabelled_crowds_are_trained_on(self):
        table, cup = ({"group": g, "bbox": [0, 0, .5, .25]} for g in ("dining_table", "drink"))
        self.assertEqual(training_labels([table, cup], []), ["1 0.25 0.125 0.5 0.25", "2 0.25 0.125 0.5 0.25"])
        self.assertIsNone(training_labels([table, cup], [cup]))
        self.assertIsNone(training_labels([table], []))

    def test_rounding_never_puts_a_label_outside_the_picture(self):
        boxes = [[.065913, .265, 1.0000005, .8675], [0, .75625, .999218, .998958], [-.01, .4643535, .898125, 1.02]]
        truth = [{"group": "dining_table", "bbox": b} for b in boxes] + [{"group": "drink", "bbox": [.1, .1, .2, .2]}]
        for line in training_labels(truth, []):
            _, x, y, w, h = line.split()
            x, y, w, h = map(float, (x, y, w, h))
            self.assertTrue(0 < w and 0 < h and 0 <= x - w / 2 and x + w / 2 <= 1 and 0 <= y - h / 2 and y + h / 2 <= 1, line)

    def test_only_images_where_somebody_looked_for_drinks_are_trained_on(self):
        self.assertTrue(drink_checked({"Bottle", "Person"}))
        self.assertFalse(drink_checked({"Food", "Person"}))

    def test_a_model_fills_only_classes_nobody_checked_and_never_duplicates_a_label(self):
        truth = [{"group": "drink", "bbox": [.1, .1, .2, .2]}, {"group": "dining_table", "bbox": [0, 0, 1, 1]}]
        proposals = [("cup", .9, [.5, .5, .6, .6]),          # unchecked: added
                     ("bottle", .9, [.7, .7, .8, .9]),       # somebody checked bottles: not added
                     ("cup", .9, [.1, .1, .2, .2]),          # already labelled
                     ("cup", .9, [.05, .05, .25, .3]),       # the vessel around a labelled drink
                     ("person", .4, [0, 0, .3, .9]),         # below the threshold
                     ("chair", .9, [0, 0, .1, .1])]          # not one of the groups
        added = pre_labels(truth, proposals, {"Bottle", "Drink"}, {"person": .5, "drink": .5, "dining_table": .5})
        self.assertEqual(added, [{"group": "drink", "bbox": [.5, .5, .6, .6]}])

    def test_the_dummy_test_split_shares_no_author_with_training(self):
        self.assertEqual(holdout_split(["a", "b", "a", "c", "d"], 2), ["train", "test", "train", "test", "train"])


class DownloadTests(unittest.TestCase):
    def test_a_dropped_connection_is_retried_and_a_missing_file_is_not(self):
        calls = []

        def flaky(url, timeout):
            calls.append(url)
            if len(calls) < 3:
                raise urllib.error.URLError(TimeoutError("handshake timed out"))
            return io.BytesIO(b"image")

        self.assertEqual(download("u", opener=flaky, sleep=lambda seconds: None), b"image")
        self.assertEqual(len(calls), 3)

        def missing(url, timeout):
            calls.append(url)
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        calls.clear()
        with self.assertRaises(urllib.error.HTTPError):
            download("u", opener=missing, sleep=lambda seconds: None)
        self.assertEqual(len(calls), 1)


class LeakTests(unittest.TestCase):
    def test_same_author_and_near_identical_pictures_are_removed(self):
        holdout = [{"id": "t1", "author": "ann", "dhash": 0b1111}]
        candidates = [{"id": "a", "author": "ann", "dhash": 1 << 40},
                      {"id": "b", "author": "bob", "dhash": 0b1101},
                      {"id": "c", "author": "cid", "dhash": 0xFFFF0000},
                      {"id": "d", "author": "cid", "dhash": 0xFFFF0001}]
        self.assertEqual([r["id"] for r in drop_leaks(candidates, holdout)], ["c"])

    def test_sample_is_deterministic(self):
        ids = [f"{i:03d}" for i in range(100)]
        self.assertEqual(sample_ids(ids, 5, 7), sample_ids(list(reversed(ids)), 5, 7))
        self.assertEqual(len(set(sample_ids(ids, 5, 7))), 5)


if __name__ == "__main__":
    unittest.main()
