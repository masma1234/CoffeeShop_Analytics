"""Compare the isolated RT-DETR worker with saved predictions on 30 calibration images.

Public COCO photos only: this checks numerical compatibility of a runtime, not
cafe accuracy. Nothing is downloaded.
"""
import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from coffee_ops.detector import SAME_CLASS_IOU  # noqa: E402
from coffee_ops.schema import Detection  # noqa: E402
from coffee_ops.tiles import suppress_duplicates  # noqa: E402
from coffee_ops.tracker import iou  # noqa: E402

THRESHOLDS = {"person": .55, "bottle": .45, "cup": .55}
COCO_CATEGORY = {"person": 1, "bottle": 44, "cup": 47}  # ids used by the saved benchmark predictions
MINIMUM_IOU, MAXIMUM_SCORE_DELTA = .99, .01
# Owner decision, 29 Dec 2026: half a pixel on a small box falls below the IoU floor,
# so a box also passes when no edge moved further than this.
MAXIMUM_EDGE_SHIFT = .5


def reference_detections(saved: dict, rows: list) -> dict:
    """The saved predictions above each class threshold, suppressed as the detector worker does it."""
    category_name = {v: k for k, v in COCO_CATEGORY.items()}
    reference = {}
    for row in rows:
        found = [Detection(p["class_id"], tuple(p["bbox"]), p["confidence"]) for p in saved[row["id"]]["predictions"]
                 if p["class_id"] in category_name and p["confidence"] >= THRESHOLDS[category_name[p["class_id"]]]]
        reference[row["id"]] = [(category_name[d.class_id], list(d.bbox), d.confidence)
                                for d in suppress_duplicates(found, SAME_CLASS_IOU)]
    return reference


def compare(reference: dict, candidate: dict) -> dict:
    """Match {image_id: [(class, bbox, score)]} one to one by class and overlap."""
    ious, scores, shifts, unmatched = [], [], [], []
    boxes_ok, on_edges = True, 0
    for image_id, expected in reference.items():
        remaining = list(candidate[image_id])
        for cid, box, score in expected:
            matches = [(iou(tuple(box), tuple(other[1])), i) for i, other in enumerate(remaining) if other[0] == cid]
            if not matches:
                unmatched.append({"id": image_id, "kind": "missing", "class": cid, "score": score})
                continue
            overlap, index = max(matches)
            other = remaining.pop(index)
            ious.append(overlap)
            scores.append(abs(score - other[2]))
            shifts.append(max(abs(a - b) for a, b in zip(box, other[1])))
            if overlap < MINIMUM_IOU:
                on_edges += shifts[-1] <= MAXIMUM_EDGE_SHIFT
                boxes_ok = boxes_ok and shifts[-1] <= MAXIMUM_EDGE_SHIFT
        unmatched.extend({"id": image_id, "kind": "extra", "class": o[0], "score": o[2]} for o in remaining)
    return {"matched_detections": len(ious), "unmatched": unmatched,
            "minimum_box_iou": min(ious, default=0), "maximum_score_delta": max(scores, default=1),
            "maximum_box_coordinate_delta_pixels": max(shifts, default=None),
            "boxes_passed_on_edge_tolerance": on_edges,
            "passed": bool(ious) and not unmatched and boxes_ok and max(scores) <= MAXIMUM_SCORE_DELTA}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--dataset", type=Path, required=True, help="folder with manifest.json and images/")
    parser.add_argument("--reference", type=Path, required=True, help="clean-predictions.json from benchmark_public")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", default="cuda:0")
    args = parser.parse_args()
    import cv2
    from coffee_ops.config import Config
    from coffee_ops.detector import YOLODetector
    from coffee_ops.schema import file_hash

    checkpoint = args.model_dir.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    config = Config.load(ROOT / "config/example.json")
    names = json.loads((checkpoint / "config.json").read_text(encoding="utf-8"))["id2label"]
    config.data["classes"] = [
        {"id": int(k), "name": v, "kind": "person" if v == "person" else "product" if v in THRESHOLDS else "other",
         "enabled": v in THRESHOLDS, "threshold": THRESHOLDS.get(v, .25)} for k, v in names.items()]
    metadata = {"version": "gpu-parity", "dataset_version": "COCO-public-proxy", "classes": names,
                "sha256": file_hash(str(checkpoint / "model.safetensors")),
                "checkpoint_files": {n: file_hash(str(checkpoint / n)) for n in ("config.json", "preprocessor_config.json")}}
    (args.output / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    half = args.device.startswith("cuda")
    config.data["model"].update(
        backend="rtdetr_v2", weights=str(checkpoint / "model.safetensors"), checkpoint_directory=str(checkpoint),
        metadata=str(args.output / "metadata.json"), version=metadata["version"], device=args.device,
        image_size=512, half=half)
    config.data["rules"]["authorized_product_zones"] = {}
    config.data["pos"].update(mode="camera_only", sku_classes={})
    config.validate()

    manifest = json.loads((args.dataset / "manifest.json").read_text(encoding="utf-8"))
    selected = [r for r in manifest["images"] if r["split"] == "calibration"][:30]
    saved = {r["id"]: r for r in json.loads(args.reference.read_text(encoding="utf-8"))}
    reference = reference_detections(saved, selected)
    detector = YOLODetector(config, "shop")
    candidate = {}
    try:
        for index, row in enumerate(selected):
            image = cv2.imread(str(args.dataset / "images" / row["file_name"]))
            found = [(names[str(d.class_id)], list(d.bbox), d.confidence) for d in detector.detect(image, index)]
            candidate[row["id"]] = [d for d in found if d[1] and d[2] >= THRESHOLDS[d[0]]]
    finally:
        detector.close()
    result = {"images": len(selected), "device": args.device, "precision": "fp16" if half else "fp32",
              "versions": {n: importlib.metadata.version(n) for n in ("torch", "torchvision", "transformers")},
              "weights_sha256": metadata["sha256"],
              "dataset_manifest_sha256": hashlib.sha256((args.dataset / "manifest.json").read_bytes()).hexdigest(),
              "reference_sha256": hashlib.sha256(args.reference.read_bytes()).hexdigest(),
              "thresholds": THRESHOLDS,
              "criteria": {"minimum_box_iou": MINIMUM_IOU, "or_maximum_edge_shift_pixels": MAXIMUM_EDGE_SHIFT,
                           "maximum_score_delta": MAXIMUM_SCORE_DELTA,
                           "unmatched_detections": 0},
              **compare(reference, candidate),
              "scope": "30 public calibration photos; numerical compatibility only, not cafe accuracy"}
    (args.output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
