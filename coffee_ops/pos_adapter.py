"""Immutable POS order lines. Paid POS quantities, not camera counts, define sales."""
from __future__ import annotations

import csv
import json
import logging
from pathlib import Path
import re
from typing import Iterable, Protocol

from .schema import key, stamp, utc
from .storage import SQLiteStore


# The only source columns kept in pos_raw and pos_quarantine; a real export may name customers or staff.
RAW_COLUMNS = frozenset({"order_id", "line_id", "timestamp", "sku", "quantity", "payment_status",
                         "terminal_id", "channel", "price", "unit_price", "discount", "tax"})


class POSAdapter(Protocol):
    def orders(self) -> Iterable[dict]: ...


class MockPOSAdapter:
    def __init__(self, rows: list[dict]):
        self.rows = rows

    def orders(self) -> Iterable[dict]:
        return iter(self.rows)


class FilePOSAdapter:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def orders(self) -> Iterable[dict]:
        if self.path.suffix.lower() == ".json":
            rows = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                raise ValueError("POS JSON must be a list of order lines")
            yield from rows
        elif self.path.suffix.lower() == ".csv":
            with self.path.open(encoding="utf-8-sig", newline="") as stream:
                yield from csv.DictReader(stream)
        else:
            raise ValueError("POS file must be CSV or JSON")


def normalize(row: dict, sku_classes: dict) -> dict:
    required = {"order_id", "line_id", "timestamp", "sku", "quantity", "payment_status", "camera_id", "zone_id"}
    if not required <= row.keys():
        raise ValueError(f"Missing POS fields: {sorted(required-row.keys())}")
    if any(not isinstance(row[f], str) or not row[f] for f in ("order_id", "line_id", "sku", "camera_id", "zone_id")):
        raise ValueError("POS identifiers must be non-empty strings")
    # Spreadsheet exports write whole quantities as "1.0"; fractions are still refused.
    text = str(row["quantity"])
    whole = re.fullmatch(r"([1-9][0-9]*)(\.0+)?", text)
    if isinstance(row["quantity"], bool) or not whole:
        raise ValueError("POS quantity must be a positive integer")
    quantity = int(whole[1])
    if row["payment_status"] not in {"paid", "pending", "cancelled", "refunded"}:
        raise ValueError("Invalid payment status")
    if row["sku"] not in sku_classes:
        raise ValueError(f"Unmapped SKU: {row['sku']}")
    revision = int(row.get("revision", 1))
    if str(revision) != str(row.get("revision", 1)) or revision < 1:
        raise ValueError("POS revision must be a positive integer")
    return {"id": key(row["order_id"], row["line_id"]), "order_id": row["order_id"], "line_id": row["line_id"],
            "timestamp": stamp(utc(row["timestamp"])), "sku": row["sku"], "quantity": quantity, "revision": revision,
            "payment_status": row["payment_status"], "camera_id": row["camera_id"], "zone_id": row["zone_id"],
            "product_class": sku_classes[row["sku"]], "channel": row.get("channel"), "terminal_id": row.get("terminal_id")}


def _with_location(raw: dict, terminals: dict) -> dict:
    """Fill camera and zone from the configured terminal when the export has neither."""
    if not terminals or raw.get("camera_id") and raw.get("zone_id"):
        return raw
    terminal = raw.get("terminal_id")
    if terminal not in terminals:
        raise ValueError(f"Unmapped POS terminal: {terminal}")
    return {**raw, **terminals[terminal]}


def import_orders(store: SQLiteStore, adapter: POSAdapter, config: dict, quarantined: list | None = None) -> int:
    """Return the number of new order lines; `quarantined` collects rows set aside for an unmapped SKU."""
    count = 0
    quarantine = config.get("unmapped_sku") == "quarantine"
    dropped: set[str] = set()
    with store.transaction():
        for raw in adapter.orders():
            if None in raw:
                raise ValueError("POS row has more values than column headers")
            kept = {name: value for name, value in raw.items() if name in RAW_COLUMNS}
            for name, value in kept.items():
                if not isinstance(value, (str, int, float, type(None))):
                    raise ValueError(f"POS column {name} must hold a single value")
            located = _with_location(raw, config.get("terminals", {}))
            unmapped = quarantine and located.get("sku") not in config["sku_classes"]
            # A quarantined row must still be well formed apart from its SKU.
            row = normalize(located, {**config["sku_classes"], located.get("sku"): None} if unmapped else config["sku_classes"])
            dropped.update(raw.keys() - RAW_COLUMNS)
            # The id is built from the kept columns only, so it cannot fingerprint a dropped value.
            store.append("pos_raw", key(kept), row["timestamp"], {"payload": kept})
            if unmapped:
                store.append("pos_quarantine", key(kept), row["timestamp"],
                             {"order_id": row["order_id"], "line_id": row["line_id"], "sku": row["sku"],
                              "reason": "unmapped_sku", "payload": kept})
                if quarantined is not None:
                    quarantined.append(row["sku"])
                continue
            prior = store.order(row["id"])
            if prior and any(prior[k] != row[k] for k in ("sku", "quantity", "camera_id", "zone_id", "timestamp", "product_class", "channel", "terminal_id")):
                raise ValueError("Order revision may change payment status only; corrections require a separate line")
            count += store.append("orders", key(row["id"], row["revision"]), row["timestamp"], row)
    if dropped:  # names only, never values
        logging.getLogger("coffee_ops").warning("POS columns not kept in the source copy: %s", ", ".join(sorted(dropped)))
    return count
