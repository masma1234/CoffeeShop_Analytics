"""Pooled multi-session evaluation and backend-independent model evaluation. Synthetic only."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from coffee_ops.cli import main
from coffee_ops.config import Config
from coffee_ops.evaluation import model_evaluate
from coffee_ops.pilot_evaluation import evaluate_sessions
from coffee_ops.schema import Detection, file_hash

ROOT = Path(__file__).resolve().parents[1]
CUPS = {"small": [10, 10, 30, 30], "low": [100, 100, 120, 120], "loose": [200, 10, 220, 30], "none": [260, 200, 280, 220]}


def session(root: Path, name: str, *, frames: int = 4, video: bool = False) -> dict:
    """Four cups per frame: found, below threshold, poorly boxed and not proposed."""
    truth, predictions, proposals = [], [], []
    for i in range(frames):
        truth.append({"frame": i, "seconds": i, "detections": [
            {"class_id": 1, "bbox": box, "track_id": key} for key, box in CUPS.items()]})
        found = {"class_id": 1, "bbox": CUPS["small"], "confidence": .9, "track_id": 1}
        predictions.append({"frame": i, "seconds": i, "detections": [found], "reliable": i != 0})
        proposals.append({"frame": i, "seconds": i, "detections": [
            {k: found[k] for k in ("class_id", "bbox", "confidence")},
            {"class_id": 1, "bbox": CUPS["low"], "confidence": .3},
            {"class_id": 1, "bbox": [212, 10, 232, 30], "confidence": .8}]})
    event = {"kind": "placed", "product_class": "coffee_cup", "destination_zone": "shelf", "seconds": 2}
    files = {
        "truth": {"provenance": {"kind": "synthetic_logic_fixture"}, "frames": truth, "events": [event],
                  "duration_seconds": frames},
        "predictions": {"frames": predictions, "events": [event, {**event, "seconds": 3.9, "kind": "removed"}]},
        "detections": {"frames": proposals}}
    entry = {"session_id": name}
    for key, value in files.items():
        (root / f"{name}-{key}.json").write_text(json.dumps(value))
        entry[key] = f"{name}-{key}.json"
    if video:
        writer = cv2.VideoWriter(str(root / f"{name}.avi"), cv2.VideoWriter.fourcc(*"MJPG"), 1, (320, 240))
        for _ in range(frames):
            writer.write(np.full((240, 320, 3), 90, np.uint8))
        writer.release()
        entry["video"] = f"{name}.avi"
    return entry


def manifest(root: Path, entries: list) -> Path:
    path = root / "sessions.json"
    path.write_text(json.dumps({"schema_version": 1, "classes": {"1": "coffee_cup"},
                                "thresholds": {"1": .5}, "sessions": entries}))
    return path


class PooledEvaluation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def config(self):
        return Config.load(ROOT / "config/example.json")

    def test_reports_every_required_section_across_sessions(self):
        path = manifest(self.root, [session(self.root, "a", video=True), session(self.root, "b", frames=8)])
        report = evaluate_sessions(self.config(), path, self.root / "out", iterations=200)
        cup = report["pooled"]["detection"]["per_class"]["coffee_cup"]
        self.assertEqual((cup["tp"], cup["fp"], cup["fn"]), (12, 12, 36))
        self.assertEqual(cup["recall"], .25)
        self.assertEqual(cup["misses"], {"no_candidate": 12, "rejected_by_threshold": 12, "poorly_localized": 12})
        self.assertEqual(cup["recall_by_size"]["small"], {"found": 12, "total": 48, "recall": .25})
        self.assertTrue(report["precision_recall_curves"]["coffee_cup"])
        self.assertIsNotNone(cup["AP50"])
        tracking = report["pooled"]["tracking"]["per_class"]["coffee_cup"]
        self.assertEqual(tracking["ID_switches"], 0)
        self.assertGreater(tracking["HOTA"], 0)
        events = report["pooled"]["events"]["all"]
        self.assertEqual((events["tp"], events["fp"], events["fn"]), (2, 2, 0))
        self.assertAlmostEqual(events["false_events_per_hour"], 2 / (12 / 3600))
        counts = report["pooled"]["counts"]["removed"]
        self.assertEqual((counts["signed_bias"], counts["absolute_error"]), (2, 2))
        self.assertAlmostEqual(report["pooled"]["coverage"]["unknown_frame_rate"], 2 / 12)
        self.assertEqual([row["session_id"] for row in report["sessions"]], ["a", "b"])
        low, high = report["confidence_intervals"]["detection.per_class.coffee_cup.recall"]
        self.assertTrue(low <= .25 <= high)
        self.assertEqual(report["bootstrap"]["unit"], "session")
        self.assertTrue((self.root / "out/report.json").is_file())
        gallery = (self.root / "out/errors.html").read_text(encoding="utf-8")
        for category in ("no_candidate", "rejected_by_threshold", "poorly_localized", "false_positive"):
            self.assertIn(category, gallery)
        self.assertTrue(list((self.root / "out/errors").glob("*.jpg")))

    def test_one_session_gives_no_interval_and_existing_output_is_preserved(self):
        path = manifest(self.root, [session(self.root, "a")])
        report = evaluate_sessions(self.config(), path, self.root / "out")
        self.assertIsNone(report["confidence_intervals"])
        with self.assertRaises(FileExistsError):
            evaluate_sessions(self.config(), path, self.root / "out")

    def test_duplicate_session_and_unprocessed_truth_frame_are_rejected(self):
        entry = session(self.root, "a")
        with self.assertRaisesRegex(ValueError, "unique"):
            evaluate_sessions(self.config(), manifest(self.root, [entry, entry]), self.root / "o1")
        predictions = json.loads((self.root / entry["predictions"]).read_text())
        predictions["frames"].pop()
        (self.root / entry["predictions"]).write_text(json.dumps(predictions))
        with self.assertRaisesRegex(ValueError, "no prediction"):
            evaluate_sessions(self.config(), manifest(self.root, [entry]), self.root / "o2")

    def test_command_line(self):
        path = manifest(self.root, [session(self.root, "a"), session(self.root, "b")])
        self.assertEqual(main(["--config", str(ROOT / "config/example.json"), "pilot-evaluate",
                               "--manifest", str(path), "--output", str(self.root / "cli"), "--bootstrap", "50"]), 0)
        self.assertTrue((self.root / "cli/report.json").is_file())


class ModelEvaluation(unittest.TestCase):
    def test_uses_the_configured_detector(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "images/test").mkdir(parents=True)
            (root / "labels/test").mkdir(parents=True)
            cv2.imwrite(str(root / "images/test/a.png"), np.zeros((240, 320, 3), np.uint8))
            (root / "labels/test/a.txt").write_text("1 0.0625 0.0833333333 0.0625 0.0833333333\n")
            (root / "data.yaml").write_text("path: .\ntest: images/test\nnames: {0: person, 1: coffee_cup, 2: table}\n")
            config = Config.load(ROOT / "config/example.json")
            (root / "weights.pt").write_bytes(b"not loaded")
            (root / "metadata.json").write_text(json.dumps({
                "version": "v", "dataset_version": "d", "sha256": file_hash(str(root / "weights.pt")),
                "classes": {str(k): c["name"] for k, c in config.catalog.items()}}))
            config.data["model"].update(weights=str(root / "weights.pt"), metadata=str(root / "metadata.json"), version="v")

            class Fake:
                def __init__(self, config, camera_id, proposal_floor=None):
                    self.floor = proposal_floor

                def detect(self, frame, index):
                    self.last_raw_detections = [Detection(1, (10, 10, 30, 30), .9)]
                    return self.last_raw_detections

                def close(self):
                    pass

            with patch("coffee_ops.detector.YOLODetector", Fake):
                result = model_evaluate(config, str(root / "data.yaml"), "test")
            self.assertEqual((result["detection"]["precision"], result["detection"]["recall"]), (1, 1))
            self.assertEqual(result["detection"]["mAP50"], 1)


if __name__ == "__main__":
    unittest.main()
