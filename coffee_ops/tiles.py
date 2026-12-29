"""Optional calibrated crops: map boxes back to the frame, merge duplicates, size check."""
from __future__ import annotations

from .schema import Detection
from .tracker import iou

# Two cells of the detector's finest 8 px stride; a design floor, not a measured limit.
MINIMUM_OBJECT_PIXELS = 16


def _cut(box: tuple, region: tuple, frame: tuple) -> bool:
    """True when the box touches a crop edge that lies inside the frame."""
    return any(abs(box[i] - region[i]) <= 2 and region[i] != frame[i] for i in range(4))


def merge(passes: list[tuple[tuple, list[Detection]]], width: int, height: int) -> list[Detection]:
    """passes: (region, detections in region coordinates). The first region is the full frame."""
    frame = (0, 0, width, height)
    found = []
    for region, detections in passes:
        x, y = region[0], region[1]
        for d in detections:
            box = (d.bbox[0] + x, d.bbox[1] + y, d.bbox[2] + x, d.bbox[3] + y)
            found.append((Detection(d.class_id, box, d.confidence), region))
    kept: list[tuple[Detection, tuple]] = []
    for d, region in sorted(found, key=lambda item: item[0].confidence, reverse=True):
        duplicate = False
        for index, (other, other_region) in enumerate(kept):
            if other.class_id != d.class_id:
                continue
            if iou(d.bbox, other.bbox) > .5:
                duplicate = True
                break
            if region == other_region:
                continue
            overlap = (max(0, min(d.bbox[2], other.bbox[2]) - max(d.bbox[0], other.bbox[0]))
                       * max(0, min(d.bbox[3], other.bbox[3]) - max(d.bbox[1], other.bbox[1])))
            area = lambda b: (b[2] - b[0]) * (b[3] - b[1])
            small, small_region, big = ((d, region, other) if area(d.bbox) <= area(other.bbox)
                                        else (other, other_region, d))
            # A fragment cut off by a crop edge, mostly inside the other view's whole object.
            if overlap / area(small.bbox) > .8 and _cut(small.bbox, small_region, frame):
                if small is other:
                    kept[index] = (d, region)  # keep the whole box, not the higher-scored fragment
                duplicate = True
                break
        if not duplicate:
            kept.append((d, region))
    return [d for d, _ in kept]


def object_pixels(config, camera_id: str, view_width_cm: float, object_cm: float = 8) -> dict:
    """Expected object width at detector input for the full frame and each crop.

    view_width_cm is the real width covered by the full frame at counter depth.
    """
    if view_width_cm <= 0 or object_cm <= 0:
        raise ValueError("View and object widths must be positive")
    camera, model = config.camera(camera_id), config.data["model"]
    backend = model.get("backend", "yolo")
    image_size = model.get("image_size", 512 if backend == "rtdetr_v2" else 640)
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
