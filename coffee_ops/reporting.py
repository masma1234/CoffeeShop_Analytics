"""Derived daily aggregates and paginated JSON read models."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

from .schema import key, now
from .storage import SQLiteStore


def _daily_snapshot(store: SQLiteStore, day: str) -> dict:
    date.fromisoformat(day)
    sales: Counter = Counter()
    movement: Counter = Counter()
    reconciliations: Counter = Counter()
    for order in store.order_lines(day):
        if order["payment_status"] == "paid":
            sales[order["sku"]] += order["quantity"]
    for event in store.scan("inventory_movements", day):
        movement[f"{event['product_class']}:{event['kind']}"] += 1
    for row in store.latest_records("reconciliations", "event_id", day=day):
        reconciliations[row["status"]] += 1
    occupancy = {"occupied": 0, "empty": 0, "unknown": 0}
    duration_sum = duration_count = 0
    for sample in store.scan("occupancy", day):
        for table in sample["tables"]:
            occupancy[table["status"]] += 1
    for item in store.scan("occupancy_sessions", day):
        duration_sum += item["duration_seconds"]
        duration_count += 1
    purged = store.purged_before()
    if purged and day < purged:
        preserved = store.daily_aggregate(day)
        if preserved:
            occupancy = preserved["occupancy_samples"]
    known = occupancy["occupied"]+occupancy["empty"]
    result = {"date_utc": day, "confirmed_sales_source": "paid_POS_only", "confirmed_sold_units": dict(sales),
              "visual_movements": dict(movement), "reconciliation_statuses": dict(reconciliations),
              "occupancy_samples": occupancy,
              "table_utilization_percent": 100*occupancy["occupied"]/known if known else None,
              "utilization_method": "sample-weighted known states; unknown excluded",
              "average_completed_occupancy_seconds": duration_sum/duration_count if duration_count else None,
              "payment_notice": "Video alone cannot confirm payment. Alerts require human review."}
    if purged and day < purged:
        result["per_frame_records_purged"] = True
    return result


def purge_frames(store: SQLiteStore, before: str, backup: str | Path) -> dict:
    """Preserve each affected day's aggregate, back up, then delete per-frame records."""
    cutoff = date.fromisoformat(before).isoformat()
    if cutoff > datetime.now(timezone.utc).date().isoformat():
        raise ValueError("Only finished UTC days can be purged; --before cannot be later than today")
    if Path(backup).exists():
        raise FileExistsError(f"Backup already exists: {backup}")
    with store.transaction():
        for day in store.frame_days(cutoff):
            daily_report(store, day)
        result = store.purge_frames(cutoff, Path(backup))
    store.compact()
    return result


def daily_report(store: SQLiteStore, day: str) -> dict:
    with store.snapshot():
        result = _daily_snapshot(store, day)
    # A new aggregate version only when the underlying report changes.
    identity = key(day, result)
    if not store.get("daily_aggregates", identity):
        store.append("daily_aggregates", identity, now(), result)
    return result


def current_status(store: SQLiteStore, camera_id: str) -> dict:
    sample = store.latest("occupancy", "camera_id", camera_id)
    observation = store.latest("observations", "camera_id", camera_id)
    health = store.latest("health", "camera_id", camera_id)
    tables = sample["tables"] if sample else []
    if observation and "visible_product_ids" in observation:
        visible = set(observation["visible_product_ids"])
        observation["visible_products"] = [t for t in observation["tracks"] if t["track_id"] in visible]
    from .schema import utc
    age = (utc(now())-utc(health["timestamp"])).total_seconds() if health else None
    active = bool(health and sample and observation and health["status"] == "running"
                  and health.get("processed_frames", 0) > 0 and age is not None and 0 <= age < 60
                  and health["run_id"] == sample["run_id"] == observation["run_id"])
    if not active:
        tables = [{**t, "status": "unknown", "people": None, "full": None if t["full"] is None else False, "confidence": 0,
                   **{name: None for name in ("drinks", "people_smoothed", "drinks_smoothed") if name in t}} for t in tables]
    known = sum(t["status"] != "unknown" for t in tables)
    frame = store.latest("frames", "camera_id", camera_id) if active else None  # None: nothing is known now
    uncertain = {f"uncertain_{k}": None if frame is None else frame.get(f"uncertain_{k}", []) for k in ("zones", "lines")}
    return {**uncertain,"camera_id": camera_id, "as_of": sample["timestamp"] if sample else None,
            "tables": tables, "empty_tables": sum(t["status"] == "empty" for t in tables),
            "occupied_tables": sum(t["status"] == "occupied" for t in tables),
            "full_tables": None if any(t["full"] is None for t in tables) else sum(t["full"] for t in tables),
            "current_people_at_tables": sum(t["people"] or 0 for t in tables) if active and all(t["status"] != "unknown" for t in tables) else None,
            "table_utilization_percent": 100*sum(t["status"] == "occupied" for t in tables)/known if known else None,
            "observations": observation if active else None, "last_observations": observation,
            "health": health, "storage": store.health()}


def active_alerts(store: SQLiteStore, limit: int = 1000, after: int = 0) -> list[dict]:
    return store.active_alerts(limit, after)


def unresolved_events(store: SQLiteStore, limit: int = 1000, after: int = 0) -> list[dict]:
    result = []
    for item in store.unresolved(limit, after):
        item["visual_event"] = store.get("events", item["event_id"])
        result.append(item)
    return result
