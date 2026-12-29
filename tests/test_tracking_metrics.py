"""Own tracking metrics against TrackEval's recorded results."""
import json
from pathlib import Path
import unittest

from coffee_ops.tracking_metrics import combine, sequence_stats

ROOT = Path(__file__).resolve().parents[1]


class TrackEvalAgreement(unittest.TestCase):
    def test_matches_trackeval_on_recorded_sequences(self):
        cases = json.loads((ROOT / "tests/data/tracking_reference.json").read_text(encoding="utf-8"))["cases"]
        for case in cases:
            result = combine([sequence_stats(s) for s in case["sequences"]])
            for name, expected in case["expected"].items():
                with self.subTest(case=case["name"], metric=name):
                    self.assertAlmostEqual(result[name], expected, places=9)

    def test_no_annotated_tracks_is_not_measured(self):
        self.assertIsNone(combine([sequence_stats([([], [(1, (0, 0, 5, 5))])])])["HOTA"])


if __name__ == "__main__":
    unittest.main()
