"""Pooled evaluation of many labelled sessions, resampled by session for uncertainty.

Detection is scored on raw proposals where a session supplies them, tracking and
events on the pipeline's own output. A value that could not be measured is null.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import html
import json
from pathlib import Path

import cv2
import numpy as np

from .config import Config
from .evaluation import match
from .event_evaluation import evaluate_events
from .schema import file_hash, now
from .tracker import iou
from .tracking_metrics import combine, sequence_stats

IOUS = [round(0.5 + 0.05 * i, 2) for i in range(10)]
SIZES = (("small", 32 ** 2), ("medium", 96 ** 2), ("large", float("inf")))  # source-image pixels
MISSES = ("no_candidate", "rejected_by_threshold", "poorly_localized")
INTERVAL_METRICS = {"precision", "recall", "f1", "AP50", "AP50_95", "HOTA", "DetA", "AssA", "IDF1", "event_precision",
                    "event_recall", "event_f1", "false_events_per_hour", "missed_events_per_hour", "mean_signed_bias",
                    "mean_absolute_error", "unknown_frame_rate", "unknown_table_rate", "coverage"}
GALLERY_PER_CATEGORY = 40


def _ratio(a: float, b: float) -> float | None:
    return a / b if b else None


def _area(box: list) -> float:
    return (box[2] - box[0]) * (box[3] - box[1])


def _ranked(truth: list, proposals: list, threshold: float) -> list[tuple[float, bool]]:
    """Score-ordered greedy matching inside one frame, as for average precision."""
    used: set[int] = set()
    result = []
    for item in sorted(proposals, key=lambda d: d["confidence"], reverse=True):
        best = max(((iou(tuple(item["bbox"]), tuple(g["bbox"])), i) for i, g in enumerate(truth) if i not in used),
                   default=(0.0, -1))
        correct = best[0] >= threshold
        if correct:
            used.add(best[1])
        result.append((item["confidence"], correct))
    return result


def detection_stats(frames: list, classes: dict[int, str], thresholds: dict[int, float]) -> tuple[dict, list]:
    """frames: (frame_id, truth boxes, proposals). Returns additive per-class counts and the errors."""
    stats: dict = {cid: {"ranked": {t: [] for t in IOUS}, "total": 0, "tp": 0, "fp": 0,
                         "misses": Counter(), "sizes": {name: [0, 0] for name, _ in SIZES}} for cid in classes}
    errors = []
    for frame_id, truth, proposals in frames:
        for cid in classes:
            item = stats[cid]
            gt = [d for d in truth if d["class_id"] == cid]
            found = [d for d in proposals if d["class_id"] == cid]
            accepted = [d for d in found if d["confidence"] >= thresholds[cid]]
            item["total"] += len(gt)
            for threshold in IOUS:
                item["ranked"][threshold] += _ranked(gt, found, threshold)
            pairs = match(gt, accepted)
            matched_truth, matched_accepted = {i for i, _ in pairs}, {j for _, j in pairs}
            item["tp"] += len(pairs)
            item["fp"] += len(accepted) - len(pairs)
            for i, g in enumerate(gt):
                size = next(name for name, limit in SIZES if _area(g["bbox"]) < limit)
                item["sizes"][size][0] += i in matched_truth
                item["sizes"][size][1] += 1
                if i in matched_truth:
                    continue
                overlaps = [(iou(tuple(g["bbox"]), tuple(d["bbox"])), d["confidence"]) for d in found]
                if any(o >= .5 and score < thresholds[cid] for o, score in overlaps):
                    category = "rejected_by_threshold"
                elif any(.1 <= o < .5 for o, _ in overlaps):
                    category = "poorly_localized"
                else:
                    category = "no_candidate"
                item["misses"][category] += 1
                errors.append({"frame": frame_id, "class": classes[cid], "category": category, "bbox": g["bbox"]})
            errors += [{"frame": frame_id, "class": classes[cid], "category": "false_positive", "bbox": d["bbox"],
                        "confidence": d["confidence"]} for j, d in enumerate(accepted) if j not in matched_accepted]
    return stats, errors


def _curve(ranked: list, total: int) -> tuple[float | None, np.ndarray, np.ndarray]:
    """101-point AP with the precision-recall points it was computed from."""
    if not total:
        return None, np.empty(0), np.empty(0)
    if not ranked:
        return 0.0, np.empty(0), np.empty(0)
    correct = np.array([ok for _, ok in sorted(ranked, key=lambda r: r[0], reverse=True)], dtype=float)
    hits = np.cumsum(correct)
    recall, precision = hits / total, hits / np.arange(1, len(hits) + 1)
    envelope = np.maximum.accumulate(precision[::-1])[::-1]
    index = np.searchsorted(recall, np.linspace(0, 1, 101), side="left")
    return float(np.where(index < len(envelope), envelope[np.minimum(index, len(envelope) - 1)], 0).mean()), recall, precision


def detection_summary(parts: list[dict], classes: dict[int, str]) -> dict:
    per_class = {}
    totals: Counter = Counter()
    for cid, name in classes.items():
        rows = [p[cid] for p in parts]
        tp, fp, total = (sum(r[k] for r in rows) for k in ("tp", "fp", "total"))
        aps = [_curve([x for r in rows for x in r["ranked"][t]], total)[0] for t in IOUS]
        sizes = {}
        for size, _ in SIZES:
            found, count = (sum(r["sizes"][size][i] for r in rows) for i in (0, 1))
            sizes[size] = {"found": found, "total": count, "recall": _ratio(found, count)}
        per_class[name] = {"tp": tp, "fp": fp, "fn": total - tp, "precision": _ratio(tp, tp + fp),
                           "recall": _ratio(tp, total), "f1": _ratio(2 * tp, 2 * tp + fp + total - tp),
                           "AP50": aps[0], "AP50_95": None if aps[0] is None else float(np.mean([a for a in aps if a is not None])),
                           "misses": {m: sum(r["misses"][m] for r in rows) for m in MISSES}, "recall_by_size": sizes}
        totals.update(tp=tp, fp=fp, fn=total - tp)
    tp, fp, fn = totals["tp"], totals["fp"], totals["fn"]
    ap50 = [c["AP50"] for c in per_class.values() if c["AP50"] is not None]
    ap = [c["AP50_95"] for c in per_class.values() if c["AP50_95"] is not None]
    return {"precision": _ratio(tp, tp + fp), "recall": _ratio(tp, tp + fn), "f1": _ratio(2 * tp, 2 * tp + fp + fn),
            "mAP50": float(np.mean(ap50)) if ap50 else None, "mAP50_95": float(np.mean(ap)) if ap else None,
            "per_class": per_class}


def curves(parts: list[dict], classes: dict[int, str], points: int = 200) -> dict:
    result = {}
    for cid, name in classes.items():
        rows = [p[cid] for p in parts]
        _, recall, precision = _curve([x for r in rows for x in r["ranked"][.5]], sum(r["total"] for r in rows))
        keep = np.unique(np.linspace(0, len(recall) - 1, min(points, len(recall))).astype(int)) if len(recall) else []
        result[name] = [{"recall": float(recall[i]), "precision": float(precision[i])} for i in keep]
    return result


def pooled(sessions: list[dict], classes: dict[int, str], kinds: list | None = None,
           ranked: bool | None = None) -> dict:
    """kinds and ranked are fixed for the whole set, so resamples stay comparable."""
    tracking = {name: combine([s["tracking"][name] for s in sessions])
                for name in classes.values() if all(name in s["tracking"] for s in sessions)}
    events: dict = {}
    counts: dict = {}
    labelled = [s for s in sessions if s["events"] is not None]
    if labelled:
        hours = (sum(s["events"]["exposure"] for s in labelled) / 3600
                 if all(s["events"]["exposure"] for s in labelled) else None)
        if kinds is None:
            kinds = _event_kinds(labelled)
        for kind in ["all", *kinds]:
            rows = [s["events"]["kinds"].get(kind, Counter()) if kind != "all" else
                    sum(s["events"]["kinds"].values(), Counter()) for s in labelled]
            tp, fp, fn = (sum(r[k] for r in rows) for k in ("tp", "fp", "fn"))
            events[kind] = {"tp": tp, "fp": fp, "fn": fn, "event_precision": _ratio(tp, tp + fp),
                            "event_recall": _ratio(tp, tp + fn), "event_f1": _ratio(2 * tp, 2 * tp + fp + fn),
                            "false_events_per_hour": fp / hours if hours else None,
                            "missed_events_per_hour": fn / hours if hours else None}
            errors = [r["fp"] - r["fn"] for r in rows]  # predicted minus true count, per session
            counts[kind] = {"signed_bias": sum(errors), "absolute_error": sum(map(abs, errors)),
                            "mean_signed_bias": float(np.mean(errors)),
                            "mean_absolute_error": float(np.mean(np.abs(errors)))}
    cover: Counter[str] = Counter()
    for s in sessions:
        cover.update(s["coverage"])
    detection = detection_summary([s["detection"] for s in sessions], classes)
    if not (_ranked_scores(sessions) if ranked is None else ranked):
        # Thresholded tracker output is not a ranking of proposals.
        detection["mAP50"] = detection["mAP50_95"] = None
        for item in detection["per_class"].values():
            item["AP50"] = item["AP50_95"] = None
    return {"detection": detection,
            "tracking": {"per_class": tracking}, "events": events, "counts": counts,
            "coverage": {"coverage": _ratio(cover["scored_seconds"], cover["duration_seconds"]),
                         "scored_seconds": cover["scored_seconds"], "duration_seconds": cover["duration_seconds"],
                         "unknown_frame_rate": _ratio(cover["unreliable_frames"], cover["flagged_frames"]),
                         "unknown_table_rate": _ratio(cover["unknown_tables"], cover["table_frames"])}}


def _event_kinds(sessions: list[dict]) -> list:
    return sorted({k for s in sessions if s["events"] is not None for k in s["events"]["kinds"]})


def _ranked_scores(sessions: list[dict]) -> bool:
    return all(s["proposals_supplied"] for s in sessions)


def _leaves(value: dict, prefix: str = ""):
    for name, item in value.items():
        if isinstance(item, dict):
            yield from _leaves(item, f"{prefix}{name}.")
        elif name in INTERVAL_METRICS and item is not None:
            yield prefix + name, item


def bootstrap(sessions: list[dict], classes: dict[int, str], iterations: int, seed: int) -> dict | None:
    """Percentile intervals from resampling whole sessions; frames are never resampled."""
    if len(sessions) < 2:
        return None
    rng = np.random.default_rng(seed)
    samples: defaultdict[str, list] = defaultdict(list)
    for _ in range(iterations):
        chosen = [sessions[i] for i in rng.integers(0, len(sessions), len(sessions))]
        for name, value in _leaves(pooled(chosen, classes, _event_kinds(sessions), _ranked_scores(sessions))):
            samples[name].append(value)
    return {name: [float(np.percentile(v, 2.5)), float(np.percentile(v, 97.5))] for name, v in samples.items()}


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _session(entry: dict, root: Path, classes: dict[int, str], thresholds: dict[int, float]) -> tuple[dict, list]:
    truth, predictions = _load(root / entry["truth"]), _load(root / entry["predictions"])
    if truth.get("annotation_status", "reviewed") != "reviewed" or not truth.get("frames"):
        raise ValueError(f"Session {entry['session_id']}: truth must be reviewed and contain annotated frames")
    predicted = {f["frame"]: f for f in predictions["frames"]}
    raw = predicted
    if entry.get("detections"):
        raw = {f["frame"]: f for f in _load(root / entry["detections"])["frames"]}
    annotated = sorted(truth["frames"], key=lambda f: f["frame"])
    missing = [f["frame"] for f in annotated if f["frame"] not in predicted or f["frame"] not in raw]
    if missing or len({f["frame"] for f in annotated}) != len(annotated):
        raise ValueError(f"Session {entry['session_id']}: duplicate truth frame, or no prediction for {missing[:5]}")
    stats, errors = detection_stats([(f["frame"], f["detections"], raw[f["frame"]]["detections"]) for f in annotated],
                                    classes, thresholds)
    for error in errors:
        error.update(session_id=entry["session_id"])
    tracking = {}
    for cid, name in classes.items():
        rows = [([d for d in f["detections"] if d["class_id"] == cid],
                 [d for d in predicted[f["frame"]]["detections"] if d["class_id"] == cid]) for f in annotated]
        if all("track_id" in d for gt, pred in rows for d in gt + pred):
            tracking[name] = sequence_stats([([(d["track_id"], d["bbox"]) for d in gt],
                                              [(d["track_id"], d["bbox"]) for d in pred]) for gt, pred in rows])
    events = None
    exposure = duration = truth.get("duration_seconds")
    if "events" in truth:
        result = evaluate_events(truth, predictions)
        exposure = result["annotated_exposure_seconds"]
        events = {"exposure": exposure, "kinds": {kind: Counter({k: v[k] for k in ("tp", "fp", "fn")})
                                                  for kind, v in result["per_class"].items()}}
    flagged = [f["reliable"] for f in predictions["frames"] if "reliable" in f]
    tables = [t["status"] for f in predictions["frames"] for t in f.get("tables", [])]
    # Without reviewed events there is no scored interval to compare with the duration.
    coverage = {"scored_seconds": (exposure or 0) if events else 0, "duration_seconds": (duration or 0) if events else 0, "flagged_frames": len(flagged),
                "unreliable_frames": flagged.count(False), "table_frames": len(tables),
                "unknown_tables": tables.count("unknown")}
    return {"session_id": entry["session_id"], "detection": stats, "tracking": tracking, "events": events,
            "coverage": coverage, "proposals_supplied": bool(entry.get("detections")),
            "provenance": truth.get("provenance", {"kind": "unspecified_not_promotable"}),
            "seconds": {f["frame"]: f.get("seconds") for f in annotated}}, errors


def _gallery(output: Path, errors: list, entries: dict, root: Path) -> None:
    """Write errors.html: examples per category, with crops when the session names its video."""
    chosen: defaultdict[tuple, list] = defaultdict(list)
    for error in errors:
        group = chosen[(error["category"], error["class"])]
        if len(group) < GALLERY_PER_CATEGORY:
            group.append(error)
    wanted: defaultdict[str, defaultdict[int, list]] = defaultdict(lambda: defaultdict(list))
    for number, error in enumerate(x for group in chosen.values() for x in group):
        wanted[error["session_id"]][error["frame"]].append((number, error))
    (output / "errors").mkdir()
    for session_id, frames in wanted.items():
        if not entries[session_id].get("video"):
            continue
        capture = cv2.VideoCapture(str(root / entries[session_id]["video"]))
        try:
            for index in range(max(frames) + 1):
                ok, image = capture.read()
                if not ok:
                    raise ValueError(f"Session {session_id}: video ends before annotated frame {max(frames)}")
                for number, error in frames.get(index, []):
                    x1, y1, x2, y2 = map(int, error["bbox"])
                    marked = cv2.rectangle(image.copy(), (x1, y1), (x2, y2), (0, 0, 255), 2)
                    pad = max(40, x2 - x1, y2 - y1)
                    crop_name = f"errors/{number:05d}.jpg"
                    if not cv2.imwrite(str(output / crop_name), marked[max(0, y1 - pad):y2 + pad, max(0, x1 - pad):x2 + pad]):
                        raise OSError("Error crop write failed")
                    error["image"] = crop_name
        finally:
            capture.release()
    parts = ["<!DOCTYPE html><meta charset='utf-8'><title>Detection errors</title><h1>Detection errors</h1>"]
    for (category, name), group in sorted(chosen.items()):
        total = sum(e["category"] == category and e["class"] == name for e in errors)
        parts.append(f"<h2>{category}: {html.escape(name)} ({len(group)} of {total} shown)</h2>")
        for e in group:
            caption = html.escape(f"{e['session_id']} frame {e['frame']} box {[round(v) for v in e['bbox']]}")
            tag = f"<img src='{e['image']}' alt='{caption}'><br>" if "image" in e else ""
            parts.append(f"<figure style='display:inline-block'>{tag}<figcaption>{caption}</figcaption></figure>")
    (output / "errors.html").write_text("\n".join(parts), encoding="utf-8")


def evaluate_sessions(config: Config, manifest_path: str | Path, output: str | Path,
                      iterations: int = 1000, seed: int = 42) -> dict:
    manifest_path, output = Path(manifest_path).resolve(), Path(output)
    if output.exists():
        raise FileExistsError(f"Output directory already exists: {output}")
    manifest, root = _load(manifest_path), manifest_path.parent
    if manifest.get("schema_version") != 1 or not manifest.get("classes") or not manifest.get("sessions"):
        raise ValueError("Manifest needs schema_version 1, classes and sessions")
    classes = {int(k): v for k, v in manifest["classes"].items()}
    camera = manifest.get("camera_id", config.data["cameras"][0]["id"])
    given = manifest.get("thresholds", {})
    thresholds = {cid: given[str(cid)] if str(cid) in given else config.threshold(cid, camera) for cid in classes}
    entries = {}
    for entry in manifest["sessions"]:
        if not entry.get("session_id") or entry["session_id"] in entries:
            raise ValueError("Session IDs must be present and unique")
        entries[entry["session_id"]] = entry
    sessions, errors = [], []
    for entry in entries.values():
        item, found = _session(entry, root, classes, thresholds)
        sessions.append(item)
        errors += found
    for error in errors:
        error["seconds"] = next(s for s in sessions if s["session_id"] == error["session_id"])["seconds"][error["frame"]]
    report = {
        "timestamp": now(), "manifest_sha256": file_hash(str(manifest_path)), "classes": manifest["classes"],
        "thresholds": {classes[c]: t for c, t in thresholds.items()},
        "provenance": sorted({s["provenance"].get("kind", "unspecified_not_promotable") for s in sessions}),
        "pooled": pooled(sessions, classes),
        "precision_recall_curves": curves([s["detection"] for s in sessions], classes) if _ranked_scores(sessions) else {},
        "sessions": [{"session_id": s["session_id"], "proposals_supplied": s["proposals_supplied"],
                      **pooled([s], classes)} for s in sessions],
        "confidence_intervals": bootstrap(sessions, classes, iterations, seed),
        "bootstrap": {"unit": "session", "sessions": len(sessions), "iterations": iterations, "seed": seed,
                      "level": .95},
        "limitations": [
            "Within-camera results do not prove performance at another cafe.",
            "Intervals from few sessions are unstable and understate the real uncertainty.",
            "Without raw proposals (detections) a session cannot separate rejected from never proposed.",
            "rejected_by_threshold: a proposal with IoU>=0.5 scored too low. poorly_localized: only IoU 0.1-0.5."],
        "promotion_eligible": False}
    output.mkdir(parents=True)
    _gallery(output, errors, entries, root)
    with (output / "errors.jsonl").open("x", encoding="utf-8") as stream:
        stream.writelines(json.dumps(e) + "\n" for e in errors)
    with (output / "report.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
    return report
