"""Shift reconciliation without a camera. A difference is a question, never proof."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from coffee_ops.shift import check_shift, load_shift

MENU = {"espresso": {"price": 250, "uses": {"coffee_g": 9, "shots": 1}, "takeaway_uses": {"takeaway_cups": 1}},
        "cola": {"price": 300, "uses": {"cans": 1}},
        "mug": {"price": 1500, "uses": {"mugs": 1}}}


def line(order, sku="espresso", quantity=1, status="paid", **extra):
    return {"order_id": order, "line_id": "1", "sku": sku, "quantity": quantity, "payment_status": status,
            "table": "4", "payment_method": "cash", "receipt_no": order, **extra}


def shift(**changes):
    """Two espressos, one cola and one mug, all paid in cash; stock and cash agree."""
    data = {"shift_id": "s1", "menu": MENU,
            "tolerances": {"coffee_g": {"fixed": 10}, "cash": {"fixed": 50}},
            "cash": {"opening_float": 5000, "counted": 5000 + 500 + 300 + 1500, "card_terminal_total": 0},
            "stock": {"coffee_g": {"opening": 1000, "received": 0, "closing": 982},
                      "cans": {"opening": 24, "received": 0, "closing": 23},
                      "mugs": {"opening": 5, "received": 0, "closing": 4},
                      "takeaway_cups": {"opening": 100, "received": 0, "closing": 100}},
            "shot_counter": {"start": 10, "end": 12},
            "log": []}
    data.update(changes)
    return copy.deepcopy(data)


LINES = [line("r1"), line("r2"), line("r3", "cola"), line("r4", "mug")]


def found(result):
    return {(d["check"], d["item"]) for d in result["differences"]}


class CleanShiftTests(unittest.TestCase):
    def test_a_matching_shift_has_no_differences(self):
        self.assertEqual(check_shift(shift(), LINES)["differences"], [])


class DifferenceTests(unittest.TestCase):
    def test_short_cash_beyond_tolerance(self):
        data = shift()
        data["cash"]["counted"] -= 250
        self.assertEqual(found(check_shift(data, LINES)), {("cash", "drawer")})
        data["cash"]["counted"] += 220  # 30 short, inside tolerance
        self.assertEqual(found(check_shift(data, LINES)), set())

    def test_card_total_must_match_the_terminal(self):
        lines = [*LINES[:3], line("r4", "mug", payment_method="card")]
        data = shift()
        data["cash"]["counted"] -= 1500
        self.assertEqual(found(check_shift(data, lines)), {("card", "terminal")})

    def test_stock_and_shot_counter_show_a_drink_with_no_ticket(self):
        data = shift()
        data["stock"]["coffee_g"]["closing"] = 955  # three unrecorded doses
        data["shot_counter"]["end"] = 15
        self.assertEqual(found(check_shift(data, LINES)), {("stock", "coffee_g"), ("shot_counter", "shots")})

    def test_takeaway_uses_a_cup(self):
        lines = [line("r1", takeaway="yes"), *LINES[1:]]
        self.assertEqual(found(check_shift(shift(), lines)), {("stock", "takeaway_cups")})

    def test_logged_waste_and_calibration_are_expected_use(self):
        data = shift(log=[{"kind": "calibration", "uses": {"coffee_g": 18, "shots": 2}, "reason": "opening"},
                          {"kind": "free", "sku": "cola", "quantity": 1, "reason": "wrong order"}])
        data["stock"]["coffee_g"]["closing"] = 964
        data["stock"]["cans"]["closing"] = 22
        data["shot_counter"]["end"] = 14
        self.assertEqual(found(check_shift(data, LINES)), set())

    def test_a_log_entry_needs_a_reason(self):
        data = shift(log=[{"kind": "free", "sku": "cola", "quantity": 1, "reason": " "}])
        data["stock"]["cans"]["closing"] = 22
        self.assertEqual(found(check_shift(data, LINES)), {("log", "free")})

    def test_void_or_refund_needs_a_manager_and_latest_revision_counts(self):
        voided = line("r3", "cola", status="cancelled", revision=2)
        data = shift()
        data["cash"]["counted"] -= 300  # money taken back out
        self.assertEqual(found(check_shift(data, [*LINES, voided])),
                         {("void_or_refund", "r3"), ("stock", "cans")})
        approved = {**voided, "manager_approved": "yes"}
        data["stock"]["cans"]["closing"] = 24  # never opened
        self.assertEqual(found(check_shift(data, [*LINES, approved])), set())

    def test_open_table_at_shift_end(self):
        data = shift()
        data["cash"]["counted"] -= 250
        lines = [line("r1", status="pending"), *LINES[1:]]
        self.assertEqual(found(check_shift(data, lines)), {("open_table", "4")})

    def test_paid_line_without_receipt(self):
        lines = [line("r1", receipt_no=""), *LINES[1:]]
        self.assertEqual(found(check_shift(shift(), lines)), {("receipt", "r1")})

    def test_token_sales_are_cash_and_the_box_cannot_hold_more_than_were_sold(self):
        data = shift(tokens={"sold": {"espresso": 2}, "in_box": {"espresso": 2}})
        data["cash"]["counted"] += 500
        data["stock"]["coffee_g"]["closing"] = 964
        data["shot_counter"]["end"] = 14
        self.assertEqual(found(check_shift(data, LINES)), set())
        data["tokens"]["in_box"]["espresso"] = 3
        # The third drink was never made: the counter is one short, coffee stays inside tolerance.
        self.assertEqual(found(check_shift(data, LINES)), {("tokens", "espresso"), ("shot_counter", "shots")})

    def test_missing_merchandise(self):
        data = shift()
        data["stock"]["mugs"]["closing"] = 3
        self.assertEqual(found(check_shift(data, LINES)), {("stock", "mugs")})


class SafetyTests(unittest.TestCase):
    def test_output_is_about_the_shift_and_accuses_nobody(self):
        data = shift()
        data["cash"]["counted"] -= 1000
        lines = [{**LINES[0], "staff_name": "Sami"}, *LINES[1:]]
        text = json.dumps(check_shift(data, lines)).lower()
        self.assertIn("not proof", text)
        for word in ("sami", "theft", "steal", "stole", "fraud", "deduct"):
            self.assertNotIn(word, text)

    def test_missing_counts_are_unknown_not_zero(self):
        data = shift()
        del data["stock"]["cans"]
        del data["cash"]["counted"]
        result = check_shift(data, LINES)
        self.assertEqual(result["differences"], [])
        self.assertEqual(sorted(result["not_checked"]), ["cash drawer", "stock cans"])

    def test_bad_input_is_refused(self):
        for lines in ([line("r1", quantity=0)], [line("r1", "unknown")], [line("r1", status="maybe")]):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                check_shift(shift(), lines)

    def test_command_line_writes_the_report(self):
        from coffee_ops.cli import dispatch, parser
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "shift.json").write_text(json.dumps(shift()), encoding="utf-8")
            (root / "pos.json").write_text(json.dumps(LINES), encoding="utf-8")
            args = parser().parse_args(["shift-check", "--shift", str(root / "shift.json"),
                                        "--pos", str(root / "pos.json")])
            self.assertEqual(dispatch(args, None, None)["differences"], [])

    def test_files_load_with_the_existing_pos_reader(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "shift.json").write_text(json.dumps(shift()), encoding="utf-8")
            (root / "pos.csv").write_text("order_id,line_id,sku,quantity,payment_status,payment_method,receipt_no\n"
                                          "r1,1,cola,1,paid,cash,r1\n", encoding="utf-8")
            data, lines = load_shift(root / "shift.json", root / "pos.csv")
            self.assertEqual((data["shift_id"], lines[0]["sku"]), ("s1", "cola"))


if __name__ == "__main__":
    unittest.main()
