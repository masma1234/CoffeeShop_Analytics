"""Write TrackEval's results for synthetic sequences, used as the test reference.

Run in a throwaway environment: TrackEval 1.3.0 requires newer numpy/scipy than
the locked profiles (pip install trackeval==1.3.0).
"""
from __future__ import annotations

import json
from pathlib import Path
import random
import sys

import numpy as np
import trackeval

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from coffee_ops.tracker import iou  # noqa: E402


def sequence(rng: random.Random, objects: int, frames: int) -> list:
    """Moving boxes with jitter, misses, false positives and identity swaps."""
    state = [[rng.uniform(0, 500), rng.uniform(0, 300), rng.uniform(-8, 8), rng.uniform(-8, 8)] for _ in range(objects)]
    names = list(range(objects))
    result, spare = [], 100
    for _ in range(frames):
        truth, pred = [], []
        if rng.random() < .1 and objects > 1:
            i, j = rng.sample(range(objects), 2)
            names[i], names[j] = names[j], names[i]
        if rng.random() < .05:
            names[rng.randrange(objects)] = spare
            spare += 1
        for i, box in enumerate(state):
            box[0] += box[2]
            box[1] += box[3]
            x, y = box[0], box[1]
            truth.append([i, [x, y, x + 60, y + 60]])
            if rng.random() < .85:
                dx, dy = rng.gauss(0, 9), rng.gauss(0, 9)
                pred.append([names[i], [x + dx, y + dy, x + dx + 60, y + dy + 60]])
        if rng.random() < .2:
            x, y = rng.uniform(0, 500), rng.uniform(0, 300)
            pred.append([spare + 1000, [x, y, x + 50, y + 50]])
        result.append([truth, pred])
    return result


def reference(sequences: list) -> dict:
    metrics = [trackeval.metrics.HOTA(), trackeval.metrics.Identity({"PRINT_CONFIG": False}),
               trackeval.metrics.CLEAR({"PRINT_CONFIG": False})]
    per_sequence: list[dict] = [{}, {}, {}]
    for n, frames in enumerate(sequences):
        gids = {g: i for i, g in enumerate(dict.fromkeys(t for f in frames for t, _ in f[0]))}
        pids = {p: i for i, p in enumerate(dict.fromkeys(t for f in frames for t, _ in f[1]))}
        data = {"num_gt_ids": len(gids), "num_tracker_ids": len(pids), "num_timesteps": len(frames),
                "num_gt_dets": sum(len(f[0]) for f in frames), "num_tracker_dets": sum(len(f[1]) for f in frames),
                "gt_ids": [np.array([gids[t] for t, _ in f[0]], dtype=int) for f in frames],
                "tracker_ids": [np.array([pids[t] for t, _ in f[1]], dtype=int) for f in frames],
                "similarity_scores": [np.array([[iou(tuple(a), tuple(b)) for _, b in f[1]] for _, a in f[0]],
                                               dtype=float).reshape(len(f[0]), len(f[1])) for f in frames]}
        for k, metric in enumerate(metrics):
            per_sequence[k][str(n)] = metric.eval_sequence(data)
    hota, identity, clear = [metric.combine_sequences(per_sequence[k]) for k, metric in enumerate(metrics)]
    return {"HOTA": float(np.mean(hota["HOTA"])), "DetA": float(np.mean(hota["DetA"])),
            "AssA": float(np.mean(hota["AssA"])), "IDF1": float(identity["IDF1"]), "ID_switches": int(clear["IDSW"])}


def main() -> None:
    rng = random.Random(7)
    cases = []
    for name, shape in {"one_object": [(1, 30)], "crowd": [(5, 40)], "two_recordings": [(3, 25), (4, 35)]}.items():
        sequences = [sequence(rng, *s) for s in shape]
        cases.append({"name": name, "sequences": sequences, "expected": reference(sequences)})
    path = ROOT / "tests/data/tracking_reference.json"
    path.write_text(json.dumps({"source": "TrackEval 1.3.0", "cases": cases}) + "\n", encoding="utf-8")
    for case in cases:
        print(case["name"], case["expected"])


if __name__ == "__main__":
    main()
