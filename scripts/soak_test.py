"""Loop a video at camera speed through the live runtime and record resource behaviour.

Frames are offered at a fixed rate and only the newest one is kept, as a camera
would. Measures speed, latency, drops, memory and disk growth; not accuracy.
"""
import argparse
from array import array
import json
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def percentile(values: list, q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q / 100 * (len(ordered) - 1)))]


def trend(samples: list, warmup_minutes: int = 15) -> dict:
    """samples: (minute, bytes). Least-squares slope after the warm-up, in MB per hour."""
    kept = [(m, v / 1e6) for m, v in samples if m > warmup_minutes and v is not None]
    result = {"warmup_minutes": warmup_minutes, "minutes_used": len(kept), "mb_per_hour": None,
              "first_mb": round(kept[0][1]) if kept else None, "last_mb": round(kept[-1][1]) if kept else None}
    if len(kept) >= 2:
        mean_m = sum(m for m, _ in kept) / len(kept)
        mean_v = sum(v for _, v in kept) / len(kept)
        spread = sum((m - mean_m) ** 2 for m, _ in kept)
        result["mb_per_hour"] = 60 * sum((m - mean_m) * (v - mean_v) for m, v in kept) / spread
    return result


class PacedLoop:
    """Stands in for the live decoder: a thread offers frames at `fps`, looping the file."""

    def __init__(self, source: str, fps: float, duration: float, on_minute):
        self.source, self.fps, self.duration, self.on_minute = source, fps, duration, on_minute
        self.dropped = type("Dropped", (), {"value": 0})()
        self.offered = 0
        self.latencies = array("d")  # 8 bytes a frame, so the harness barely shows in the memory trend
        self.latest: tuple | None = None
        self.ready = threading.Condition()
        self.stop = False
        self.failure: str | None = None
        self.thread = threading.Thread(target=self._produce, daemon=True)

    def _produce(self) -> None:
        import cv2
        capture = cv2.VideoCapture(self.source)
        started = due = time.monotonic()
        try:
            while not self.stop and time.monotonic() - started < self.duration:
                ok, frame = capture.read()
                if not ok:
                    capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ok, frame = capture.read()
                    if not ok:
                        self.failure = "Cannot decode the looped video"
                        break
                due += 1 / self.fps
                time.sleep(max(0, due - time.monotonic()))
                with self.ready:
                    if self.latest is not None:
                        self.dropped.value += 1
                    self.latest = (self.offered, time.monotonic(), frame)
                    self.offered += 1
                    self.ready.notify()
        finally:
            capture.release()
            with self.ready:
                self.stop = True
                self.ready.notify()

    def __iter__(self):
        self.thread.start()
        minute = time.monotonic()
        while True:
            with self.ready:
                while self.latest is None and not self.stop:
                    self.ready.wait(1)
                if self.latest is None:
                    break
                index, captured, frame = self.latest
                self.latest = None
            yield index, captured, frame
            done = time.monotonic()  # the generator resumes once the frame is fully processed
            self.latencies.append((done - captured) * 1000)
            if done - minute >= 60:
                self.on_minute()
                minute = done
        if self.failure:
            raise OSError(self.failure)

    def close(self) -> None:
        self.stop = True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--camera", default="video")
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--fps", type=float, default=15)
    parser.add_argument("--minutes", type=float, default=60)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    import psutil
    from coffee_ops.config import Config
    from coffee_ops.detector import YOLODetector
    from coffee_ops.resources import ResourceMonitor
    from coffee_ops.runtime import replay
    from coffee_ops.storage import SQLiteStore

    args.output.mkdir(parents=True, exist_ok=False)
    config = Config.load(args.config)
    database = args.output / "soak.sqlite3"
    smi = ResourceMonitor()
    samples: list = []
    state: dict = {"reader": None, "monitor": None, "frames": 0}
    started = time.monotonic()

    def size() -> int:
        return sum(p.stat().st_size for p in args.output.glob("soak.sqlite3*"))

    def on_minute() -> None:
        reader, monitor = state["reader"], state["monitor"]
        window = reader.latencies[state["frames"]:]
        state["frames"] = len(reader.latencies)
        resources = monitor.stop()
        state["monitor"] = ResourceMonitor()
        state["monitor"].start()
        battery = psutil.sensors_battery()
        samples.append({"minute": len(samples) + 1, "processed": len(window), "offered_total": reader.offered,
                        "dropped_total": reader.dropped.value, "fps": len(window) / 60,
                        "latency_ms_p50": percentile(window, 50), "latency_ms_p95": percentile(window, 95),
                        "rss_bytes": resources["sampled_process_tree_peak_rss_bytes"],
                        "private_bytes": resources["sampled_private_bytes_median"],
                        "gpu_memory_used_mib": resources["gpu_device_peak_memory_used_mib"],
                        "gpu_utilization_percent": resources["gpu_device_peak_utilization_percent"],
                        "database_bytes": size(), "power_plugged": None if battery is None else battery.power_plugged})
        (args.output / "minutes.json").write_text(json.dumps(samples, indent=2), encoding="utf-8")
        print(json.dumps(samples[-1]), flush=True)

    def reader_factory(source, live=False):
        state["reader"] = PacedLoop(str(source), args.fps, args.minutes * 60, on_minute)
        return state["reader"]

    idle = ResourceMonitor()
    idle.start()
    time.sleep(3)
    gpu_idle = idle.stop()["gpu_device_peak_memory_used_mib"]
    store = SQLiteStore(database)
    try:
        detector = YOLODetector(config, args.camera)
        state["monitor"] = smi
        smi.start()
        with patch("coffee_ops.runtime.VideoInput", reader_factory):
            health = replay(config, store, detector, str(args.video), args.camera, "soak", None,
                            dict(detector.metadata), live=True)
        tracks = [len(r["tracks"]) for r in store.records("observations", limit=10000)]
        reliable = health["reliable_frames"]
    finally:
        store.close()
        state["monitor"].stop()
    reader = state["reader"]
    elapsed = time.monotonic() - started
    processed = len(reader.latencies)
    database_bytes = size()
    result = {
        "minutes": elapsed / 60, "offered_fps": args.fps, "offered": reader.offered, "processed": processed,
        "dropped": reader.dropped.value, "end_to_end_fps": processed / (args.minutes * 60),
        "latency_ms": {"p50": percentile(reader.latencies, 50), "p95": percentile(reader.latencies, 95),
                       "max": max(reader.latencies, default=None)},
        "latency_scope": "frame offered to stored: queue wait, detector, tracker, events and SQLite; no camera or network",
        "reliable_frames": reliable, "mean_tracks_first_10000_frames": sum(tracks) / len(tracks) if tracks else 0,
        "rss_bytes_first_minute": samples[0]["rss_bytes"] if samples else None,
        "rss_bytes_last_minute": samples[-1]["rss_bytes"] if samples else None,
        "rss_bytes_peak": max((s["rss_bytes"] for s in samples), default=None),
        "private_memory_trend": {role: trend([(s["minute"], s["private_bytes"][role]) for s in samples])
                                 for role in ("parent", "children")},
        "gpu_memory_mib_idle": gpu_idle, "gpu_memory_mib_peak": max((s["gpu_memory_used_mib"] or 0 for s in samples), default=None),
        "database_bytes": database_bytes, "bytes_per_processed_frame": database_bytes / processed if processed else None,
        "projected_gib_per_12h": database_bytes / elapsed * 12 * 3600 / 2 ** 30,
        "health": health["status"], "scope": "resource behaviour on a looped synthetic clip; not cafe accuracy",
    }
    (args.output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
