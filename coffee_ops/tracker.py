"""Class-aware Kalman motion prediction and global gated assignment."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Protocol

import numpy as np
from scipy.optimize import linear_sum_assignment

from .schema import Detection, Observation


def iou(a: tuple, b: tuple) -> float:
    overlap = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2]-a[0]) * (a[3]-a[1]) + (b[2]-b[0]) * (b[3]-b[1]) - overlap
    return overlap / union if union else 0.0


class ObjectTracker(Protocol):
    def update(self, detections: list[Detection], timestamp: float) -> list[Observation]: ...
    def reset(self) -> None: ...


@dataclass
class _Track:
    id: int
    detection: Detection
    state: np.ndarray
    covariance: np.ndarray
    created_at: float
    last_seen: float
    hits: int = 1
    frames: int = 1
    low_score: bool = False


# Fastest motion the gate allows, in frame widths per second, so it scales with resolution.
DEFAULT_MAX_SPEED_WIDTHS = 0.5
# Cap on unseen time used for the gate; a long occlusion must not open the whole frame.
MAX_GATE_SECONDS = 0.5


class KalmanTracker:
    def __init__(self, config: dict, frame_width: int | None = None):
        self.config = config
        widths = config.get("max_speed_widths_per_second", DEFAULT_MAX_SPEED_WIDTHS)
        # Without a frame width the gate stays at the fixed max_distance_pixels.
        self.max_speed = widths * frame_width if frame_width else 0.0
        self.tracks: list[_Track] = []
        self.next_id = 1
        self.previous_time: float | None = None
        self.new_tracks = 0

    def reset(self) -> None:
        self.tracks.clear()
        self.previous_time = None
        # Never recycle IDs within a run, including after camera movement.

    @staticmethod
    def _measurement(det: Detection) -> np.ndarray:
        x1, y1, x2, y2 = det.bbox
        return np.array([(x1+x2)/2, (y1+y2)/2])

    def _gate(self, track: _Track, seconds: float) -> float:
        x1, y1, x2, y2 = track.detection.bbox
        derived = self.max_speed * min(seconds, MAX_GATE_SECONDS) + max(x2-x1, y2-y1) if self.max_speed else 0.0
        return max(self.config["max_distance_pixels"], derived)

    def _associate(self, tracks: list[_Track], detections: list[Detection], timestamp: float,
                   dt: float, minimum_iou: float = 0) -> list[tuple[_Track, int]]:
        cost = np.full((len(tracks), len(detections)), 1e6)
        for i, track in enumerate(tracks):
            gate = self._gate(track, timestamp-track.last_seen)
            # One frame interval for the cost, so a long-unseen track cannot outbid a current one.
            scale = self._gate(track, dt)
            for j, det in enumerate(detections):
                distance = float(np.linalg.norm(track.state[:2] - self._measurement(det)))
                if track.detection.class_id == det.class_id and distance <= gate:
                    old = track.detection.bbox
                    w, h = old[2]-old[0], old[3]-old[1]
                    cx, cy = track.state[:2]
                    overlap = iou((cx-w/2, cy-h/2, cx+w/2, cy+h/2), det.bbox)
                    if overlap >= minimum_iou:
                        cost[i, j] = 0.6 * distance/scale + 0.4 * (1-overlap)
        rows, cols = linear_sum_assignment(cost)
        return [(tracks[i], int(j)) for i, j in zip(rows, cols) if cost[i, j] < 1e6]

    def _correct(self, track: _Track, det: Detection, timestamp: float, low_score: bool) -> None:
        hmat = np.eye(2, 4)
        innovation = self._measurement(det) - hmat @ track.state
        gain = track.covariance @ hmat.T @ np.linalg.inv(hmat @ track.covariance @ hmat.T + np.eye(2)*4)
        track.state += gain @ innovation
        track.covariance = (np.eye(4)-gain @ hmat) @ track.covariance
        track.detection = det
        track.last_seen = timestamp
        track.hits += 1
        track.low_score = low_score

    def update(self, detections: list[Detection], timestamp: float,
               low_score: list[Detection] | None = None) -> list[Observation]:
        if isinstance(timestamp, bool) or not math.isfinite(timestamp):
            raise ValueError("Tracker timestamp must be finite")
        if len(detections) > self.config["max_detections"]:
            raise ValueError("Tracker detection capacity exceeded")
        if self.previous_time is not None and timestamp <= self.previous_time:
            raise ValueError("Tracker timestamps must strictly increase")
        dt = timestamp - self.previous_time if self.previous_time is not None else 0
        self.previous_time = timestamp
        self.tracks = [t for t in self.tracks if timestamp-t.last_seen <= self.config["max_age_seconds"]]
        transition = np.eye(4)
        transition[0, 2] = transition[1, 3] = dt
        # Velocity random walk: resting objects stay free to start moving.
        velocity_noise = (self.max_speed or self.config["max_distance_pixels"]) ** 2
        noise = np.diag([1., 1., velocity_noise, velocity_noise]) * max(dt, 0.001)
        for track in self.tracks:
            track.state = transition @ track.state
            track.covariance = transition @ track.covariance @ transition.T + noise
            track.frames += 1
        assigned: set[int] = set()
        supported: set[int] = set()
        for track, j in self._associate(self.tracks, detections, timestamp, dt):
            self._correct(track, detections[j], timestamp, False)
            assigned.add(j)
            supported.add(track.id)
        if low_score and self.config.get("low_score_association", True):
            # Second pass: weak proposals may extend a confirmed track, never start one.
            waiting = [t for t in self.tracks if t.id not in supported and t.hits >= self.config["min_hits"]]
            for track, j in self._associate(waiting, low_score, timestamp, dt, minimum_iou=.2):
                self._correct(track, low_score[j], timestamp, True)
        self.new_tracks = len(detections)-len(assigned)
        if len(self.tracks) + self.new_tracks > self.config["max_tracks"]:
            raise ValueError("Tracker capacity exceeded")
        for j, det in enumerate(detections):
            if j not in assigned:
                state = np.r_[self._measurement(det), 0., 0.]
                self.tracks.append(_Track(self.next_id, det, state, np.eye(4)*100, timestamp, timestamp))
                self.next_id += 1
        return [Observation(t.id, t.detection.class_id, t.detection.bbox, t.detection.confidence,
                            t.created_at, t.last_seen, t.hits, t.last_seen != timestamp,
                            t.hits/t.frames,
                            t.low_score and t.last_seen == timestamp) for t in self.tracks]
