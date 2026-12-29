"""Split detector misses on saved public-photo predictions by cause and object size.

Reads prediction files written by benchmark_public. Public photos only, not cafe accuracy.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from coffee_ops.pilot_evaluation import MISSES, SIZES, detection_stats, detection_summary  # noqa: E402
from coffee_ops.tracker import iou  # noqa: E402

CLASSES = {1: "person", 44: "bottle", 47: "cup"}
THRESHOLDS = {1: .55, 44: .45, 47: .55}
BANDS = (("<0.1", .1), ("0.1-0.2", .2), ("0.2-0.3", .3), ("0.3-0.4", .4), ("0.4+", 1.01))


def analyse(rows: list, floor: float) -> dict:
    """floor: proposals below it do not count as candidates."""
    frames = [(r["id"], r["truth"], [d for d in r["predictions"] if d["confidence"] >= floor]) for r in rows]
    stats, errors = detection_stats(frames, CLASSES, THRESHOLDS)
    result = detection_summary([stats], CLASSES)["per_class"]
    proposals = {frame: found for frame, _, found in frames}
    for cid, name in CLASSES.items():
        item = result[name]
        # Best weak box on each object that only the threshold rejected.
        scores = sorted(max(d["confidence"] for d in proposals[e["frame"]]
                            if d["class_id"] == cid and d["confidence"] < THRESHOLDS[cid]
                            and iou(tuple(e["bbox"]), tuple(d["bbox"])) >= .5)
                        for e in errors if e["class"] == name and e["category"] == "rejected_by_threshold")
        item["rejected_scores"] = [round(s, 4) for s in scores]
        bands = Counter(next(label for label, limit in BANDS if s < limit) for s in scores)
        item["rejected_score_bands"] = {label: bands[label] for label, _ in BANDS}
        table: dict = {m: Counter() for m in MISSES}
        for error in errors:
            if error["class"] == name and error["category"] in table:
                x1, y1, x2, y2 = error["bbox"]
                table[error["category"]][next(size for size, limit in SIZES if (x2 - x1) * (y2 - y1) < limit)] += 1
        item["misses_by_size"] = {m: {size: c[size] for size, _ in SIZES} for m, c in table.items()}
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--split", choices=["calibration", "test"], required=True)
    parser.add_argument("--floors", type=float, nargs="+", default=[.001, .1])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = [r for r in json.loads(args.predictions.read_text(encoding="utf-8")) if r["split"] == args.split]
    result = {"split": args.split, "images": len(rows), "thresholds": THRESHOLDS,
              "floors": {str(f): analyse(rows, f) for f in args.floors},
              "scope": "public COCO photos; not cafe accuracy"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for floor, classes in result["floors"].items():
        for name, c in classes.items():
            print(f"floor {floor} {name}: tp {c['tp']} fp {c['fp']} fn {c['fn']} recall {c['recall']:.3f} "
                  f"precision {c['precision']:.3f} AP50 {c['AP50']:.3f} misses {c['misses_by_size']} "
                  f"rejected scores {c['rejected_score_bands']}")


if __name__ == "__main__":
    main()
