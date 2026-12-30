"""Propose table zones from a review run's "diningtable" boxes. The owner confirms them before use."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import cv2
import numpy as np

from .config import Config
from .schema import file_hash
from .tracker import iou

# The RT-DETRv2 checkpoint spells it "diningtable"; other COCO label sets use two words.
TABLE_NAMES = {"diningtable", "dining table"}
SAME_TABLE_IOU = .5
# shortcut: a table hidden or missed in over half of the sampled frames is not proposed; draw it by hand.
MIN_SEEN = .5


def _middle_frame(source):
    capture = cv2.VideoCapture(str(source))
    try:
        for _ in range(int(capture.get(cv2.CAP_PROP_FRAME_COUNT))//2):
            capture.grab()
        ok, image = capture.read()
    finally:
        capture.release()
    if not ok:
        raise ValueError("Cannot decode a preview frame from the source")
    return image


def propose_table_zones(review_directory, source, directory) -> dict:
    review, directory = Path(review_directory), Path(directory)
    manifest = json.loads((review/"run_manifest.json").read_text(encoding="utf-8"))
    if file_hash(str(source)) != manifest["source_sha256"]:
        raise ValueError("The source is not the recording of that review run")
    width, height = manifest["video"]["width"], manifest["video"]["height"]
    classes = {c["id"] for c in manifest["config"]["classes"] if c["name"] in TABLE_NAMES and c["enabled"]}
    if not classes:
        raise ValueError('The diningtable class was not enabled in that run; set "enabled": true '
                         "for it in the run's config and run annotate-video again")
    sampled = 0
    tables: list[dict[str, list]] = []
    with (review/"frames.jsonl").open(encoding="utf-8") as journal:
        for line in journal:
            row = json.loads(line)
            if not row["sampled"]:
                continue
            sampled += 1
            taken: set[int] = set()
            for found in sorted(row["accepted_detections"], key=lambda d: -d["confidence"]):
                if found["class_id"] not in classes:
                    continue
                scores = [(iou(tuple(np.median(t["boxes"], axis=0)), tuple(found["bbox"])), i)
                          for i, t in enumerate(tables) if i not in taken]
                score, index = max(scores, default=(0, -1))
                if score < SAME_TABLE_IOU:
                    index = len(tables)
                    tables.append({"boxes": [], "confidences": []})
                taken.add(index)
                tables[index]["boxes"].append(found["bbox"])
                tables[index]["confidences"].append(found["confidence"])
    kept = []
    for table in tables:
        if len(table["boxes"]) >= MIN_SEEN*sampled:
            x1, y1, x2, y2 = (int(round(v)) for v in np.median(table["boxes"], axis=0))
            box = (max(0, x1), max(0, y1), min(width, x2), min(height, y2))
            kept.append((box, len(table["boxes"]), float(np.median(table["confidences"]))))
    if not kept:
        raise ValueError("No dining table stayed put in at least half of the sampled frames; draw the zones by hand")
    kept.sort()
    entries: list[dict] = [{"confirmed": False,
                "zone": {"id": f"table-{n}", "kind": "table", "capacity": None,
                         "polygon": [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]},
                "frames_seen": seen, "median_confidence": confidence,
                "overlaps": [f"table-{m}" for m, (other, _, _) in enumerate(kept, 1)
                             if m != n and iou((x1, y1, x2, y2), other) > 0]}
               for n, ((x1, y1, x2, y2), seen, confidence) in enumerate(kept, 1)]
    image = _middle_frame(source)
    if image.shape[:2] != (height, width):
        raise ValueError("Decoded frame size differs from the review run")
    for entry in entries:
        points = np.array(entry["zone"]["polygon"], np.int32)
        cv2.polylines(image, [points], True, (0, 255, 255), 3)
        cv2.putText(image, entry["zone"]["id"], (int(points[0][0])+4, int(points[0][1])+24),
                    cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 255, 255), 2)
    directory.mkdir(parents=True, exist_ok=False)
    if not cv2.imwrite(str(directory/"preview.jpg"), image):
        raise OSError("Preview write failed")
    document = {"notice": 'Proposal only. Edit polygons, set each capacity and set "confirmed": true on the tables you accept.',
                "camera_id": manifest["camera_id"], "width": width, "height": height,
                "source_sha256": manifest["source_sha256"], "sampled_frames": sampled, "tables": entries}
    with (directory/"table_zones.json").open("x", encoding="utf-8") as f:
        json.dump(document, f, indent=2)
    return {"proposal": str(directory/"table_zones.json"), "preview": str(directory/"preview.jpg"),
            "proposed": [e["zone"]["id"] for e in entries], "overlapping": [e["zone"]["id"] for e in entries if e["overlaps"]]}


def apply_table_zones(config_path, proposal, new_config) -> dict:
    """Write a copy of the config with the confirmed tables added; the original is not changed."""
    config_path, new_config = Path(config_path).resolve(), Path(new_config).resolve()
    if new_config.parent != config_path.parent:
        raise ValueError("Write the new config in the same folder as the original, so its relative paths still hold")
    config = Config.load(config_path)
    document = json.loads(Path(proposal).read_text(encoding="utf-8"))
    data = copy.deepcopy(config.data)
    camera = Config(data, config.root).camera(document["camera_id"])
    if (camera["width"], camera["height"]) != (document["width"], document["height"]):
        raise ValueError("The proposal was made at another frame size than this camera")
    zones = [entry["zone"] for entry in document["tables"] if entry.get("confirmed") is True]
    if not zones:
        raise ValueError('No table is confirmed; set "confirmed": true on each table you accept')
    for zone in zones:
        if type(zone.get("capacity")) is not int or zone["capacity"] < 1:
            raise ValueError(f"Set the capacity (seats) of {zone.get('id')}; the model cannot know it")
    camera["zones"] = [*camera["zones"], *zones]
    Config(data, config.root).validate()
    with new_config.open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return {"config": str(new_config), "added": [z["id"] for z in zones], "left_out": len(document["tables"])-len(zones)}
