"""Track-confirmed movement; absence is uncertainty, never evidence of a sale."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .config import Config
from .detector import SAME_CLASS_IOU
from .smoothing import RollingCount
from .schema import Observation, key, stamp
from .tracker import iou
from .traffic import TrafficEngine, box_meets_line
from .product_evidence import ProductEvidenceEngine
from .zones import TableState, assign, contains


# Counts shown per table are the median over this long a past. Fixed before it was measured.
COUNT_WINDOW_SECONDS = 1.0
# A weak box overlapping where it first appeared this much has not moved.
STILL_IOU = .7


@dataclass
class ZoneTrack:
    class_id: int
    stable: str | None = None
    candidate: str | None = None
    candidate_since: float = 0
    initialized: bool = False
    last_seen: float = 0
    confidence: float = 0
    assigned_table: str | None = None
    table_entered_at: float | None = None
    low_score: bool = False  # any low-score support since the current candidate zone began


class EventEngine:
    def __init__(self, config: Config, camera_id: str, run_id: str):
        self.config, self.camera_id, self.run_id = config, camera_id, run_id
        self.zones = config.camera(camera_id)["zones"]
        self.rules = config.data["rules"]
        self.tables = {z["id"]: TableState(z, self.rules) for z in self.zones if z["kind"] == "table"}
        self.tracks: dict[int, ZoneTrack] = {}
        self.smoothed: dict[tuple[str, str], RollingCount] = {}
        self.doubt: dict[str, list[str]] = {"zones": [], "lines": []}  # where the last frame is uncertain
        self.zone_kinds = {z["id"]: z["kind"] for z in self.zones}
        self.still: list[list] = []  # weak person boxes: [first box, first seen, last seen]
        self.traffic = TrafficEngine(config, camera_id, run_id)
        self.product_evidence = ProductEvidenceEngine(config,camera_id,run_id)

    def _moving(self, boxes: list, ts: float) -> list:
        """Drop weak boxes that have stayed put: a poster or a coat cannot walk through a door.

        shortcut: a real person weakly seen and motionless that long is treated the same until
        they move; tune rules.still_doubt_seconds on café footage.
        """
        # Flicker shorter than the tracker's own patience does not restart the wait.
        self.still = [s for s in self.still if ts-s[2] <= self.config.data["tracker"]["max_age_seconds"]]
        moving = []
        for box in boxes:
            seen = next((s for s in self.still if iou(s[0], box) >= STILL_IOU), None)
            if seen is None:
                seen = [box, ts, ts]
                self.still.append(seen)
            seen[2] = ts
            if ts-seen[1] < self.rules.get("still_doubt_seconds", 10):
                moving.append(box)
        return moving

    def reset(self) -> None:
        self.still.clear()
        self.tracks.clear()
        self.smoothed.clear()
        self.traffic.reset()
        self.product_evidence.reset()
        for table in self.tables.values():
            table.status = "unknown"
            table.positive_since = table.empty_since = None
            table.occupied_since = table.last_seen = None

    def _event(self, kind: str, tid: int, state: ZoneTrack, frame: int, ts: float,
               source: str | None, destination: str | None) -> dict:
        timestamp = stamp(datetime.fromtimestamp(ts, timezone.utc))
        return {"event_id": key(self.run_id, self.camera_id, frame, kind, tid),
                "kind": kind, "timestamp": timestamp, "camera_id": self.camera_id,
                "run_id": self.run_id, "product_class": self.config.catalog[state.class_id]["name"],
                "track_id": tid, "source_zone": source, "destination_zone": destination,
                "confidence": state.confidence, "status": "review_required" if kind in {"disappeared", "possible_unpaid_exit"} else "observed",
                "linked_order_id": None, "evidence": {"run_id": self.run_id, "frame": frame, "timestamp": timestamp,
                             "low_score_support": state.low_score},
                "table_id": state.assigned_table, "table_entered_at": state.table_entered_at}

    def update(self, tracks: list[Observation], ts: float, frame: int, reliable: bool = True,
               doubtful_people: list | None = None) -> tuple[list[dict], list[dict]]:
        """doubtful_people: boxes of borderline person proposals that no live track explains."""
        events = self.traffic.update(tracks, ts, frame, reliable)
        boxes = doubtful_people or []
        points = [((b[0]+b[2])/2, (b[1]+b[3])/2) for b in boxes]
        confirmed = [t for t in tracks if t.hits >= self.config.data["tracker"]["min_hits"]]
        # Products use center points; configure table polygons around seated people, not just tabletops.
        table_zones = [z for z in self.zones if z["kind"] == "table"]
        assignments = {t.track_id: assign(table_zones, t) for t in confirmed}
        for t in confirmed:
            if t.missed or not reliable:
                if t.track_id in self.tracks:
                    self.tracks[t.track_id].initialized = False
                continue
            state = self.tracks.setdefault(t.track_id, ZoneTrack(t.class_id))
            state.last_seen, state.confidence = ts, t.confidence
            if sum(contains(z["polygon"], t.center) for z in self.zones) > 1:
                state.initialized = False
                continue
            zone = assign(self.zones, t)
            if not state.initialized or zone != state.candidate:
                state.candidate, state.candidate_since, state.initialized = zone, ts, True
                state.low_score = False
            state.low_score = state.low_score or t.low_score
            if ts-state.candidate_since >= self.rules["movement_seconds"] and zone != state.stable:
                previous = state.stable
                state.stable = zone
                kind = self.config.catalog[t.class_id]["kind"]
                if kind == "product":
                    event_kind = "placed" if previous is None else "removed" if zone is None else "transferred"
                    events.append(self._event(event_kind, t.track_id, state, frame, ts, previous, zone))
                elif kind == "person":
                    if self.zone_kinds.get(zone) == "table":
                        state.assigned_table, state.table_entered_at = zone, ts
                    events.append(self._event("person_zone_entered", t.track_id, state, frame, ts, previous, zone))
                    # Off by default: video cannot show payment, so the label implies too much.
                    if self.rules.get("possible_unpaid_exit") and self.zone_kinds.get(zone) == "exit" and state.assigned_table:
                        events.append(self._event("possible_unpaid_exit", t.track_id, state, frame, ts, previous, zone))
        # Prune by time even during unreliable frames. Never infer removals while unreliable.
        for tid, state in list(self.tracks.items()):
            if ts-state.last_seen > self.rules["disappear_seconds"]:
                if reliable and state.stable and self.config.catalog[state.class_id]["kind"] == "product":
                    events.append(self._event("disappeared", tid, state, frame, ts, state.stable, None))
                del self.tracks[tid]
        events.extend(self.product_evidence.update(confirmed,self.tracks,list(events),ts,frame,reliable))
        states, doubtful_zones = [], []
        for zid, table in self.tables.items():
            members = [t for t in confirmed if assignments[t.track_id] == zid]
            people = [t for t in members if self.config.catalog[t.class_id]["kind"] == "person"]
            products = [self.config.catalog[t.class_id]["name"] for t in members if self.config.catalog[t.class_id]["kind"] == "product" and not t.missed]
            ambiguous = any(self.config.catalog[t.class_id]["kind"] == "person" and
                            contains(table.zone["polygon"], t.center) and assignments[t.track_id] is None for t in confirmed)
            person_detection_enabled = any(c["enabled"] and c["kind"] == "person" for c in self.config.catalog.values())
            # A weak person here blocks "empty"; a confidently seen one already answers the question.
            doubt = not people and any(contains(table.zone["polygon"], point) for point in points)
            if doubt:
                doubtful_zones.append(zid)
            record = table.update(ts, people, products,
                                  reliable and not ambiguous and not doubt and person_detection_enabled)
            if "drink_pass" in self.config.data["model"]:
                # Only drinks are enabled as products then. An unreliable frame saw nothing: unknown, not zero.
                # One object can be tracked as two drink classes (cup and wine glass): count it once.
                counted: list = []
                for t in sorted(members, key=lambda t: t.confidence, reverse=True):
                    if (self.config.catalog[t.class_id]["kind"] == "product" and not t.missed
                            and all(iou(t.bbox, box) <= SAME_CLASS_IOU for box in counted)):
                        counted.append(t.bbox)
                record.update(drinks=len(counted) if reliable else None, food="not available")
                for name in ("people", "drinks"):
                    window = self.smoothed.setdefault((zid, name), RollingCount(COUNT_WINDOW_SECONDS))
                    record[name + "_smoothed"] = window.update(ts, record[name])
            states.append(record)
        # Counters and pickup points follow the table rule: a confident person there answers it.
        for zone in self.zones:
            if zone["kind"] in {"counter", "pickup"} and any(contains(zone["polygon"], p) for p in points) and not any(
                    self.config.catalog[t.class_id]["kind"] == "person" and contains(zone["polygon"], t.center)
                    for t in confirmed):
                doubtful_zones.append(zone["id"])
        # A borderline person across a door may have crossed uncounted. Tracked crossings are kept.
        moving = self._moving(boxes, ts)
        self.doubt = {"zones": doubtful_zones, "lines": [line["id"] for line in self.traffic.lines
                                                         if any(box_meets_line(b, line) for b in moving)]}
        return events, states
