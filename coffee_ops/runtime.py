"""Camera ownership, worker lifetime, deadlines and runtime health."""
from __future__ import annotations

import sqlite3
import time
import hashlib

import cv2

from .config import Config
from .detector import Detector
from .pipeline import Pipeline
from .schema import file_hash, now
from .storage import SQLiteStore
from .video_input import VideoInput


def replay(config: Config, store: SQLiteStore, detector: Detector, source: str | int,
           camera_id: str, run_id: str, start: str | None, model_metadata: dict,
           live: bool = False, max_frames: int | None = None, reconnect_attempts: int = 10,
           skip_corrupt: bool = False) -> dict:
    """Replay is lossless at the sampling interval; live input drops stale frames.

    Live capture ignores `start`: time comes from the clock at the first frame. A lost
    camera is reopened up to `reconnect_attempts` times in a row and the gap is recorded.
    A damaged recording is refused unless `skip_corrupt`, which records each gap.
    Live mode has not been validated on a real camera.
    """
    reader = None
    pipeline: Pipeline | None = None
    try:
        # Camera URLs can contain passwords; retain a stable identity, never the URL.
        identity = "live:"+hashlib.sha256(str(source).encode()).hexdigest() if live else file_hash(str(source))
        ttl = max(60, config.data["model"]["inference_timeout_seconds"]+30)
        with store.camera_lease(camera_id, run_id, ttl) as owner:

            def begin(capture_start: str) -> Pipeline:
                created = Pipeline(config, store, camera_id, run_id, capture_start, identity, model_metadata)
                created.live = live
                created.health("running")
                return created

            if not live:
                if start is None:
                    raise ValueError("Recorded video needs a capture start time")
                pipeline = begin(start)
            component = "camera"
            heartbeat = time.monotonic()
            origin = 0.0
            failures = next_index = dropped_before = 0
            lost: str | None = None
            try:
                while True:
                    try:
                        component = "camera"
                        reader = (VideoInput(source, live=live, skip_corrupt=True) if skip_corrupt
                                  else VideoInput(source, live=live))
                        for index, offset, image in reader:
                            component = "camera"
                            store.renew_lease(camera_id, owner, ttl)
                            if live:
                                # The decoder reports the machine's monotonic clock in live mode.
                                if pipeline is None:
                                    component = "pipeline"  # a refused run ID is not a lost camera
                                    origin, pipeline = offset, begin(now())
                                    component = "camera"
                                    heartbeat = time.monotonic()
                                offset -= origin
                                index += next_index
                                if lost is not None:
                                    pipeline.record_gap(offset, lost)
                                    lost, heartbeat = None, float("-inf")
                                failures, last_index = 0, index
                            assert pipeline is not None
                            while skip_corrupt and reader.gaps:  # before sampling: the gap may fall between samples
                                pipeline.record_gap(*reader.gaps.pop(0))
                            if index % config.camera(camera_id)["sample_every"]:
                                continue
                            started = time.perf_counter()
                            component = "detector"
                            detections = detector.detect(image, index)
                            detector_ms = (time.perf_counter()-started)*1000
                            component = "pipeline"
                            pipeline.process(index, offset, detections, image=image)
                            pipeline.stage_latencies["detection"].append(detector_ms)
                            pipeline.latencies[-1] = (time.perf_counter()-started)*1000
                            if pipeline.frames == 1 or time.monotonic()-heartbeat >= 5:
                                pipeline.health("running", dropped=dropped_before+reader.dropped.value)
                                heartbeat = time.monotonic()
                            if max_frames and pipeline.frames >= max_frames:
                                break
                            component = "camera"
                        while skip_corrupt and pipeline is not None and reader.gaps:  # damage with no frame after it
                            pipeline.record_gap(*reader.gaps.pop(0))
                        break
                    except (ValueError, OSError) as exc:
                        if not (live and component == "camera" and failures < reconnect_attempts):
                            raise
                        failures += 1
                        lost = lost or f"{type(exc).__name__}: {exc}"
                        if reader is not None:
                            dropped_before += reader.dropped.value
                            reader.close()
                            reader = None
                        if pipeline is not None:
                            next_index = last_index+1
                            pipeline.health("reconnecting", f"{type(exc).__name__}: {exc}", dropped_before, "camera")
                        store.renew_lease(camera_id, owner, ttl)
                        time.sleep(min(30, 2**(failures-1)))
            except KeyboardInterrupt:
                if pipeline is None:
                    raise
                return pipeline.health("stopped", "Interrupted by operator",
                                       dropped_before+(reader.dropped.value if reader else 0))
            except (ValueError, OSError, RuntimeError, EOFError, sqlite3.Error, cv2.error) as exc:
                if isinstance(exc, sqlite3.Error):
                    component = "storage"
                # If storage itself is unavailable, preserve the original failure.
                try:
                    if pipeline is not None:
                        pipeline.health("error", str(exc), dropped_before+(reader.dropped.value if reader else 0), component)
                except sqlite3.Error:
                    import logging
                    logging.getLogger("coffee_ops").exception("Cannot persist pipeline failure health")
                raise
            assert pipeline is not None and reader is not None
            return pipeline.health("completed", dropped=dropped_before+reader.dropped.value)
    finally:
        if reader is not None:
            reader.close()
        detector.close()
