"""Table zones proposed from "dining table" boxes, used only after the owner confirms them."""
import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

import cv2
import numpy as np

from coffee_ops.cli import main
from coffee_ops.config import Config
from coffee_ops.schema import file_hash
from coffee_ops.table_zones import apply_table_zones, propose_table_zones

ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 320, 240


def config_data(tables_enabled=True):
    data = copy.deepcopy(json.loads((ROOT / "config/example.json").read_text(encoding="utf-8")))
    data["classes"][2].update(name="diningtable", kind="other", threshold=.25, enabled=tables_enabled)
    data["cameras"][0].update(width=WIDTH, height=HEIGHT, zones=[])
    data["rules"]["authorized_product_zones"] = {}
    data["pos"] = {**data["pos"], "mode": "camera_only", "sku_classes": {}}
    return data


def table(x1, y1, x2, y2, confidence=.8):
    return {"class_id": 2, "bbox": [x1, y1, x2, y2], "confidence": confidence}


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "clip.avi"
        writer = cv2.VideoWriter(str(self.source), cv2.VideoWriter_fourcc(*"MJPG"), 10, (WIDTH, HEIGHT))
        for _ in range(10):
            writer.write(np.zeros((HEIGHT, WIDTH, 3), np.uint8))
        writer.release()

    def review(self, frames, tables_enabled=True, name="review"):
        directory = self.root / name
        directory.mkdir()
        (directory / "run_manifest.json").write_text(json.dumps({
            "camera_id": "shop", "config": config_data(tables_enabled), "source_sha256": file_hash(str(self.source)),
            "video": {"width": WIDTH, "height": HEIGHT}}), encoding="utf-8")
        rows = [{"frame": i, "sampled": True, "accepted_detections": boxes,
                 # Weak raw proposals are journaled too and must not make a table.
                 "raw_detections": [table(200, 10, 260, 60, .01)]} for i, boxes in enumerate(frames)]
        (directory / "frames.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return directory

    def propose(self, frames, name="zones"):
        directory = self.root / name
        propose_table_zones(self.review(frames, name=name + "-review"), self.source, directory)
        return directory / "table_zones.json"


class Propose(Case):
    def test_a_table_that_stays_put_is_proposed_unconfirmed_and_a_flicker_is_not(self):
        frames = [[table(10, 100, 110, 180)], [table(12, 102, 112, 182)], [table(11, 101, 111, 181)],
                  [table(11, 101, 111, 181), table(200, 20, 300, 90)]]
        document = json.loads(self.propose(frames).read_text(encoding="utf-8"))
        self.assertEqual(len(document["tables"]), 1)
        entry = document["tables"][0]
        self.assertIs(entry["confirmed"], False)
        self.assertEqual(entry["zone"], {"id": "table-1", "kind": "table", "capacity": None,
                                         "polygon": [[11, 101], [111, 101], [111, 181], [11, 181]]})
        self.assertEqual((entry["frames_seen"], document["sampled_frames"]), (4, 4))
        preview = cv2.imread(str(self.root / "zones" / "preview.jpg"))
        self.assertEqual(preview.shape[:2], (HEIGHT, WIDTH))
        self.assertGreater(int(preview.max()), 100, "the polygon is drawn")

    def test_overlapping_tables_are_flagged_because_overlap_assigns_nobody(self):
        frames = [[table(10, 100, 110, 180), table(90, 100, 200, 180)]] * 3
        tables = json.loads(self.propose(frames).read_text(encoding="utf-8"))["tables"]
        self.assertEqual([t["overlaps"] for t in tables], [["table-2"], ["table-1"]])

    def test_disabled_class_is_an_error_not_an_empty_proposal(self):
        with self.assertRaisesRegex(ValueError, "enabled"):
            propose_table_zones(self.review([[]], tables_enabled=False), self.source, self.root / "zones")

    def test_boxes_that_do_not_stay_put_give_no_proposal(self):
        frames = [[table(x, 100, x + 60, 160)] for x in (0, 80, 160, 240)]
        with self.assertRaisesRegex(ValueError, "stayed put"):
            self.propose(frames)
        self.assertFalse((self.root / "zones").exists())

    def test_another_recording_is_refused(self):
        review = self.review([[table(10, 100, 110, 180)]])
        self.source.write_bytes(self.source.read_bytes() + b"x")
        with self.assertRaisesRegex(ValueError, "recording"):
            propose_table_zones(review, self.source, self.root / "zones")


class Apply(Case):
    def setUp(self):
        super().setUp()
        self.proposal = self.propose([[table(10, 100, 110, 180), table(200, 20, 300, 90)]] * 3)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps(config_data()), encoding="utf-8")
        self.new = self.root / "with-tables.json"

    def edit(self, **changes):
        document = json.loads(self.proposal.read_text(encoding="utf-8"))
        entry = document["tables"][0]
        entry["confirmed"] = changes.pop("confirmed", True)
        entry["zone"].update(changes)
        self.proposal.write_text(json.dumps(document), encoding="utf-8")

    def test_nothing_confirmed_is_refused(self):
        with self.assertRaisesRegex(ValueError, "confirmed"):
            apply_table_zones(self.config, self.proposal, self.new)
        self.assertFalse(self.new.exists())

    def test_only_true_confirms(self):
        self.edit(confirmed="yes", capacity=2)
        with self.assertRaisesRegex(ValueError, "confirmed"):
            apply_table_zones(self.config, self.proposal, self.new)

    def test_confirmed_table_needs_a_capacity_from_the_owner(self):
        self.edit()
        with self.assertRaisesRegex(ValueError, "capacity"):
            apply_table_zones(self.config, self.proposal, self.new)
        self.assertFalse(self.new.exists())

    def test_confirmed_and_edited_table_goes_into_a_new_config_only(self):
        polygon = [[5, 90], [120, 90], [120, 190], [5, 190]]
        self.edit(id="window", capacity=4, polygon=polygon)
        before = self.config.read_bytes()
        result = apply_table_zones(self.config, self.proposal, self.new)
        self.assertEqual((result["added"], result["left_out"]), (["window"], 1))
        self.assertEqual(Config.load(self.new).camera("shop")["zones"],
                         [{"id": "window", "kind": "table", "capacity": 4, "polygon": polygon}])
        self.assertEqual(self.config.read_bytes(), before)
        with self.assertRaises(FileExistsError):
            apply_table_zones(self.config, self.proposal, self.new)

    def test_other_frame_size_is_refused(self):
        self.edit(capacity=2)
        data = config_data()
        data["cameras"][0].update(width=640, height=480)
        self.config.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "frame size"):
            apply_table_zones(self.config, self.proposal, self.new)

    def test_new_config_stays_beside_the_original_so_relative_paths_hold(self):
        self.edit(capacity=2)
        with self.assertRaisesRegex(ValueError, "same folder"):
            apply_table_zones(self.config, self.proposal, self.root / "elsewhere" / "new.json")

    def test_command_line(self):
        self.edit(capacity=2)
        review = self.review([[table(10, 100, 110, 180)]] * 3, name="cli-review")
        self.assertEqual(main(["propose-table-zones", "--review", str(review), "--source", str(self.source),
                               "--directory", str(self.root / "cli-zones")]), 0)
        self.assertEqual(main(["--config", str(self.config), "apply-table-zones", "--proposal", str(self.proposal),
                               "--new-config", str(self.new)]), 0)
        self.assertEqual([z["id"] for z in Config.load(self.new).camera("shop")["zones"]], ["table-1"])


@unittest.skipUnless(importlib.util.find_spec("av"), "PyAV is required to annotate a clip")
class FromAnAnnotatedRun(Case):
    def test_proposes_from_the_journal_that_annotate_video_writes(self):
        from coffee_ops.video_review import review_video
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps({"purpose": "pipeline_fixture_not_model_accuracy", "frames": [
            {"frame": i, "detections": [table(10, 100, 110, 180)]} for i in range(10)]}), encoding="utf-8")
        data = config_data()
        data["storage"]["path"] = str(self.root / "ledger.sqlite3")
        review_video(Config(data, self.root), self.source, self.root / "run", "shop", "tables",
                     "2026-12-30T10:00:00Z", fixture=fixture)
        result = propose_table_zones(self.root / "run", self.source, self.root / "zones")
        self.assertEqual(result["proposed"], ["table-1"])


if __name__ == "__main__":
    unittest.main()
