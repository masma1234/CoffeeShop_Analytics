"""Fixed public cafe test set (Open Images validation and test) and detector comparison.

Public photos only: nothing here measures accuracy in a particular cafe. Images,
label files and predictions stay outside Git; only the manifest of IDs, hashes and
licences is meant to be committed.

  prepare  pick cafe-like images, download them, remove leaks, write manifest.json
  sheets   contact sheets of random images with their labels, for inspection
  predict  run one detector over a manifest (rfdetr-* needs the RF-DETR environment)
  score    precision, recall, false boxes and count error from saved predictions
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from coffee_ops.tracker import iou

IMAGE_URL = "https://open-images-dataset.s3.amazonaws.com/{folder}/{id}.jpg"
FOLDERS = {"test": "test", "val": "validation"}
PERSON = ("Person", "Man", "Woman", "Boy", "Girl")
TABLE = ("Table", "Coffee table", "Kitchen & dining room table")
VESSELS = ("Coffee cup", "Mug", "Wine glass", "Bottle")
# Labels for the liquid; usually drawn inside a vessel that has its own box.
CONTENTS = ("Drink", "Beer", "Cocktail", "Coffee (drink)", "Juice", "Tea", "Wine")
# The Food subtree of the Open Images box hierarchy (bbox_labels_600_hierarchy.json).
FOOD = ("Food", "Fast food", "Hot dog", "French fries", "Waffle", "Pancake", "Burrito", "Snack", "Pretzel",
        "Popcorn", "Cookie", "Dessert", "Muffin", "Ice cream", "Cake", "Candy", "Guacamole", "Fruit", "Apple",
        "Grape", "Common fig", "Pear", "Strawberry", "Tomato", "Lemon (plant)", "Banana", "Orange (fruit)",
        "Peach", "Mango", "Pineapple", "Grapefruit", "Pomegranate", "Watermelon", "Cantaloupe", "Egg",
        "Baked goods", "Bagel", "Bread", "Pastry", "Doughnut", "Croissant", "Tart", "Mushroom", "Pasta", "Pizza",
        "Seafood", "Squid", "Shellfish", "Oyster", "Lobster", "Shrimp", "Crab", "Taco", "Vegetable", "Cucumber",
        "Radish", "Artichoke", "Potato", "Garden Asparagus", "Squash (Plant)", "Pumpkin", "Zucchini", "Cabbage",
        "Carrot", "Salad", "Broccoli", "Bell pepper", "Winter melon", "Honeycomb", "Sandwich", "Hamburger",
        "Submarine sandwich", "Dairy Product", "Cheese", "Milk", "Sushi")
# For each detector class (COCO name): the labels that must have been checked on an
# image before an unmatched box of that class may be called false.
VERIFY = {"person": PERSON, "dining table": TABLE, "cup": ("Coffee cup", "Mug"), "wine glass": ("Wine glass",),
          "bottle": ("Bottle",), "banana": ("Banana",), "apple": ("Apple",), "orange": ("Orange (fruit)",),
          "sandwich": ("Sandwich", "Hamburger", "Submarine sandwich"), "broccoli": ("Broccoli",),
          "carrot": ("Carrot",), "hot dog": ("Hot dog",), "pizza": ("Pizza",), "donut": ("Doughnut",),
          "cake": ("Cake",)}
FOOD_MODEL = {"banana", "apple", "orange", "sandwich", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake"}
GROUPS = {
    "person": {"labels": set(PERSON), "model_names": {"person"}},
    "dining_table": {"labels": set(TABLE), "model_names": {"dining table"}},
    "drink": {"labels": set(VESSELS + CONTENTS), "model_names": {"cup", "wine glass", "bottle"}},
    "plate": {"labels": {"Plate", "Saucer"}, "model_names": set()},  # COCO has no plate class
    "food": {"labels": set(FOOD), "model_names": FOOD_MODEL},
}
# A fine-tuned model answers with the group itself, under this prefix.
for _group, _spec in GROUPS.items():
    VERIFY["cafe:" + _group] = tuple(_spec["labels"])
GROUP_OF_LABEL = {label: group for group, spec in GROUPS.items() for label in spec["labels"]}
GROUP_OF_MODEL = {name: group for group, spec in GROUPS.items() for name in spec["model_names"]}
GROUP_OF_MODEL.update({"cafe:" + group: group for group in GROUPS})
COCO_GROUPS = {group for group, spec in GROUPS.items() if spec["model_names"]}


def _inside(inner, outer) -> float:
    """Share of `inner` covered by `outer`."""
    width = min(inner[2], outer[2]) - max(inner[0], outer[0])
    height = min(inner[3], outer[3]) - max(inner[1], outer[1])
    area = (inner[2]-inner[0]) * (inner[3]-inner[1])
    return max(0, width) * max(0, height) / area if area else 0


def truth_for(boxes: list[dict]) -> tuple[list[dict], list[dict]]:
    """One truth box per object; group and depiction boxes become ignore regions."""
    truth: list[dict] = []
    ignore: list[dict] = []
    for item in sorted(boxes, key=lambda b: b["name"] in CONTENTS):
        group = GROUP_OF_LABEL.get(item["name"])
        if group is None:
            continue
        entry = {"group": group, "bbox": item["bbox"]}
        if item["group_of"] or item["depiction"]:
            ignore.append(entry)
            continue
        same = [t for t in truth if t["group"] == group]
        if any(iou(tuple(entry["bbox"]), tuple(t["bbox"])) >= .5
               or item["name"] in CONTENTS and _inside(entry["bbox"], t["bbox"]) >= .8 for t in same):
            continue
        truth.append(entry)
    return truth, ignore


def cafe_like(truth: list[dict]) -> bool:
    groups = {t["group"] for t in truth}
    return "dining_table" in groups and bool(groups & {"drink", "food", "plate"})


def _span(low: float, high: float) -> tuple[float, float]:
    """Centre and size in six decimals that stay inside 0..1 after rounding."""
    low, high = max(low, 0), min(high, 1)
    centre, size = round((low + high) / 2, 6), round(high - low, 6)
    while centre - size / 2 < 0 or centre + size / 2 > 1:
        size = round(size - 1e-6, 6)
    return centre, size


def _yolo(truth: list[dict]) -> list[str]:
    ids = {group: index for index, group in enumerate(GROUPS)}
    lines = []
    for t in truth:
        (x, w), (y, h) = _span(t["bbox"][0], t["bbox"][2]), _span(t["bbox"][1], t["bbox"][3])
        lines.append(f"{ids[t['group']]} {x:g} {y:g} {w:g} {h:g}")
    return lines


def training_labels(truth: list[dict], ignore: list[dict]) -> list[str] | None:
    """YOLO lines, or None: a trainer cannot skip a crowd region, so it would learn it as background."""
    if ignore or not cafe_like(truth):
        return None
    return _yolo(truth)


def drink_checked(verified: set) -> bool:
    """Somebody looked for drinks; otherwise cups are likely unlabelled and would be learned as background."""
    return bool(verified & GROUPS["drink"]["labels"])


def pre_labels(truth: list[dict], proposals: list, verified: set, thresholds: dict) -> list[dict]:
    """Model boxes (name, confidence, bbox) for classes nobody checked on this training image."""
    added: list[dict] = []
    for name, confidence, bbox in proposals:
        group = GROUP_OF_MODEL.get(name)
        if group is None or confidence < thresholds.get(group, 1) or verified & set(VERIFY[name]):
            continue
        if any(t["group"] == group and (iou(tuple(bbox), tuple(t["bbox"])) >= .5
               or group == "drink" and _inside(t["bbox"], bbox) >= .8) for t in truth + added):
            continue
        added.append({"group": group, "bbox": bbox})
    return added


def holdout_split(authors: list, count: int = 20) -> list[str]:
    """"test" for the first `count` pictures whose author appears only once, else "train"."""
    times = Counter(authors)
    alone = set([i for i, author in enumerate(authors) if times[author] == 1][:count])
    return ["test" if i in alone else "train" for i in range(len(authors))]


def sample_ids(ids, count: int, seed: int) -> list:
    return random.Random(seed).sample(sorted(ids), min(count, len(ids)))


def dhash(image) -> int:
    """64-bit difference hash; near-identical pictures differ in a few bits."""
    small = image.convert("L").resize((9, 8))
    pixels = small.tobytes()
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = bits << 1 | (pixels[y*9+x] > pixels[y*9+x+1])
    return bits


def drop_leaks(candidates: list[dict], holdout: list[dict], distance: int = 6) -> list[dict]:
    """Remove candidates sharing an author with the holdout, or looking like any kept picture."""
    authors = {r["author"] for r in holdout}
    seen = [r["dhash"] for r in holdout]
    kept = []
    for row in candidates:
        if row["author"] in authors or any((row["dhash"] ^ other).bit_count() <= distance for other in seen):
            continue
        seen.append(row["dhash"])
        kept.append(row)
    return kept


def _found(row: dict, group: str, thresholds: dict) -> list[dict]:
    """Accepted boxes of one group, one box per object, as the app counts them."""
    names = GROUPS[group]["model_names"] | {"cafe:" + group}
    kept: list[dict] = []
    for p in sorted((p for p in row["predictions"] if p["name"] in names
                     and p["confidence"] >= thresholds.get(p["name"], thresholds.get(group, .25))),
                    key=lambda p: p["confidence"], reverse=True):
        if all(iou(tuple(p["bbox"]), tuple(k["bbox"])) <= .5 for k in kept):
            kept.append(p)
    return kept


def _count(row: dict, group: str, thresholds: dict, by_group: bool = False) -> tuple[int, int, int, int]:
    truth = [t for t in row["truth"] if t["group"] == group]
    ignored = [i["bbox"] for i in row["ignore"] if i["group"] == group]
    checked = set(row["verified"])
    used: set[int] = set()
    tp = fp = skipped = 0
    for p in _found(row, group, thresholds):
        score, index = max(((iou(tuple(p["bbox"]), tuple(t["bbox"])), i) for i, t in enumerate(truth)
                            if i not in used), default=(0, -1))
        if score >= .5:
            used.add(index)
            tp += 1
        elif (any(_inside(p["bbox"], box) >= .5 for box in ignored)
              or not checked & (GROUPS[group]["labels"] if by_group else set(VERIFY[p["name"]]))):
            skipped += 1
        else:
            fp += 1
    return tp, fp, len(truth)-tp, skipped


def evaluate(rows: list[dict], thresholds: dict, supported: set | None = None, by_group: bool = False) -> dict:
    """Per group at IoU 0.5. Count error is per image, over every image.

    `by_group` judges every model by the same rule: a fine-tuned model names only the group.
    """
    result = {}
    supported = COCO_GROUPS if supported is None else supported
    for group in GROUPS:
        objects = sum(t["group"] == group for r in rows for t in r["truth"])
        if group not in supported:
            result[group] = {"supported": False, "objects": objects, "precision": None, "recall": None}
            continue
        totals = [0, 0, 0, 0]
        error = 0
        for row in rows:
            tp, fp, fn, skipped = _count(row, group, thresholds, by_group)
            totals = [a+b for a, b in zip(totals, (tp, fp, fn, skipped))]
            error += abs(tp+fp - (tp+fn))
        tp, fp, fn, skipped = totals
        result[group] = {"supported": True, "objects": objects, "images": len(rows), "tp": tp, "fp": fp, "fn": fn,
                         "not_judged": skipped, "precision": tp/(tp+fp) if tp+fp else None,
                         "recall": tp/(tp+fn) if tp+fn else None,
                         "false_boxes_per_image": fp/len(rows) if rows else None,
                         "mean_count_error": error/len(rows) if rows else None}
    return result


def choose_thresholds(rows: list[dict], supported: set | None = None, by_group: bool = False) -> dict:
    """Best F1 per group on validation rows; ties go to the higher threshold."""
    if not rows or any(r["split"] != "val" for r in rows):
        raise ValueError("Thresholds are chosen on validation rows only")
    chosen = {}
    supported = COCO_GROUPS if supported is None else supported
    for group in GROUPS:
        if group not in supported or not any(t["group"] == group for r in rows for t in r["truth"]):
            continue
        scores = []
        for step in range(1, 20):
            threshold = round(step * .05, 2)
            totals = [sum(v) for v in zip(*(_count(r, group, {group: threshold}, by_group) for r in rows))]
            tp, fp, fn = totals[:3]
            scores.append((2*tp/(2*tp+fp+fn) if tp else 0, threshold))
        chosen[group] = max(scores)[1]
    return chosen


def download(url: str, attempts: int = 5, opener=urllib.request.urlopen, sleep=time.sleep) -> bytes:
    """One file, at most 20 MB. A dropped connection is retried; an HTTP error answer is not."""
    for attempt in range(1, attempts + 1):
        try:
            with opener(url, timeout=60) as response:
                data = response.read(20_000_001)
            break
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == attempts:
                raise
            sleep(2 ** attempt)
    if len(data) > 20_000_000:
        raise ValueError("Download size limit reached")
    return data


def _read(path: Path):
    with path.open(encoding="utf-8", newline="") as stream:
        yield from csv.DictReader(stream)


def _split_rows(csv_dir: Path, folder: str) -> tuple[dict, dict, dict]:
    names = {r["LabelName"]: r["DisplayName"] for r in _read(csv_dir / "oidv7-class-descriptions-boxable.csv")}
    boxes: dict = defaultdict(list)
    for r in _read(csv_dir / f"{folder}-annotations-bbox.csv"):
        boxes[r["ImageID"]].append({"name": names.get(r["LabelName"], ""),
            "bbox": [float(r["XMin"]), float(r["YMin"]), float(r["XMax"]), float(r["YMax"])],
            "group_of": r["IsGroupOf"] == "1", "depiction": r["IsDepiction"] == "1"})
    verified: dict = defaultdict(set)
    for r in _read(csv_dir / f"{folder}-annotations-human-imagelabels-boxable.csv"):
        verified[r["ImageID"]].add(names.get(r["LabelName"], ""))
    credits = {r["ImageID"]: r for r in _read(csv_dir / f"{folder}-images-with-rotation.csv")}
    return boxes, verified, credits


def prepare(args) -> None:
    from PIL import Image
    args.output.mkdir(parents=True, exist_ok=False)
    wanted = {"test": args.test, "val": args.val}
    rows: dict = {}
    spent = 0
    for split, count in wanted.items():
        folder = FOLDERS[split]
        boxes, verified, credits = _split_rows(args.csv, folder)
        cafe = {}
        for image_id, found in boxes.items():
            truth, ignore = truth_for(found)
            # Rotated originals would need their boxes turned; leave them out.
            if cafe_like(truth) and image_id in credits and float(credits[image_id]["Rotation"] or 0) == 0:
                cafe[image_id] = (truth, ignore)
        print(split, "cafe-like images:", len(cafe), flush=True)
        (args.output / split).mkdir()
        candidates = []
        # Take extra so that removing leaks still leaves the requested number.
        for image_id in sample_ids(cafe, int(count * 1.4), args.seed):
            path = args.output / split / (image_id + ".jpg")
            data = download(IMAGE_URL.format(folder=folder, id=image_id))
            spent += len(data)
            if spent > args.max_bytes:
                raise ValueError("Download size limit reached")
            path.write_bytes(data)
            with Image.open(path) as image:
                picture_hash, size = dhash(image), image.size
            credit = credits[image_id]
            truth, ignore = cafe[image_id]
            candidates.append({"id": image_id, "split": split, "file": f"{split}/{image_id}.jpg",
                "width": size[0], "height": size[1], "sha256": hashlib.sha256(data).hexdigest(),
                "dhash": picture_hash, "author": credit["Author"], "license": credit["License"],
                "source_page": credit["OriginalLandingURL"], "truth": truth, "ignore": ignore,
                "verified": sorted(verified.get(image_id, set()))})
        # Test first: validation must not share authors or near-copies with it.
        if split == "test":
            kept, seen = [], []
            for row in candidates:
                if all((row["dhash"] ^ other).bit_count() > 6 for other in seen):
                    kept.append(row)
                    seen.append(row["dhash"])
        else:
            kept = drop_leaks(candidates, rows["test"])
        rows[split] = kept[:count]
        for row in candidates:
            if row not in rows[split]:
                (args.output / row["file"]).unlink()
        print(split, "kept:", len(rows[split]), "downloaded bytes so far:", spent, flush=True)
    images = rows["test"] + rows["val"]
    manifest = {"source": "Open Images V7 validation and test splits", "annotations_license": "CC BY 4.0",
                "image_license_note": "Listed as CC BY 2.0 by the publisher; no warranty", "seed": args.seed,
                "label_files_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                       for p in sorted(args.csv.glob("*.csv"))},
                "labels_checked_by_owner": False, "images": images}
    (args.output / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")


def prepare_train(args) -> None:
    """Training images from the Open Images train split, in the manifest format of scripts/train_rtdetr.py."""
    from concurrent.futures import ThreadPoolExecutor

    from PIL import Image
    args.output.mkdir(parents=True, exist_ok=False)
    held = json.loads(args.testset.read_text(encoding="utf-8"))["images"]
    names = {r["LabelName"]: r["DisplayName"] for r in _read(args.csv / "oidv7-class-descriptions-boxable.csv")}
    wanted = {code for code, name in names.items() if name in GROUP_OF_LABEL}
    tables = {code for code, name in names.items() if name in TABLE}
    boxes_file = args.train_csv / "oidv6-train-annotations-bbox.csv"
    # Two passes keep memory small: first which images have a table, then their boxes.
    with_table = {r["ImageID"] for r in _read(boxes_file) if r["LabelName"] in tables}
    print("images with a table:", len(with_table), flush=True)
    boxes: dict = defaultdict(list)
    for r in _read(boxes_file):
        if r["LabelName"] in wanted and r["ImageID"] in with_table:
            boxes[r["ImageID"]].append({"name": names[r["LabelName"]],
                "bbox": [float(r["XMin"]), float(r["YMin"]), float(r["XMax"]), float(r["YMax"])],
                "group_of": r["IsGroupOf"] == "1", "depiction": r["IsDepiction"] == "1"})
    verified: dict = defaultdict(set)
    for r in _read(args.train_csv / "train-annotations-human-imagelabels-boxable.csv"):
        if r["ImageID"] in boxes:
            verified[r["ImageID"]].add(names.get(r["LabelName"], ""))
    labels = {}
    for image_id, found in boxes.items():
        truth, ignore = truth_for(found)
        if training_labels(truth, ignore) and drink_checked(verified[image_id]):
            labels[image_id] = truth
    credits = {r["ImageID"]: r["Author"] for r in _read(args.train_csv / "train-images-boxable-with-rotation.csv")
               if r["ImageID"] in labels and float(r["Rotation"] or 0) == 0}
    picked = sample_ids(credits, args.count, args.seed)
    print("usable images:", len(credits), "downloading:", len(picked), flush=True)
    (args.output / "images").mkdir()
    (args.output / "labels").mkdir()

    def fetch(image_id):
        path = args.output / "images" / (image_id + ".jpg")
        cached = args.cache / path.name if args.cache else None
        data = (cached.read_bytes() if cached and cached.is_file()
                else download(IMAGE_URL.format(folder="train", id=image_id)))
        path.write_bytes(data)
        with Image.open(path) as image:
            return {"id": image_id, "author": credits[image_id], "dhash": dhash(image),
                    "width": image.size[0], "height": image.size[1], "bytes": len(data)}

    with ThreadPoolExecutor(max_workers=8) as pool:
        fetched = list(pool.map(fetch, picked))
    print("downloaded bytes:", sum(r["bytes"] for r in fetched), flush=True)
    kept = drop_leaks(fetched, held)
    for row in fetched:
        if row not in kept:
            (args.output / "images" / (row["id"] + ".jpg")).unlink()
    thresholds = (json.loads(args.thresholds.read_text(encoding="utf-8"))["validation_thresholds"]
                  if args.thresholds else None)
    run = _hf_detector(args)[0] if thresholds else None
    rows, added = [], 0
    # The trainer requires a test split and never trains or selects on it.
    for row, split in zip(kept, holdout_split([r["author"] for r in kept])):
        truth = labels[row["id"]]
        if run:
            w, h = row["width"], row["height"]
            proposals = [(name, score, [box[0]/w, box[1]/h, box[2]/w, box[3]/h])
                         for name, score, box in run(args.output / "images" / (row["id"] + ".jpg"))]
            extra = pre_labels(truth, proposals, verified[row["id"]], thresholds)
            truth, added = truth + extra, added + len(extra)
        (args.output / "labels" / (row["id"] + ".txt")).write_text(
            "\n".join(training_labels(truth, [])) + "\n", encoding="utf-8")
        rows.append({"image": f"images/{row['id']}.jpg", "label": f"labels/{row['id']}.txt",
                     "split": split, "width": row["width"], "height": row["height"],
                     "camera_id": row["author"], "environment_id": row["author"], "video_id": row["author"]})
    print("boxes added by the model:", added, flush=True)
    for row in (r for r in held if r["split"] == "val"):
        label = args.output / "labels" / (row["id"] + ".txt")
        label.write_text("".join(line + "\n" for line in _yolo(row["truth"])), encoding="utf-8")
        rows.append({"image": str((args.testset.parent / row["file"]).resolve()), "label": f"labels/{row['id']}.txt",
                     "split": "val", "width": row["width"], "height": row["height"],
                     "camera_id": row["author"], "environment_id": row["author"], "video_id": row["author"]})
    (args.output / "manifest.json").write_text(json.dumps({"dataset_version": "openimages-cafe-train-v1",
        "synthetic": False, "classes": {str(n): group for n, group in enumerate(GROUPS)}, "images": rows,
        "pre_labels": {"model": args.model if run else None, "boxes_added": added, "thresholds": thresholds,
                       "labels_checked_by_owner": False}}),
        encoding="utf-8")
    print("train images:", sum(r["split"] == "train" for r in rows), flush=True)


COLOURS = {"person": (255, 60, 60), "dining_table": (60, 200, 60), "drink": (60, 120, 255),
           "plate": (255, 200, 0), "food": (220, 60, 220)}


def sheets(args) -> None:
    from PIL import Image, ImageDraw
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in manifest["images"] if r["split"] == args.split}
    picked = sample_ids(rows, args.count, args.seed)
    args.output.mkdir(parents=True, exist_ok=False)
    for page in range(0, len(picked), 10):
        sheet = Image.new("RGB", (2000, 5 * 620), "white")
        for n, image_id in enumerate(picked[page:page+10]):
            with Image.open(args.manifest.parent / rows[image_id]["file"]) as opened:
                image = opened.convert("RGB")
            image.thumbnail((990, 590))
            draw = ImageDraw.Draw(image)
            for entry, width in [(t, 3) for t in rows[image_id]["truth"]] + [(i, 1) for i in rows[image_id]["ignore"]]:
                b = entry["bbox"]
                draw.rectangle([b[0]*image.width, b[1]*image.height, b[2]*image.width, b[3]*image.height],
                               outline=COLOURS[entry["group"]], width=width)
            x, y = (n % 2) * 1000, (n // 2) * 620
            sheet.paste(image, (x, y + 20))
            ImageDraw.Draw(sheet).text((x + 4, y + 4), f"{page+n+1} {image_id}", fill="black")
        sheet.save(args.output / f"sheet-{page//10+1}.jpg", quality=80)


def _hf_detector(args):
    # Cached weights only; set before huggingface_hub is imported.
    os.environ["HF_HOME"] = str(ROOT / "var/model-benchmark/huggingface")
    os.environ["HF_HUB_OFFLINE"] = "1"
    from types import SimpleNamespace

    from scripts.benchmark_models import build_detector
    from scripts.verify_training_notebook import load_namespace
    names = dict(enumerate(load_namespace()["COCO_NAMES"]))
    options = SimpleNamespace(model=args.model, revision=args.revision, work=ROOT / "var/model-benchmark",
                              device="cuda:0", precision="fp16", imgsz=args.imgsz, download=False, confidence=.05)
    predict, provenance = build_detector(options, names)
    aliases = {"diningtable": "dining table", "aeroplane": "airplane", "sofa": "couch"}

    def run(path):
        import cv2
        image = cv2.imread(str(path))
        return [(aliases.get(names[d["class_id"]], names[d["class_id"]]), d["confidence"], d["bbox"])
                for d in predict(image)]
    return run, provenance


def _local_detector(checkpoint: Path, imgsz: int):
    """A checkpoint written by scripts/train_rtdetr.py; its classes are the groups."""
    import torch
    from PIL import Image
    from transformers import AutoModelForObjectDetection

    from coffee_ops.detector import rtdetr_image_processor_class
    model = AutoModelForObjectDetection.from_pretrained(checkpoint, local_files_only=True, use_safetensors=True)
    model.to("cuda:0", dtype=torch.float16).eval()
    processor = rtdetr_image_processor_class().from_pretrained(checkpoint, local_files_only=True)
    processor.size = {"height": imgsz, "width": imgsz}

    def run(path):
        with Image.open(path) as opened:
            image = opened.convert("RGB")
        pixels = processor(images=image, return_tensors="pt")["pixel_values"].to("cuda:0", dtype=torch.float16)
        with torch.inference_mode():
            output = model(pixel_values=pixels)
        found = processor.post_process_object_detection(output, threshold=.05,
                                                        target_sizes=[(image.height, image.width)])[0]
        return [("cafe:" + model.config.id2label[int(c)], float(s), b) for c, s, b in
                zip(found["labels"].cpu().tolist(), found["scores"].cpu().tolist(), found["boxes"].cpu().tolist())]
    weights = checkpoint / "model.safetensors"
    return run, {"checkpoint": str(checkpoint), "weights_sha256": hashlib.sha256(weights.read_bytes()).hexdigest()}


def _rfdetr_detector(args):
    import rfdetr
    from rfdetr.assets.coco_classes import COCO_CLASSES
    cls = {"rfdetr-small": rfdetr.RFDETRSmall, "rfdetr-medium": rfdetr.RFDETRMedium}[args.model]
    model = cls(pretrain_weights=str(args.weights), trust_checkpoint=True)

    def run(path):
        from PIL import Image
        with Image.open(path) as opened:
            found = model.predict(opened.convert("RGB"), threshold=.05)
        return [(COCO_CLASSES.get(int(c), ""), float(s), [float(v) for v in box])
                for c, s, box in zip(found.class_id, found.confidence, found.xyxy)]
    return run, {"weights_sha256": hashlib.sha256(args.weights.read_bytes()).hexdigest(),
                 "resolution": model.model_config.resolution}


def predict(args) -> None:
    import torch
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if args.checkpoint:
        run, provenance = _local_detector(args.checkpoint, args.imgsz)
    else:
        run, provenance = (_rfdetr_detector if args.model.startswith("rfdetr") else _hf_detector)(args)
    first = args.manifest.parent / manifest["images"][0]["file"]
    for _ in range(10):
        run(first)
    torch.cuda.synchronize()
    torch.cuda.reset_peak_memory_stats()
    output, times = {}, []
    for row in manifest["images"]:
        path = args.manifest.parent / row["file"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError("Image changed after the manifest was frozen")
        started = time.perf_counter()
        found = run(path)
        torch.cuda.synchronize()
        times.append((time.perf_counter() - started) * 1000)
        w, h = row["width"], row["height"]
        output[row["id"]] = [{"name": name, "confidence": round(score, 4),
            "bbox": [box[0]/w, box[1]/h, box[2]/w, box[3]/h]}
            for name, score, box in found if name in GROUP_OF_MODEL]
    times.sort()
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump({"model": args.model, "imgsz": args.imgsz, "provenance": provenance,
                   "groups": sorted(GROUPS if args.checkpoint else COCO_GROUPS),
                   "manifest_sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
                   "gpu": torch.cuda.get_device_name(), "median_ms": times[len(times)//2],
                   "p95_ms": times[int(len(times)*.95)],
                   "gpu_peak_allocated_MiB": torch.cuda.max_memory_allocated()/2**20,
                   "predictions": output}, stream)


# The app's own thresholds for the current model (person, bottle, cup; others 0.25).
APP_THRESHOLDS = {"person": .55, "bottle": .45, "cup": .55}


def score(args) -> None:
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    saved = json.loads(args.predictions.read_text(encoding="utf-8"))
    if saved["manifest_sha256"] != hashlib.sha256(args.manifest.read_bytes()).hexdigest():
        raise ValueError("Predictions belong to another manifest")
    rows = [{**r, "predictions": saved["predictions"][r["id"]]} for r in manifest["images"]]
    val = [r for r in rows if r["split"] == "val"]
    test = [r for r in rows if r["split"] == "test"]
    supported = set(saved.get("groups", COCO_GROUPS))
    thresholds = choose_thresholds(val, supported, args.by_group)
    result = {"model": saved["model"], "judged_by": "group" if args.by_group else "class", "labels_checked_by_owner": manifest["labels_checked_by_owner"],
              "median_ms": saved["median_ms"], "p95_ms": saved["p95_ms"],
              "gpu_peak_allocated_MiB": saved["gpu_peak_allocated_MiB"],
              "validation_thresholds": thresholds, "test_at_validation_thresholds": evaluate(test, thresholds, supported, args.by_group)}
    if args.app_thresholds:
        result["test_at_app_thresholds"] = evaluate(test, APP_THRESHOLDS, by_group=args.by_group)
    print(json.dumps(result, indent=1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--csv", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--test", type=int, default=500)
    p.add_argument("--val", type=int, default=200)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--max-bytes", type=int, default=3_000_000_000)
    p = sub.add_parser("prepare-train")
    p.add_argument("--csv", type=Path, required=True)
    p.add_argument("--train-csv", type=Path, required=True)
    p.add_argument("--testset", type=Path, required=True, help="manifest.json of prepare")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--count", type=int, default=2500)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--cache", type=Path, help="folder of images already downloaded")
    p.add_argument("--thresholds", type=Path, help="score output; pre-label unchecked classes at these thresholds")
    p.add_argument("--model", default="dfine-small", help="pre-labelling model")
    p.add_argument("--revision")
    p.add_argument("--imgsz", type=int, default=512)
    p = sub.add_parser("sheets")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--split", choices=["test", "val"], default="test")
    p.add_argument("--count", type=int, default=50)
    p.add_argument("--seed", type=int, default=7)
    p = sub.add_parser("predict")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--model", required=True,
                   choices=["rtdetr-v2-r18", "dfine-small", "rfdetr-small", "rfdetr-medium", "fine-tuned"])
    p.add_argument("--checkpoint", type=Path, help="local folder written by scripts/train_rtdetr.py")
    p.add_argument("--revision")
    p.add_argument("--weights", type=Path)
    p.add_argument("--imgsz", type=int, default=512, help="Hugging Face models only")
    p = sub.add_parser("score")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--predictions", type=Path, required=True)
    p.add_argument("--app-thresholds", action="store_true")
    p.add_argument("--by-group", action="store_true", help="same judging rule for COCO and fine-tuned models")
    args = parser.parse_args()
    {"prepare": prepare, "prepare-train": prepare_train, "sheets": sheets, "predict": predict, "score": score}[args.command](args)


if __name__ == "__main__":
    main()
