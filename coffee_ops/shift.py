"""End-of-shift reconciliation of till tickets, tokens, cash, stock and logs. No camera.

Every result is a difference to explain. Nothing here knows who caused it or why, and no
staff field from any input is read or written.
"""
from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path

from .pos_adapter import FilePOSAdapter

NOTE = ("A difference is a question, not proof. Nothing here says who or why; ask, recount and check "
        "the log before any conclusion. It must not be used to change anyone's pay.")
STATUSES = {"paid", "pending", "cancelled", "refunded"}
MADE_FOR = {"paid", "pending"}  # lines for which goods are expected to have left stock
LOG_KINDS = {"calibration", "waste", "staff", "free"}


def load_shift(shift_path: str | Path, pos_path: str | Path) -> tuple[dict, list[dict]]:
    return json.loads(Path(shift_path).read_text(encoding="utf-8")), list(FilePOSAdapter(pos_path).orders())


def _count(value) -> int:
    text = str(value)
    if isinstance(value, bool) or not text.isdigit() or int(text) < 1:
        raise ValueError(f"Quantity must be a positive whole number, not {value!r}")
    return int(text)


def _yes(value) -> bool:
    return str(value or "").strip().lower() in {"yes", "true", "1"}


def _latest(lines: list[dict], menu: dict) -> list[dict]:
    """One row per ticket line: the highest revision."""
    found: dict = {}
    for line in lines:
        missing = {"order_id", "line_id", "sku", "quantity", "payment_status"} - line.keys()
        if missing:
            raise ValueError(f"Missing POS fields: {sorted(missing)}")
        if line["sku"] not in menu:
            raise ValueError(f"Item not on the menu: {line['sku']}")
        if line["payment_status"] not in STATUSES:
            raise ValueError(f"Invalid payment status: {line['payment_status']}")
        key = (line["order_id"], line["line_id"])
        if key not in found or int(line.get("revision") or 1) >= int(found[key].get("revision") or 1):
            found[key] = line
    return list(found.values())


def check_shift(shift: dict, pos_lines: list[dict]) -> dict:
    menu = shift["menu"]
    tolerances = shift.get("tolerances", {})
    lines = _latest(pos_lines, menu)
    differences: list[dict] = []
    not_checked: list[str] = []
    used: Counter = Counter()  # item -> amount the records account for
    units: Counter = Counter()  # item -> number of menu units behind that amount

    def use(uses: dict, quantity: int) -> None:
        for item, amount in uses.items():
            used[item] += amount * quantity
            units[item] += quantity

    def flag(check: str, item: str, expected, found, question: str) -> None:
        differences.append({"check": check, "item": str(item), "expected": expected, "found": found,
                            "difference": None if expected is None or found is None else found - expected,
                            "question": question})

    def compare(check: str, item: str, expected, found, tolerance_name: str, question: str) -> None:
        rule = tolerances.get(tolerance_name, {})
        allowed = rule.get("fixed", 0) + rule.get("per_sqrt_unit", 0) * math.sqrt(units[tolerance_name])
        if abs(found - expected) > allowed:
            flag(check, item, expected, found, question)

    money = {"cash": 0, "card": 0}
    receipts = any(str(line.get("receipt_no") or "").strip() for line in lines)
    open_tables: Counter = Counter()
    for line in lines:
        item, status, quantity = menu[line["sku"]], line["payment_status"], _count(line["quantity"])
        value = item["price"] * quantity
        if status in MADE_FOR:
            use(item["uses"], quantity)
            if _yes(line.get("takeaway")):
                use(item.get("takeaway_uses", {}), quantity)
        if status == "paid":
            method = str(line.get("payment_method") or "cash").lower()
            if method not in money:
                raise ValueError(f"Payment method must be cash or card, not {method!r}")
            money[method] += value
            if receipts and not str(line.get("receipt_no") or "").strip():
                flag("receipt", line["order_id"], None, None, "Paid ticket without a receipt number. Was one given?")
        elif status == "pending":
            open_tables[str(line.get("table") or "unknown")] += value
        elif not _yes(line.get("manager_approved")):
            flag("void_or_refund", line["order_id"], None, None,
                 "Cancelled or refunded without a manager's approval. What happened to the order?")
    if not receipts and lines:
        not_checked.append("receipts")
    for table, value in open_tables.items():
        flag("open_table", table, 0, value, "Ticket still open at shift end. Did the customer pay?")

    tokens = shift.get("tokens", {})
    sold, in_box = tokens.get("sold", {}), tokens.get("in_box", {})
    for sku in sorted(set(sold) | set(in_box)):
        money["cash"] += menu[sku]["price"] * sold.get(sku, 0)
        use(menu[sku]["uses"], in_box.get(sku, 0))
        if in_box.get(sku, 0) > sold.get(sku, 0):
            flag("tokens", sku, sold.get(sku, 0), in_box[sku],
                 "More tokens in the box than were sold. Was a token used twice or not recorded?")

    for entry in shift.get("log", []):
        if entry["kind"] not in LOG_KINDS:
            raise ValueError(f"Log kind must be one of {sorted(LOG_KINDS)}")
        if "sku" in entry:
            use(menu[entry["sku"]]["uses"], _count(entry["quantity"]))
        else:
            use(entry["uses"], 1)
        if not str(entry.get("reason") or "").strip():
            flag("log", entry["kind"], None, None, "Logged without a reason. What was it?")

    cash = shift.get("cash", {})
    if "counted" in cash:
        expected = cash["opening_float"] + money["cash"] - cash.get("paid_out", 0)
        compare("cash", "drawer", expected, cash["counted"], "cash",
                "Counted cash differs from tickets and tokens. Recount, and check change and payouts.")
    else:
        not_checked.append("cash drawer")
    if "card_terminal_total" in cash:
        compare("card", "terminal", money["card"], cash["card_terminal_total"], "card",
                "Card tickets differ from the terminal total. Was a payment keyed twice or marked wrongly?")
    else:
        not_checked.append("card total")

    stock = shift.get("stock", {})
    for item in sorted((set(stock) | {k for k, v in used.items() if v}) - {"shots"}):
        counts = stock.get(item, {})
        if "opening" not in counts or "closing" not in counts:
            not_checked.append("stock " + item)
            continue
        gone = counts["opening"] + counts.get("received", 0) - counts["closing"]
        compare("stock", item, used[item], gone, item,
                "Stock used differs from what the records account for. Recount; check waste and deliveries.")
    counter = shift.get("shot_counter")
    if counter:
        compare("shot_counter", "shots", used["shots"], counter["end"] - counter["start"], "shots",
                "Machine shots differ from recorded drinks. Check purges, remakes and calibration.")
    else:
        not_checked.append("shot counter")
    return {"shift_id": shift["shift_id"], "note": NOTE, "differences": differences,
            "not_checked": not_checked, "recorded_money": money}
