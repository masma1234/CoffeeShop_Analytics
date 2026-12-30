"""Borderline and low-score detections: zone-limited doubt and second-pass association."""
import copy
from pathlib import Path
import tempfile
import unittest

from coffee_ops.business_reporting import business_report
from coffee_ops.config import Config
from coffee_ops.pipeline import Pipeline
from coffee_ops.reporting import current_status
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


DOOR = {"id": "door", "start": [200, 130], "end": [300, 130], "inside_side": "positive", "anchor": "center",
        "hysteresis_pixels": 5, "dwell_seconds": .2, "max_gap_seconds": 1}
AT_DOOR, IN_T1 = (250, 90, 280, 170), (40, 20, 70, 80)
AT_COUNTER, AT_PICKUP = (140, 150, 170, 220), (195, 160, 220, 220)


def weak(box):
    return Detection(0, box, .45)


class DoubtAtDoorsAndCounters(Case):
    def scene(self):
        base = Config.load(ROOT / "config/example.json")
        data = copy.deepcopy(base.data)
        camera = data["cameras"][0]
        camera["crossing_lines"] = [DOOR]
        camera["zones"].append({"id": "pickup", "kind": "pickup",
                                "polygon": [[190, 140], [225, 140], [225, 240], [190, 240]]})
        config = Config(data, base.root)
        config.validate()
        return Pipeline(config, self.store, "shop", "run", "2026-01-01T00:00:00Z", "synthetic", {"version": "fixture"})

    def doubts(self, key):
        return [row.get(key, []) for row in self.store.records("frames")]

    def test_a_weak_person_across_the_door_line_makes_that_line_uncertain(self):
        pipe = self.scene()
        pipe.process(0, 0, [weak(IN_T1)])
        pipe.process(1, 1, [weak(AT_DOOR)])
        self.assertEqual(self.doubts("uncertain_lines"), [[], ["door"]])

    def test_a_weak_person_at_counter_or_pickup_makes_that_zone_uncertain(self):
        pipe = self.scene()
        pipe.process(0, 0, [weak(AT_COUNTER)])
        pipe.process(1, 1, [weak(AT_PICKUP)])
        self.assertEqual(self.doubts("uncertain_zones"), [["counter"], ["pickup"]])
        self.assertEqual(self.reliability(), [True, True])

    def test_a_confidently_seen_person_already_answers_for_the_counter(self):
        pipe = self.scene()
        for i in range(4):
            pipe.process(i, i, [Detection(0, (95, 150, 125, 220), .9), weak(AT_COUNTER)])
        self.assertEqual(self.doubts("uncertain_zones")[-1], [])

    def test_doubt_at_the_door_does_not_drop_someone_elses_crossing(self):
        pipe, events = self.scene(), []
        for i, y in enumerate((70, 70, 70, 100, 160, 190, 190, 190)):
            walker = Detection(0, (200, y - 30, 230, y + 30), .9)
            events += pipe.process(i, i * .5, [walker, weak(AT_DOOR)])["events"]
        self.assertEqual([e["kind"] for e in events if e["kind"].startswith("person_e")], ["person_entered"])

    def test_status_names_what_is_uncertain_now(self):
        pipe = self.scene()
        pipe.process(0, 0, [weak(AT_DOOR), weak(AT_COUNTER)])
        self.assertIsNone(current_status(self.store, "shop")["uncertain_lines"])  # not running: all unknown
        pipe.health("running")
        status = current_status(self.store, "shop")
        self.assertEqual((status["uncertain_lines"], status["uncertain_zones"]), (["door"], ["counter"]))

    def test_uncertain_door_time_is_not_counted_as_observed_traffic(self):
        pipe = self.scene()
        for i in range(6):
            pipe.process(i, i, [weak(AT_DOOR)] if i in (2, 3) else [])
        traffic = business_report(self.store, "2026-01-01")["traffic"]
        self.assertEqual((traffic["observed_camera_seconds"], traffic["uncertain_door_seconds"]), (2, 3))


class StillWeakBoxes(Case):
    """A weak box that never moves is furniture or a poster, not someone slipping through a door."""
    scene, doubts = DoubtAtDoorsAndCounters.scene, DoubtAtDoorsAndCounters.doubts

    def lines(self, seconds, box):
        pipe = self.scene()
        for i, t in enumerate(seconds):
            pipe.process(i, t, [weak(box(t))] if box(t) else [])
        return dict(zip(seconds, self.doubts("uncertain_lines")))

    def test_a_still_box_stops_casting_doubt_after_a_while(self):
        seen = self.lines(range(20), lambda t: AT_DOOR)
        self.assertEqual([t for t, lines in seen.items() if lines], list(range(10)))

    def test_brief_flicker_does_not_restart_the_wait(self):
        seen = self.lines(range(20), lambda t: None if t % 3 == 2 else AT_DOOR)
        self.assertEqual([t for t, lines in seen.items() if lines], [0, 1, 3, 4, 6, 7, 9])

    def test_doubt_returns_as_soon_as_the_box_moves(self):
        moved = (210, 90, 240, 170)
        seen = self.lines(range(16), lambda t: AT_DOOR if t < 14 else moved)
        self.assertEqual((seen[13], seen[14], seen[15]), ([], ["door"], ["door"]))

    def test_slow_drift_is_not_standing_still(self):
        seen = self.lines(range(20), lambda t: (200 + 4 * t, 90, 230 + 4 * t, 170))
        self.assertTrue(all(seen.values()))

    def test_tables_and_counters_stay_uncertain_however_still_the_box(self):
        pipe = self.scene()
        for t in range(20):
            pipe.process(t, t, [weak(AT_COUNTER)])
        self.assertEqual(self.doubts("uncertain_zones")[-1], ["counter"])


class CrossingsByTime(Case):
    scene = DoubtAtDoorsAndCounters.scene

    def walk(self, pipe, first, with_doubt):
        for n, y in enumerate((70, 70, 70, 100, 160, 190, 190, 190)):
            t = first + n * .5
            boxes = [Detection(0, (200, y - 30, 230, y + 30), .9)]
            pipe.process(first * 2 + n, t, boxes + ([weak(AT_DOOR)] if with_doubt else []))

    def test_crossings_and_seconds_are_split_the_same_way(self):
        pipe = self.scene()
        self.walk(pipe, 0, with_doubt=False)
        for n in range(8, 16):
            pipe.process(n, n * .5, [])
        self.walk(pipe, 8, with_doubt=True)
        self.store.append("events", "replayed", "2026-01-01T00:30:00Z", {  # no frames around it
            "event_id": "replayed", "kind": "person_exited", "timestamp": "2026-01-01T00:30:00Z",
            "camera_id": "shop", "run_id": "run", "status": "observed"})
        report = business_report(self.store, "2026-01-01")
        traffic = report["traffic"]
        split = {name: (counts["person_entered"], counts["person_exited"])
                 for name, counts in traffic["crossings_by_time"].items()}
        self.assertEqual(split, {"observed": (1, 0), "uncertain_door": (1, 0), "unobserved": (0, 1)})
        self.assertEqual((traffic["person_entered"], traffic["person_exited"]), (2, 1))
        hour = next(h for h in report["hourly"] if h["person_entered"])
        self.assertEqual(hour["crossings_by_time"], traffic["crossings_by_time"])
        self.assertEqual(hour["traffic_uncertain_door_seconds"], traffic["uncertain_door_seconds"])
        self.assertGreater(traffic["uncertain_door_seconds"], 0)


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
