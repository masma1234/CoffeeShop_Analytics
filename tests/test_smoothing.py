"""Per-table counts are smoothed over one second; unknown stays unknown."""
import unittest

from coffee_ops.event_engine import EventEngine
from coffee_ops.smoothing import RollingCount
from test_drink_pass import CUP, PERSON, SECOND_CUP, option_config


class RollingCountTests(unittest.TestCase):
    def test_a_single_frame_change_does_not_move_the_count(self):
        window = RollingCount(1.0)
        self.assertEqual([window.update(n / 10, v) for n, v in enumerate([2, 2, 3, 2, 1, 2])], [2, 2, 2, 2, 2, 2])

    def test_a_real_change_appears_once_it_holds_for_most_of_the_window(self):
        window = RollingCount(1.0)
        values = [1] * 10 + [2] * 10
        self.assertEqual([window.update(n / 10, v) for n, v in enumerate(values)][-1], 2)

    def test_unknown_stays_unknown_and_old_values_expire(self):
        window = RollingCount(1.0)
        window.update(0, 5)
        self.assertIsNone(window.update(.1, None))
        self.assertEqual(window.update(3, 1), 1)

    def test_engine_adds_smoothed_counts_beside_the_raw_ones(self):
        engine = EventEngine(option_config(), "shop", "r")
        for n, tracks in enumerate([(PERSON, CUP), (PERSON, CUP), (PERSON, CUP, SECOND_CUP)]):
            table = engine.update(list(tracks), n / 10, n)[1][0]
        self.assertEqual((table["drinks"], table["drinks_smoothed"], table["people_smoothed"]), (2, 1, 1))
        engine.reset()
        self.assertEqual(engine.update([PERSON, CUP, SECOND_CUP], 9, 9)[1][0]["drinks_smoothed"], 2)


if __name__ == "__main__":
    unittest.main()
