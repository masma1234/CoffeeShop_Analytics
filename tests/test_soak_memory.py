"""Private memory of the pipeline and its worker, and the trend reported from it."""
import subprocess
import sys
import time
import unittest

from coffee_ops.resources import ResourceMonitor
from scripts.soak_test import trend


class PrivateMemory(unittest.TestCase):
    def test_parent_and_python_children_are_measured_separately(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; x = bytearray(60_000_000); time.sleep(30)"])
        try:
            time.sleep(1.5)
            monitor = ResourceMonitor()
            monitor.start()
            time.sleep(1)
            private = monitor.stop()["sampled_private_bytes_median"]
        finally:
            child.kill()
            child.wait()
        self.assertGreater(private["parent"], 1_000_000)
        self.assertGreater(private["children"], 60_000_000)

    def test_trend_is_the_slope_after_the_warm_up(self):
        # Steep start, then 2 MB a minute.
        samples = [(m, (50 * m if m <= 15 else 750 + 2 * m) * 1_000_000) for m in range(1, 61)]
        result = trend(samples, warmup_minutes=15)
        self.assertEqual(result["minutes_used"], 45)
        self.assertAlmostEqual(result["mb_per_hour"], 120, places=6)
        self.assertEqual((result["first_mb"], result["last_mb"]), (782, 870))

    def test_too_few_minutes_give_no_slope(self):
        self.assertIsNone(trend([(1, 100), (2, 200)], warmup_minutes=15)["mb_per_hour"])


if __name__ == "__main__":
    unittest.main()
