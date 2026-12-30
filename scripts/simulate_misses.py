"""Door-crossing and cup-transfer recall under missed detections. Synthetic only.

Boxes are exact and there are no false positives, so results bound what tracking
and event rules lose to misses. They are not detector or cafe accuracy.
"""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from coffee_ops.config import Config  # noqa: E402
from coffee_ops.pipeline import Pipeline  # noqa: E402
from coffee_ops.schema import Detection  # noqa: E402
from coffee_ops.storage import SQLiteStore  # noqa: E402

WIDTH, HEIGHT, FPS = 1920, 1080, 10
RECALLS = (1.0, 0.9, 0.76, 0.6, 0.42)
BURST_FRAMES = 4  # mean length of a bursty miss run


def scene_config() -> Config:
    base = Config.load(ROOT / "config/example.json")
    data = copy.deepcopy(base.data)
    data["cameras"][0].update(width=WIDTH, height=HEIGHT, zones=[
        {"id": "counter", "kind": "counter", "polygon": [[0, 0], [900, 0], [900, HEIGHT], [0, HEIGHT]]},
        {"id": "pickup", "kind": "pickup", "polygon": [[1000, 0], [WIDTH, 0], [WIDTH, HEIGHT], [1000, HEIGHT]]}],
        crossing_lines=[{"id": "door", "start": [0, 540], "end": [WIDTH, 540], "inside_side": "positive",
                         "anchor": "center", "hysteresis_pixels": 20, "dwell_seconds": .4, "max_gap_seconds": 1}])
    data["rules"]["authorized_product_zones"] = {}
    data["rules"]["movement_seconds"] = .5
    config = Config(data, base.root)
    config.validate()
    return config


def visibility(count: int, recall: float, bursty: bool, rng: random.Random) -> list[bool]:
    if recall >= 1:
        return [True] * count
    if not bursty:
        return [rng.random() < recall for _ in range(count)]
    recover = 1 / BURST_FRAMES
    lose = (1 - recall) * recover / recall  # stationary hit fraction equals recall
    seen, result = rng.random() < recall, []
    for _ in range(count):
        result.append(seen)
        seen = rng.random() >= lose if seen else rng.random() < recover
    return result


def person_box(t: float) -> tuple[int, Detection]:
    y = 100 + 880 * min(1, max(0, (t - 3) / 3))
    return 0, Detection(0, (910, max(0, y - 90), 1010, min(HEIGHT, y + 90)), .9)


def cup_box(t: float) -> tuple[int, Detection]:
    x = 600 + 700 * min(1, max(0, (t - 4) / 2))  # 350 px/s
    return 1, Detection(1, (x - 13, 487, x + 13, 513), .9)


def run(config: Config, store: SQLiteStore, name: str, box, seconds: int, seen: list[bool]) -> list[dict]:
    pipe = Pipeline(config, store, "shop", name, "2026-01-01T09:00:00Z", "synthetic", {"version": "fixture"})
    events: list[dict] = []
    for i in range(seconds * FPS):
        events += pipe.process(i, i / FPS, [box(i / FPS)[1]] if seen[i] else [])["events"]
    return events


def simulate(trials: int, seed: int) -> list[dict]:
    config, rows = scene_config(), []

    def events_of(name, box, seen):
        store = SQLiteStore(":memory:")  # per trial, so disk and memory stay flat
        try:
            return run(config, store, name, box, 9, seen)
        finally:
            store.close()

    for bursty in (False, True):
        for recall in RECALLS:
            entered = false_exits = transferred = 0
            for trial in range(trials):
                rng = random.Random(f"{seed}:{int(bursty)}:{recall}:{trial}")
                kinds = [e["kind"] for e in events_of("door", person_box, visibility(9 * FPS, recall, bursty, rng))]
                entered += "person_entered" in kinds
                false_exits += kinds.count("person_exited")
                events = events_of("cup", cup_box, visibility(9 * FPS, recall, bursty, rng))
                transferred += any(e["kind"] == "transferred" and e["source_zone"] == "counter"
                                   and e["destination_zone"] == "pickup" for e in events)
            rows.append({"misses": "bursty" if bursty else "independent", "detector_recall": recall,
                         "trials": trials, "entry_recall": entered / trials, "false_exits": false_exits,
                         "transfer_recall": transferred / trials})
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=200)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, help="New JSON file; refuses overwrite")
    args = parser.parse_args()
    result = {"scope": "synthetic software behaviour, not cafe accuracy", "seed": args.seed, "fps": FPS,
              "mean_miss_burst_frames": BURST_FRAMES, "rows": simulate(args.trials, args.seed)}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(result, indent=2) + "\n")
    print("| misses | detector recall | entry recall | false exits | cup transfer recall |")
    print("|---|---:|---:|---:|---:|")
    for row in result["rows"]:
        print(f"| {row['misses']} | {row['detector_recall']:.2f} | {row['entry_recall']:.2f} | "
              f"{row['false_exits']} | {row['transfer_recall']:.2f} |")


if __name__ == "__main__":
    main()
