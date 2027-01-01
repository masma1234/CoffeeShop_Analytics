"""Optional calibrated crops: map boxes back to the frame, merge duplicates, size check."""
from __future__ import annotations

import numpy as np

from .schema import Detection

# Two cells of the detector's finest 8 px stride; a design floor, not a measured limit.
MINIMUM_OBJECT_PIXELS = 16


def _cut(box: tuple, region: tuple, frame: tuple) -> bool:
    """True when the box touches a crop edge that lies inside the frame."""
    return any(abs(box[i] - region[i]) <= 2 and region[i] != frame[i] for i in range(4))


def suppress_duplicates(detections: list[Detection], limit: float) -> list[Detection]:
    """Drop a box that overlaps a stronger box of its class by more than `limit` IoU. Input order is kept."""
    if not detections:
        return []
    boxes = np.array([d.bbox for d in detections], dtype=float)
    classes = np.array([d.class_id for d in detections])
    areas = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    alive = np.ones(len(detections), dtype=bool)
    kept = np.zeros(len(detections), dtype=bool)
    for i in np.argsort([-d.confidence for d in detections], kind="stable"):
        if not alive[i]:
            continue
        kept[i] = True
        width = np.minimum(boxes[:, 2], boxes[i, 2]) - np.maximum(boxes[:, 0], boxes[i, 0])
        height = np.minimum(boxes[:, 3], boxes[i, 3]) - np.maximum(boxes[:, 1], boxes[i, 1])
        overlap = np.clip(width, 0, None) * np.clip(height, 0, None)
        alive &= ~((classes == classes[i]) & (overlap > limit * (areas + areas[i] - overlap)))
    return [d for d, keep in zip(detections, kept) if keep]


def merge(passes: list[tuple[tuple, list[Detection]]], width: int, height: int) -> list[Detection]:
    """passes: (region, detections in region coordinates). The first region is the full frame."""
    frame = (0, 0, width, height)
    found = []
    for region, detections in passes:
        x, y = region[0], region[1]
        for d in detections:
            box = (d.bbox[0] + x, d.bbox[1] + y, d.bbox[2] + x, d.bbox[3] + y)
            found.append((Detection(d.class_id, box, d.confidence), region))
    area = lambda box: (box[2] - box[0]) * (box[3] - box[1])
    confidence = [d.confidence for d, _ in found]
    fragments: set[int] = set()
    # Smallest first, so a score passes on through a fragment that is itself cut off.
    for i in sorted(range(len(found)), key=lambda n: area(found[n][0].bbox)):
        d, region = found[i]
        if not _cut(d.bbox, region, frame):
            continue
        for j, (other, other_region) in enumerate(found):
            if other_region == region or other.class_id != d.class_id or area(other.bbox) <= area(d.bbox):
                continue
            overlap = (max(0, min(d.bbox[2], other.bbox[2]) - max(d.bbox[0], other.bbox[0]))
                       * max(0, min(d.bbox[3], other.bbox[3]) - max(d.bbox[1], other.bbox[1])))
            # Mostly inside another view's larger box: the same object seen whole.
            if overlap / area(d.bbox) > .8:
                fragments.add(i)
                confidence[j] = max(confidence[j], confidence[i])
    survivors = [Detection(d.class_id, d.bbox, confidence[i]) for i, (d, _) in enumerate(found) if i not in fragments]
    return suppress_duplicates(sorted(survivors, key=lambda item: item.confidence, reverse=True), .5)


def object_pixels(config, camera_id: str, view_width_cm: float, object_cm: float = 8) -> dict:
    """Expected object width at detector input for the full frame and each crop.

    view_width_cm is the real width covered by the full frame at counter depth.
    """
    if view_width_cm <= 0 or object_cm <= 0:
        raise ValueError("View and object widths must be positive")
    camera, model = config.camera(camera_id), config.data["model"]
    backend = model.get("backend", "yolo")
    image_size = model.get("image_size", 512 if backend == "rtdetr_v2" else 640)
    image_size = model.get("drink_pass", {}).get("image_size", image_size)  # the size that sees cups
    source_pixels = camera["width"] * object_cm / view_width_cm
    regions = [("full_frame", 0, 0, camera["width"], camera["height"])]
    regions += [(f"crop_{i}", *crop) for i, crop in enumerate(camera.get("crops", []))]
    rows = []
    for name, x1, y1, x2, y2 in regions:
        # RT-DETR squashes each side to image_size; YOLO letterboxes the longer side.
        side = x2 - x1 if backend == "rtdetr_v2" else max(x2 - x1, y2 - y1)
        rows.append({"region": name, "pixels": round(source_pixels * image_size / side, 1)})
    best = max(row["pixels"] for row in rows)
    warnings = [] if best >= MINIMUM_OBJECT_PIXELS else [
        f"A {object_cm:g} cm object is about {best:g} px wide at detector input; aim for at least "
        f"{MINIMUM_OBJECT_PIXELS} px with a calibrated counter crop, a closer camera or a larger image_size."]
    return {"camera_id": camera_id, "image_size": image_size, "object_cm": object_cm,
            "view_width_cm": view_width_cm, "regions": rows, "warnings": warnings,
            "notice": "Geometric estimate for crops that cover the counter; it does not measure detection accuracy."}
