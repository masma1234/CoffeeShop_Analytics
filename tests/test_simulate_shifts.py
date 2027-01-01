"""Simulated shifts: which check catches which case, which nothing catches, and false alarms."""
import unittest

from scripts.simulate_shifts import SCENARIOS, calibrate, run


class SimulationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tolerances = calibrate(drinks=100, shifts=200, seed=1)
        cls.result = run(cls.tolerances, drinks=100, shifts=100, seed=2)

    def test_same_seed_gives_the_same_result(self):
        self.assertEqual(run(self.tolerances, 100, 100, 2), self.result)

    def test_every_requested_case_is_simulated(self):
        self.assertEqual(set(self.result["scenarios"]), set(SCENARIOS))
        for name in ("unrecorded_sale", "free_drink_to_friend", "void_after_payment", "waiter_and_barista",
                     "unpaid_customer", "stolen_merchandise", "honest_spill_unlogged"):
            self.assertIn(name, SCENARIOS)

    def test_exact_counts_are_caught_and_own_supplies_are_not(self):
        scenarios = self.result["scenarios"]
        self.assertEqual(scenarios["stolen_merchandise"]["caught"], 1)
        self.assertEqual(scenarios["void_after_payment"]["caught"], 1)
        self.assertLessEqual(scenarios["pair_with_own_supplies"]["caught"],
                             self.result["honest"]["shifts_with_any_difference"] + .05)

    def test_false_alarms_are_reported_on_honest_shifts_not_used_for_tolerances(self):
        self.assertLess(self.result["honest"]["shifts_with_any_difference"], .25)


if __name__ == "__main__":
    unittest.main()
