"""Borderline and low-score detections: zone-limited doubt and second-pass association."""
import copy
from pathlib import Path
import tempfile
import unittest

from coffee_ops.config import Config
from coffee_ops.pipeline import Pipeline
from coffee_ops.schema import Detection
from coffee_ops.storage import SQLiteStore

ROOT = Path(__file__).resolve().parents[1]
CUP_AT_SHELF = (20, 180, 40, 200)


class Case(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.temp.name) / "ops.db")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def pipeline(self, **tracker):
        base = Config.load(ROOT / "config/example.json")
        data = copy.deepcopy(base.data)
        data["tracker"].update(tracker)
        config = Config(data, base.root)
        config.validate()
        return Pipeline(config, self.store, "shop", "run", "2026-01-01T00:00:00Z", "synthetic", {"version": "fixture"})

    def reliability(self):
        return [row["reliable"] for row in self.store.records("frames")]


class BorderlinePerson(Case):
    def table(self, box):
        pipe = self.pipeline()
        for i in range(6):
            result = pipe.process(i, i, [Detection(0, box, .45)])  # threshold .5, low_confidence .4
        self.assertEqual(self.reliability(), [True] * 6)
        return result["tables"][0]["status"]

    def test_borderline_person_leaves_its_table_unknown(self):
        self.assertEqual(self.table((40, 20, 70, 80)), "unknown")

    def test_borderline_person_elsewhere_does_not_hide_an_empty_table(self):
        self.assertEqual(self.table((240, 20, 270, 80)), "empty")

    def test_one_weak_false_positive_does_not_blank_the_frame(self):
        self.pipeline().process(0, 0, [Detection(1, CUP_AT_SHELF, .12)])
        self.assertEqual(self.reliability(), [True])


class LowScoreAssociation(Case):
    def run_cup(self, scores, **tracker):
        pipe = self.pipeline(**tracker)
        rows, events = [], []
        for i, score in enumerate(scores):
            x = min(120, 20 + 10 * max(0, i - 3))  # slides from the shelf to the counter
            box = (x, 180, x + 20, 200)
            result = pipe.process(i, i * .5, [Detection(1, box, score)])
            rows.append(result["tracks"])
            events += result["events"]
        return pipe, rows, events

    def test_low_scores_extend_a_confirmed_track_and_are_flagged(self):
        pipe, rows, events = self.run_cup([.9] * 4 + [.2] * 14)
        self.assertEqual(pipe.tracker.next_id - 1, 1)
        self.assertEqual([t["missed"] for t in rows[-1]], [False])
        self.assertTrue(rows[-1][0]["low_score"])
        moved = [e for e in events if e["kind"] == "transferred"]
        self.assertEqual([e["evidence"]["low_score_support"] for e in moved], [True])

    def test_low_scores_never_create_a_track(self):
        pipe, rows, _ = self.run_cup([.2] * 10)
        self.assertEqual(rows[-1], [])

    def test_an_unconfirmed_track_is_not_extended(self):
        pipe, rows, _ = self.run_cup([.9, .2, .2])
        self.assertEqual(rows[-1][0]["hits"], 1)

    def test_association_can_be_switched_off_for_ablation(self):
        _, rows, events = self.run_cup([.9] * 4 + [.2] * 14, low_score_association=False)
        self.assertTrue(all(t["missed"] for t in rows[-1]))
        self.assertNotIn("transferred", [e["kind"] for e in events])


if __name__ == "__main__":
    unittest.main()
