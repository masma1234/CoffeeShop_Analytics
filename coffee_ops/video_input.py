"""Isolated decoding with a bounded queue, explicit EOF, and read deadlines."""
from __future__ import annotations

import importlib.util
import multiprocessing as mp
import math
import queue
import time
from typing import Any, Iterator


def _put_waiting(output: Any, item: tuple, stop: Any) -> None:
    while not stop.is_set():
        try:
            output.put(item, timeout=0.1)
            return
        except queue.Full:
            continue  # Lossless replay backpressure.


def _decode_recorded(source: str, output: Any, stop: Any, skip_corrupt: bool = False) -> None:
    """Recorded files with PyAV: real presentation timestamps, so variable frame rate is kept."""
    try:
        import av
        from .video_io import decode_frames
        with av.open(source, timeout=15) as container:
            if not container.streams.video:
                raise ValueError("Input contains no video stream")
            stream = container.streams.video[0]
            _put_waiting(output, ("metadata", {"fps": float(stream.average_rate or 0), "total_frames": stream.frames}), stop)
            count = 0
            for index, frame, offset, gap in decode_frames(container, stream, skip_corrupt):
                if stop.is_set():
                    return
                if gap:
                    _put_waiting(output, ("gap", (float(offset), gap)), stop)
                if frame is None:
                    continue
                count += 1
                _put_waiting(output, ("frame", (index, float(offset), frame.to_ndarray(format="bgr24"))), stop)
            _put_waiting(output, ("eof", count), stop)
    except Exception as exc:  # PyAV raises its own hierarchy; report all of it to the parent.
        _put_waiting(output, ("error", f"{type(exc).__name__}: {exc}"), stop)


def _decode(source: str | int, live: bool, output: Any, stop: Any, dropped: Any, skip_corrupt: bool = False) -> None:
    # Without PyAV (CPU-only profile) recorded files fall back to OpenCV, which
    # assumes a constant frame rate and rejects stream-copied trims.
    if not live and importlib.util.find_spec("av") is not None:
        _decode_recorded(str(source), output, stop, skip_corrupt)
        return
    import cv2
    capture = cv2.VideoCapture(source)
    try:
        if not capture.isOpened():
            output.put(("error", "Camera/video could not be opened"))
            return
        fps = capture.get(cv2.CAP_PROP_FPS)
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        if not live and (not math.isfinite(fps) or fps <= 0):
            output.put(("error", "Recorded video has invalid FPS"))
            return
        output.put(("metadata", {"fps": fps, "total_frames": total}))
        index = 0
        while not stop.is_set():
            ok, frame = capture.read()
            if not ok:
                if live or (total > 0 and index < total):
                    output.put(("error", f"Camera offline or corrupt video at frame {index}"))
                else:
                    output.put(("eof", index))
                return
            if frame is None or frame.size == 0:
                output.put(("error", f"Corrupt frame {index}"))
                return
            offset = time.monotonic() if live else index/fps  # live: absolute clock, rebased by the caller
            item = ("frame", (index, offset, frame))
            if live:
                try:
                    output.put_nowait(item)
                except queue.Full:
                    try:
                        output.get_nowait()
                        with dropped.get_lock():
                            dropped.value += 1
                    except queue.Empty:
                        pass  # Consumer won the race; no frame was silently lost.
                    try:
                        output.put_nowait(item)
                    except queue.Full:
                        with dropped.get_lock():
                            dropped.value += 1
            else:
                _put_waiting(output, item, stop)
            index += 1
    except (OSError, ValueError, cv2.error) as exc:
        output.put(("error", f"{type(exc).__name__}: {exc}"))
    finally:
        capture.release()


class VideoInput:
    def __init__(self, source: str | int, live: bool = False, timeout: float = 15, skip_corrupt: bool = False):
        if skip_corrupt and (live or importlib.util.find_spec("av") is None):
            raise ValueError("Skipping damaged packets needs a recorded file and PyAV")
        ctx = mp.get_context("spawn")
        self.queue = ctx.Queue(maxsize=2)
        self.stop = ctx.Event()
        self.dropped = ctx.Value("i", 0)
        self.timeout, self.live = timeout, live
        self.process = ctx.Process(target=_decode, args=(source, live, self.queue, self.stop, self.dropped, skip_corrupt), daemon=True)
        self.process.start()
        self.metadata: dict = {}
        self.gaps: list[tuple[float, str]] = []  # received and not yet taken by the consumer

    def __iter__(self) -> Iterator[tuple]:
        while True:
            try:
                kind, data = self.queue.get(timeout=self.timeout)
            except queue.Empty as exc:
                raise TimeoutError("Camera read deadline exceeded") from exc
            if kind == "error":
                raise OSError(data)
            if kind == "eof":
                if data == 0:
                    raise ValueError("Video contains no readable frames")
                return
            if kind == "metadata":
                self.metadata = data
                continue
            if kind == "gap":
                self.gaps.append(data)
                continue
            yield data

    def close(self) -> None:
        self.stop.set()
        self.process.join(timeout=1)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(timeout=2)
        self.queue.close()
        self.queue.cancel_join_thread()
