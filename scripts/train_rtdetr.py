"""Fine-tune a local RT-DETRv2 or D-FINE checkpoint on a validated, human-labelled dataset.

Nothing is downloaded. The test split is never read for training or selection.
Uses the dataset manifest format of `coffee_ops validate-dataset`.
"""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from coffee_ops.dataset import validate_dataset  # noqa: E402
from coffee_ops.pilot_evaluation import detection_stats, detection_summary  # noqa: E402
from coffee_ops.schema import file_hash, now  # noqa: E402

BENCHMARK = ROOT / "var/model-validation-20261116/coco-targets/manifest.json"


def augment(image, boxes: list, labels: list, rng: random.Random):
    """Zoom crop, horizontal flip and colour jitter; a box survives if 40% of it stays visible."""
    from PIL import Image, ImageEnhance, ImageOps
    width, height = image.size
    scale = rng.uniform(.7, 1.0)
    left, top = rng.uniform(0, width * (1 - scale)), rng.uniform(0, height * (1 - scale))
    right, bottom = left + width * scale, top + height * scale
    kept, kept_labels = [], []
    for (x1, y1, x2, y2), label in zip(boxes, labels):
        cx1, cy1, cx2, cy2 = max(x1, left), max(y1, top), min(x2, right), min(y2, bottom)
        if cx2 > cx1 and cy2 > cy1 and (cx2 - cx1) * (cy2 - cy1) >= .4 * (x2 - x1) * (y2 - y1):
            kept.append([(cx1 - left) / scale, (cy1 - top) / scale, (cx2 - left) / scale, (cy2 - top) / scale])
            kept_labels.append(label)
    if kept or not boxes:
        image = image.resize((width, height), Image.Resampling.BILINEAR, box=(left, top, right, bottom))
        boxes, labels = kept, kept_labels
    if rng.random() < .5:
        image = ImageOps.mirror(image)
        boxes = [[width - x2, y1, width - x1, y2] for x1, y1, x2, y2 in boxes]
    for enhancer in (ImageEnhance.Brightness, ImageEnhance.Contrast, ImageEnhance.Color):
        image = enhancer(image).enhance(rng.uniform(.7, 1.3))
    return image, boxes, labels


def load_rows(manifest: Path, split: str) -> list:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    rows = []
    for item in data["images"]:
        if item["split"] != split:
            continue
        boxes, labels = [], []
        for line in (manifest.parent / item["label"]).read_text(encoding="utf-8").splitlines():
            cid, x, y, w, h = line.split()
            width, height = item["width"], item["height"]
            boxes.append([(float(x) - float(w) / 2) * width, (float(y) - float(h) / 2) * height,
                          (float(x) + float(w) / 2) * width, (float(y) + float(h) / 2) * height])
            labels.append(int(cid))
        rows.append({"path": manifest.parent / item["image"], "boxes": boxes, "labels": labels})
    return rows


def dataset_digest(manifest: Path) -> str:
    """The manifest with every image and label it names, so an edited label stops a resume."""
    digest = hashlib.sha256(manifest.read_bytes())
    for item in json.loads(manifest.read_text(encoding="utf-8"))["images"]:
        for name in ("image", "label"):
            digest.update(file_hash(str(manifest.parent / item[name])).encode())
    return digest.hexdigest()


def refuse_benchmark_photos(manifest: Path, benchmark: Path, allow_unchecked: bool = False) -> str:
    """The public evaluation photos must never be trained or tuned on."""
    if not benchmark.is_file():
        if not allow_unchecked:
            raise FileNotFoundError(f"benchmark manifest not found: {benchmark}. Point --benchmark-manifest at it, "
                                    "or pass --allow-unchecked-benchmark on a machine that never had those photos")
        return "benchmark manifest not available; overlap not checked"
    from PIL import Image
    frozen = json.loads(benchmark.read_text(encoding="utf-8"))["images"]
    known = {r.get(k) for r in frozen for k in ("sha256", "pixel_sha256")} - {None}
    for item in json.loads(manifest.read_text(encoding="utf-8"))["images"]:
        path = manifest.parent / item["image"]
        with Image.open(path) as image:
            pixels = hashlib.sha256(image.convert("RGB").tobytes()).hexdigest()
        if file_hash(str(path)) in known or pixels in known:
            raise ValueError(f"{path.name} is a benchmark photo; training on it is not allowed")
    return "no overlap with benchmark photos"


def freeze(model, level: str) -> list:
    frozen = {"none": [], "backbone": [model.model.backbone],
              "backbone-encoder": [model.model.backbone, model.model.encoder, model.model.encoder_input_proj]}[level]
    for module in frozen:
        module.requires_grad_(False)
    return frozen


def encode(processor, images: list, targets: list, device: str):
    import torch
    batch = processor(images=images, return_tensors="pt")["pixel_values"].to(device)
    labels = []
    for image, (boxes, classes) in zip(images, targets):
        width, height = image.size
        coords = [[(x1 + x2) / 2 / width, (y1 + y2) / 2 / height, (x2 - x1) / width, (y2 - y1) / height]
                  for x1, y1, x2, y2 in boxes]
        labels.append({"class_labels": torch.tensor(classes, dtype=torch.long, device=device),
                       "boxes": torch.tensor(coords, dtype=torch.float32, device=device).reshape(-1, 4)})
    return batch, labels


def validation_map(model, processor, rows: list, classes: dict, device: str) -> float:
    import torch
    from PIL import Image
    model.eval()
    frames = []
    for index, row in enumerate(rows):
        with Image.open(row["path"]) as source:
            image = source.convert("RGB")
        with torch.inference_mode():
            output = model(pixel_values=processor(images=image, return_tensors="pt")["pixel_values"].to(device))
        found = processor.post_process_object_detection(output, threshold=.001,
                                                        target_sizes=[(image.height, image.width)])[0]
        proposals = [{"class_id": int(c), "bbox": b, "confidence": float(s)} for b, c, s in
                     zip(found["boxes"].cpu().tolist(), found["labels"].cpu().tolist(), found["scores"].cpu().tolist())]
        truth = [{"class_id": c, "bbox": b} for b, c in zip(row["boxes"], row["labels"])]
        frames.append((index, truth, proposals))
    stats, _ = detection_stats(frames, classes, {cid: .5 for cid in classes})
    score = detection_summary([stats], classes)["mAP50_95"]
    if score is None:
        raise ValueError("Validation split has no labelled objects")
    return score


def atomic(path: Path, write) -> None:
    temporary = path.with_name(path.name + ".tmp")
    write(temporary)
    os.replace(temporary, path)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="dataset manifest JSON")
    parser.add_argument("--checkpoint", type=Path, required=True, help="local RT-DETRv2 or D-FINE folder")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=20)
    parser.add_argument("--batch", type=int, default=2)
    parser.add_argument("--accumulation", type=int, default=4)
    parser.add_argument("--image-size", type=int, default=640)
    parser.add_argument("--freeze", choices=["none", "backbone", "backbone-encoder"], default="backbone")
    parser.add_argument("--backbone-lr", type=float, default=1e-5)
    parser.add_argument("--head-lr", type=float, default=1e-4)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--no-augment", action="store_true")
    parser.add_argument("--no-amp", action="store_true")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--minimum-examples", type=int, default=20)
    parser.add_argument("--benchmark-manifest", type=Path, default=BENCHMARK)
    parser.add_argument("--allow-unchecked-benchmark", action="store_true")
    parser.add_argument("--resume", action="store_true", help="continue from OUTPUT/last.pt with identical settings")
    args = parser.parse_args(argv)
    if min(args.epochs, args.batch, args.accumulation, args.image_size) < 1:
        parser.error("epochs, batch, accumulation and image-size must be positive")
    return args


def main(argv=None) -> int:
    args = parse(argv)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["USE_HUB_KERNELS"] = "NO"  # no Hub code: offline eval() after train() would fail without this
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    audit = validate_dataset(str(args.data), args.minimum_examples)
    if not audit["valid"]:
        raise ValueError("Dataset is not ready: " + "; ".join(audit["errors"][:5]))
    guard = refuse_benchmark_photos(args.data, args.benchmark_manifest, args.allow_unchecked_benchmark)
    last = args.output / "last.pt"
    if args.resume and not last.is_file():
        raise FileNotFoundError(f"Nothing to resume: {last}")
    if not args.resume and args.output.exists():
        raise FileExistsError(f"Output exists: {args.output}; use --resume or a new directory")
    data = json.loads(args.data.read_text(encoding="utf-8"))
    classes = {int(k): v for k, v in data["classes"].items()}
    if sorted(classes) != list(range(len(classes))):
        raise ValueError("Training class IDs must be 0..n-1")
    # Everything that changes the result, except how long to train.
    settings = {key: getattr(args, key) for key in ("batch", "accumulation", "image_size", "freeze", "backbone_lr",
                                                    "head_lr", "weight_decay", "seed", "device")}
    settings.update(augment=not args.no_augment, amp=not args.no_amp and args.device.startswith("cuda"),
                    data_sha256=dataset_digest(args.data),
                    checkpoint_sha256=file_hash(str(args.checkpoint / "model.safetensors")))

    import torch
    from PIL import Image
    from transformers import AutoModelForObjectDetection
    from coffee_ops.detector import rtdetr_image_processor_class
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    torch.use_deterministic_algorithms(True, warn_only=True)
    processor = rtdetr_image_processor_class().from_pretrained(args.checkpoint, local_files_only=True)
    processor.size = {"height": args.image_size, "width": args.image_size}
    model = AutoModelForObjectDetection.from_pretrained(
        args.checkpoint, local_files_only=True, use_safetensors=True, ignore_mismatched_sizes=True,
        id2label=classes, label2id={name: cid for cid, name in classes.items()})
    if model.config.model_type not in {"rt_detr_v2", "d_fine"}:
        raise ValueError("Expected an RT-DETRv2 or D-FINE checkpoint")
    model.to(args.device)
    frozen = freeze(model, args.freeze)
    backbone = [p for n, p in model.named_parameters() if p.requires_grad and n.startswith("model.backbone.")]
    head = [p for n, p in model.named_parameters() if p.requires_grad and not n.startswith("model.backbone.")]
    groups = [{"params": head, "lr": args.head_lr}]
    if backbone:
        groups.append({"params": backbone, "lr": args.backbone_lr})
    optimizer = torch.optim.AdamW(groups, weight_decay=args.weight_decay)
    scaler = torch.amp.GradScaler("cuda", enabled=settings["amp"])
    train_rows, val_rows = load_rows(args.data, "train"), load_rows(args.data, "val")
    state = {"epoch": 0, "best": None, "history": []}
    if args.resume:
        saved = torch.load(last, map_location="cpu", weights_only=True)
        if saved["settings"] != settings:
            changed = sorted(k for k in settings if saved["settings"].get(k) != settings[k])
            raise ValueError(f"Resume needs identical settings; changed: {changed}")
        model.load_state_dict(saved["model"])
        optimizer.load_state_dict(saved["optimizer"])
        scaler.load_state_dict(saved["scaler"])
        torch.set_rng_state(saved["rng"])
        if saved["cuda_rng"] is not None:
            torch.cuda.set_rng_state(saved["cuda_rng"], args.device)
        state = saved["state"]
    args.output.mkdir(parents=True, exist_ok=True)

    for epoch in range(state["epoch"], args.epochs):
        model.train()
        for module in frozen:
            module.eval()  # no statistics or dropout changes in frozen layers
        order = list(range(len(train_rows)))
        random.Random(f"{args.seed}-{epoch}").shuffle(order)
        batches = [order[i:i + args.batch] for i in range(0, len(order), args.batch)]
        losses = []
        optimizer.zero_grad(set_to_none=True)
        for step, indices in enumerate(batches):
            images, targets = [], []
            for index in indices:
                row = train_rows[index]
                with Image.open(row["path"]) as source:
                    image = source.convert("RGB")
                boxes, labels = row["boxes"], row["labels"]
                if not args.no_augment:
                    image, boxes, labels = augment(image, boxes, labels, random.Random(f"{args.seed}-{epoch}-{index}"))
                images.append(image)
                targets.append((boxes, labels))
            pixels, labels = encode(processor, images, targets, args.device)
            window = min(args.accumulation, len(batches) - step // args.accumulation * args.accumulation)
            with torch.autocast("cuda", dtype=torch.float16, enabled=settings["amp"]):
                loss = model(pixel_values=pixels, labels=labels).loss
            if not torch.isfinite(loss):
                raise RuntimeError("Nonfinite training loss; lower the learning rate or use --no-amp")
            scaler.scale(loss / window).backward()
            losses.append(float(loss.detach()))
            if (step + 1) % args.accumulation == 0 or step + 1 == len(batches):
                scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_([p for g in groups for p in g["params"]], .1)
                scaler.step(optimizer)
                scaler.update()
                optimizer.zero_grad(set_to_none=True)
        score = validation_map(model, processor, val_rows, classes, args.device)
        state["epoch"] = epoch + 1
        state["history"].append({"epoch": epoch + 1, "train_loss": sum(losses) / len(losses), "val_mAP50_95": score})
        if state["best"] is None or score > state["best"]:
            state["best"] = score
            model.save_pretrained(args.output / "best", safe_serialization=True)
            processor.save_pretrained(args.output / "best")
        checkpoint = {"settings": settings, "state": state, "model": model.state_dict(),
                      "optimizer": optimizer.state_dict(), "scaler": scaler.state_dict(), "rng": torch.get_rng_state(),
                      "cuda_rng": torch.cuda.get_rng_state(args.device) if args.device.startswith("cuda") else None}
        atomic(last, lambda path: torch.save(checkpoint, path))
        manifest = {"timestamp": now(), "settings": settings,
                    "learning_rates": {"backbone": args.backbone_lr if backbone else None, "head": args.head_lr},
                    "data": str(args.data.resolve()), "data_synthetic": audit["synthetic"],
                    "generalization_scope": audit["generalization_scope"], "dataset_warnings": audit["warnings"],
                    "classes": classes, "train_images": len(train_rows), "val_images": len(val_rows),
                    "test_split_used": False, "benchmark_guard": guard,
                    "versions": {n: importlib.metadata.version(n) for n in ("torch", "torchvision", "transformers")},
                    "gpu": torch.cuda.get_device_name(args.device) if args.device.startswith("cuda") else None,
                    "gpu_peak_allocated_mib": torch.cuda.max_memory_allocated(args.device) / 2 ** 20
                    if args.device.startswith("cuda") else None,
                    "best_val_mAP50_95": state["best"], "history": state["history"], "promotion_eligible": False}
        atomic(args.output / "run.json", lambda path: path.write_text(json.dumps(manifest, indent=2) + "\n",
                                                                       encoding="utf-8"))
        print(json.dumps(state["history"][-1]), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
