import unittest

from scripts.analyze_misses import analyse


class MissCauses(unittest.TestCase):
    def test_each_miss_has_one_cause_and_a_size(self):
        cup = lambda box, score=None: {"class_id": 47, "bbox": box, **({"confidence": score} if score else {})}
        truth = [cup([0, 0, 20, 20]), cup([100, 100, 150, 150]), cup([300, 300, 420, 420])]
        rows = [{"id": 1, "truth": truth, "predictions": [
            cup([0, 0, 20, 20], .3), cup([100, 100, 150, 120], .9)]}]
        low = analyse(rows, .001)["cup"]["misses_by_size"]
        self.assertEqual(low["rejected_by_threshold"], {"small": 1, "medium": 0, "large": 0})
        self.assertEqual(low["poorly_localized"], {"small": 0, "medium": 1, "large": 0})
        self.assertEqual(low["no_candidate"], {"small": 0, "medium": 0, "large": 1})
        # Above a higher floor the weak proposal is no longer a candidate.
        self.assertEqual(analyse(rows, .5)["cup"]["misses_by_size"]["no_candidate"]["small"], 1)


if __name__ == "__main__":
    unittest.main()
