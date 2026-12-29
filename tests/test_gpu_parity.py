import unittest

from scripts.verify_gpu_parity import compare


class ParityComparison(unittest.TestCase):
    def test_identical_passes_and_missing_extra_or_drift_fails(self):
        base = {1: [("cup", [0, 0, 10, 10], .8)]}
        self.assertTrue(compare(base, base)["passed"])
        self.assertFalse(compare(base, {1: []})["passed"])
        self.assertFalse(compare(base, {1: base[1] + [("cup", [20, 20, 30, 30], .7)]})["passed"])
        self.assertFalse(compare(base, {1: [("cup", [0, 0, 10, 10], .75)]})["passed"])
        self.assertFalse(compare(base, {1: [("person", [0, 0, 10, 10], .8)]})["passed"])


if __name__ == "__main__":
    unittest.main()
