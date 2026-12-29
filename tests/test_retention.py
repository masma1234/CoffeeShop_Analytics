"""Storage without duplicated tracks, and an explicit, audited, backed-up purge."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from coffee_ops.reporting import current_status, daily_report, purge_frames
from coffee_ops.exports import export_predictions
from coffee_ops.schema import key
from coffee_ops.storage import SCHEMA_VERSION, SQLiteStore

DAY, NEXT = "2026-01-01", "2026-01-02"
PER_FRAME = ("observations", "frames", "occupancy", "people_tracks", "product_tracks")


def frame(store, index, day=DAY, legacy=False):
    """Write one frame the way the pipeline does; legacy adds the schema 2 duplicates."""
    ts = f"{day}T10:00:{index:02d}Z"
    base = {"camera_id": "shop", "run_id": "run-" + day, "timestamp": ts}
    identity = key(base["run_id"], "shop", index)
    person = {"track_id": 1, "class_id": 0, "bbox": [0, 0, 10, 20], "confidence": .9, "missed": 0}
    cup = {"track_id": 2, "class_id": 1, "bbox": [5, 5, 8, 9], "confidence": .8, "missed": 0}
    context = {"age_seconds": float(index), "assigned_table": "t1", "zone": "t1", "zone_entered_at": 1.0}
    observation = {**base, "tracks": [person, cup]}
    if legacy:
        observation["visible_products"] = [cup]
    else:
        observation.update(tracks=[{**person, **context}, {**cup, **context}], visible_product_ids=[2])
    with store.transaction():
        store.append("frames", identity, ts, {**base, "frame": index, "reliable": True, "input_hash": "x"})
        store.append("occupancy", identity, ts, {**base, "frame": index,
                     "tables": [{"zone_id": "t1", "status": "occupied", "people": 1, "full": False, "confidence": 1}]})
        store.append("observations", identity, ts, observation)
        if legacy:
            for kind, track in (("people_tracks", person), ("product_tracks", cup)):
                store.append(kind, key(identity, track["track_id"]), ts, {**base, **track, **context})
    return identity


class Migration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "ledger.sqlite3"

    def legacy_database(self):
        store = SQLiteStore(self.path)
        identities = [frame(store, i, legacy=True) for i in range(3)]
        store.db.execute("PRAGMA user_version=2")
        store.close()
        return identities

    def test_migration_merges_track_context_and_keeps_a_backup(self):
        identities = self.legacy_database()
        store = SQLiteStore(self.path)
        self.addCleanup(store.close)
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(store.records("people_tracks") + store.records("product_tracks"), [])
        observation = store.get("observations", identities[2])
        self.assertEqual([t["assigned_table"] for t in observation["tracks"]], ["t1", "t1"])
        self.assertEqual(observation["tracks"][1]["age_seconds"], 2.0)
        self.assertEqual(observation["visible_product_ids"], [2])
        self.assertNotIn("visible_products", observation)
        self.assertEqual(store.latest("observations", "camera_id", "shop")["timestamp"], observation["timestamp"])
        backups = list(self.path.parent.glob("*.bak"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as old:
            self.assertEqual(old.execute("SELECT count(*) FROM records WHERE kind='people_tracks'").fetchone()[0], 3)
        with self.assertRaises(sqlite3.IntegrityError):
            store.db.execute("DELETE FROM records")
        with self.assertRaises(sqlite3.IntegrityError):
            store.db.execute("UPDATE records SET payload='{}'")

    def test_migration_waits_for_a_running_worker(self):
        self.legacy_database()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as raw:
            raw.execute("INSERT INTO camera_leases VALUES ('shop','o','r',9e18)")
        with self.assertRaisesRegex(RuntimeError, "worker"):
            SQLiteStore(self.path)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as raw:
            self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(raw.execute("SELECT count(*) FROM records WHERE kind='people_tracks'").fetchone()[0], 3)


class Purge(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = SQLiteStore(self.root / "ledger.sqlite3")
        self.addCleanup(self.store.close)
        for day in (DAY, NEXT):
            for i in range(3):
                frame(self.store, i, day)
            self.store.append("events", "e-" + day, f"{day}T10:00:00Z", {"event_id": "e-" + day, "camera_id": "shop"})
        self.store.append("orders", "o1", f"{DAY}T10:00:00Z", {
            "id": "o1", "sku": "coffee", "timestamp": f"{DAY}T10:00:00Z", "camera_id": "shop", "zone_id": "t1",
            "product_class": "coffee_cup", "payment_status": "paid", "quantity": 2})
        self.store.append("runs", key("run-" + DAY, "shop"), f"{DAY}T10:00:00Z",
                          {"start": f"{DAY}T10:00:00Z", "model": {}, "source_identity": "s"})

    def count(self, kind, day):
        return len(self.store.records(kind, day=day))

    def test_purge_preserves_history_and_is_audited(self):
        before = daily_report(self.store, DAY)
        result = purge_frames(self.store, NEXT, self.root / "before-purge.sqlite3")
        self.assertEqual([self.count(k, DAY) for k in PER_FRAME], [0, 0, 0, 0, 0])
        self.assertEqual([self.count(k, NEXT) for k in PER_FRAME[:3]], [3, 3, 3])
        self.assertEqual((self.count("events", DAY), self.count("orders", DAY)), (1, 1))
        after = daily_report(self.store, DAY)
        self.assertEqual(after["occupancy_samples"], before["occupancy_samples"])
        self.assertEqual(after["confirmed_sold_units"], {"coffee": 2})
        self.assertTrue(after["per_frame_records_purged"])
        audit = self.store.records("purges")
        self.assertEqual(audit[0]["removed"], {"frames": 3, "observations": 3, "occupancy": 3})
        self.assertEqual(audit[0]["backup_sha256"], result["backup_sha256"])
        with closing(sqlite3.connect(self.root / "before-purge.sqlite3")) as old:
            self.assertEqual(old.execute("SELECT count(*) FROM records WHERE kind='frames'").fetchone()[0], 6)
        self.assertEqual(current_status(self.store, "shop")["as_of"], f"{NEXT}T10:00:02Z")
        with self.assertRaisesRegex(ValueError, "purged"):
            export_predictions(self.store, "run-" + DAY, "shop")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.db.execute("DELETE FROM records")

    def test_heads_fall_back_to_the_newest_remaining_record(self):
        frame(self.store, 9, DAY)  # appended last, but captured before the cutoff
        purge_frames(self.store, NEXT, self.root / "b.sqlite3")
        self.assertEqual(self.store.latest("observations", "camera_id", "shop")["timestamp"], f"{NEXT}T10:00:02Z")

    def test_refuses_without_a_new_backup_during_a_run_or_for_an_unfinished_day(self):
        existing = self.root / "exists.sqlite3"
        existing.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            purge_frames(self.store, NEXT, existing)
        self.assertEqual(existing.read_bytes(), b"keep")
        with self.store.camera_lease("shop", "r"):
            with self.assertRaisesRegex(RuntimeError, "worker"):
                purge_frames(self.store, NEXT, self.root / "b.sqlite3")
        for bad in ("2999-01-01", "yesterday"):
            with self.assertRaises(ValueError):
                purge_frames(self.store, bad, self.root / "c.sqlite3")
        self.assertEqual(self.count("frames", DAY), 3)
        self.assertEqual(self.store.records("purges"), [])

    def test_command_requires_a_cutoff_and_a_backup(self):
        from coffee_ops.cli import main
        database = str(self.root / "ledger.sqlite3")
        with self.assertRaises(SystemExit):
            main(["--db", database, "purge-frames", "--before", NEXT])
        output = self.root / "purge.json"
        self.assertEqual(main(["--db", database, "--output", str(output), "purge-frames",
                               "--before", NEXT, "--backup", str(self.root / "cli.sqlite3")]), 0)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["removed"]["frames"], 3)


if __name__ == "__main__":
    unittest.main()
