"""Live input: clock timestamps, supervised reconnect with a recorded gap. Fake camera only."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np

from coffee_ops.cli import main
from coffee_ops.config import Config
from coffee_ops.runtime import replay
from coffee_ops.schema import key, utc
from coffee_ops.storage import SQLiteStore

ROOT = Path(__file__).resolve().parents[1]
BLANK = np.zeros((240, 320, 3), dtype=np.uint8)


def camera(*sessions):
    """Each session is the frames one connection delivers, then an error (None ends cleanly)."""
    pending = list(sessions)
    opened = []

    class Reader:
        def __init__(self, source, live=False):
            self.dropped = type("Dropped", (), {"value": 1})()
            self.offsets, self.error = pending.pop(0) if pending else ([], OSError("Camera offline"))
            opened.append(source)

        def __iter__(self):
            for index, offset in enumerate(self.offsets):
                yield index, offset, BLANK
            if self.error:
                raise self.error

        def close(self):
            pass

    return Reader, opened


class Detector:
    def detect(self, *args):
        return []

    def close(self):
        pass


class LiveMode(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = SQLiteStore(Path(temp.name) / "ops.db")
        self.addCleanup(self.store.close)
        self.config = Config.load(ROOT / "config/example.json")
        self.config.data["cameras"][0]["sample_every"] = 1
        self.waits = []

    def run_live(self, reader, **kwargs):
        with patch("coffee_ops.runtime.VideoInput", reader), patch("coffee_ops.runtime.time.sleep", self.waits.append):
            return replay(self.config, self.store, Detector(), "rtsp://user:secret@cam/1", "shop", "live", None,
                          {"version": "fixture"}, live=True, **kwargs)

    def test_time_comes_from_the_clock_and_a_dropout_leaves_a_visible_gap(self):
        reader, opened = camera(([5000.0, 5000.2], OSError("Camera offline")),
                                ([], TimeoutError("Camera read deadline exceeded")),
                                ([5040.0, 5040.2], None))
        before = datetime.now(timezone.utc)
        health = self.run_live(reader)
        run = self.store.get("runs", key("live", "shop"))
        self.assertTrue(before <= utc(run["start"]) <= datetime.now(timezone.utc))
        frames = self.store.records("frames")
        self.assertEqual([f["frame"] for f in frames], [0, 1, 2, 3])
        self.assertFalse(frames[2]["reliable"])  # nothing is carried across the gap
        gap = self.store.records("capture_gaps")
        self.assertEqual(len(gap), 1)
        self.assertAlmostEqual(gap[0]["seconds"], 39.8, places=3)
        self.assertIn("offline", gap[0]["reason"])
        self.assertEqual(self.waits, [1, 2])
        self.assertEqual(len(opened), 3)
        statuses = [h["status"] for h in self.store.records("health")]
        self.assertEqual(statuses.count("reconnecting"), 2)
        self.assertEqual((health["status"], health["live_mode"], health["capture_gaps"]), ("completed", "unvalidated", 1))
        self.assertEqual(health["event_queue"]["dropped_frames"], 3)
        self.assertNotIn("secret", str(self.store.records("health") + gap + self.store.records("alerts")))

    def test_reconnecting_is_bounded_and_ends_as_an_error(self):
        reader, opened = camera(([10.0], OSError("Camera offline")))
        with self.assertRaises(OSError):
            self.run_live(reader, reconnect_attempts=3)
        self.assertEqual(len(opened), 4)
        self.assertEqual(self.waits, [1, 2, 4])
        self.assertEqual(self.store.latest("health", "camera_id", "shop")["status"], "error")

    def test_a_camera_that_never_answers_fails_without_inventing_a_run(self):
        reader, _ = camera()
        with self.assertRaises(OSError):
            self.run_live(reader, reconnect_attempts=1)
        self.assertEqual(self.store.records("runs"), [])

    def test_command_takes_a_typed_start_only_for_recordings(self):
        database = str(self.store.path.parent / "cli.db")
        common = ["--db", database, "replay", "--source", "0", "--camera", "shop", "--run-id", "x"]
        self.assertEqual(main([*common, "--live", "--start", "2026-01-01T00:00:00Z"]), 2)
        self.assertEqual(main(["--db", database, "replay", "--source", __file__, "--camera", "shop", "--run-id", "y"]), 2)


if __name__ == "__main__":
    unittest.main()
