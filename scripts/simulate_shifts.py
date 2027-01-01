"""Simulated shifts to test coffee_ops.shift. Invented numbers: nothing here is measured in a cafe.

Honest noise (dose, scale, milk, change errors, unlogged remakes, a forgotten table, a
miscounted can) is generated first; a case is then added on top of the same shift, so a
"catch" is a difference the honest version of that shift did not have.

  python scripts/simulate_shifts.py            # detection and false-alarm tables
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
import json
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from coffee_ops.shift import check_shift  # noqa: E402

MENU = {"espresso": {"price": 250, "uses": {"coffee_g": 9, "shots": 1}, "takeaway_uses": {"takeaway_cups": 1}},
        "latte": {"price": 450, "uses": {"coffee_g": 18, "shots": 2, "milk_ml": 200},
                  "takeaway_uses": {"takeaway_cups": 1}},
        "cola": {"price": 300, "uses": {"cans": 1}},
        "mug": {"price": 1500, "uses": {"mugs": 1}}}
# Items whose tolerance is calibrated. Cans and mugs are sealed counts and allow no difference;
# paper cups do not, because a spilt drink uses one whether or not anyone logs it.
NOISY = ("coffee_g", "milk_ml", "cash", "shots", "takeaway_cups")
COFFEE = ("espresso", "latte")


def honest_shift(rng: random.Random, drinks: int) -> tuple[dict, list[dict]]:
    lines, used, cash = [], Counter(), 10000

    def consume(sku: str, takeaway: bool) -> None:
        item = MENU[sku]
        for name, amount in item["uses"].items():
            if name == "coffee_g":
                amount = sum(rng.gauss(9, .4) for _ in range(item["uses"]["shots"]))
            elif name == "milk_ml":
                amount = rng.gauss(200, 20)
            used[name] += amount
        if takeaway:
            for name, amount in item.get("takeaway_uses", {}).items():
                used[name] += amount

    for number in range(drinks):
        sku = rng.choices(["espresso", "latte", "cola"], [55, 25, 20])[0]
        takeaway = sku in COFFEE and rng.random() < .25
        consume(sku, takeaway)
        if sku in COFFEE and rng.random() < .01:  # spilt or remade, nobody wrote it down
            consume(sku, takeaway)
        lines.append({"order_id": f"t{number}", "line_id": "1", "sku": sku, "quantity": 1, "payment_status": "paid",
                      "payment_method": "cash", "receipt_no": f"t{number}", "table": str(rng.randint(1, 10)),
                      "takeaway": "yes" if takeaway else ""})
        cash += MENU[sku]["price"]
        if rng.random() < .01:  # wrong change
            cash += rng.choice([-100, -50, 50, 100])
    for number in range(rng.randint(0, 2)):  # merchandise sales
        consume("mug", False)
        lines.append({"order_id": f"m{number}", "line_id": "1", "sku": "mug", "quantity": 1,
                      "payment_status": "paid", "payment_method": "cash", "receipt_no": f"m{number}"})
        cash += MENU["mug"]["price"]
    log = [{"kind": "calibration", "uses": {"coffee_g": 36, "shots": 4}, "reason": "opening dial-in"}]
    used["coffee_g"] += sum(rng.gauss(9, .4) for _ in range(4))
    used["shots"] += 4
    if rng.random() < .02:  # a paid table nobody closed in the till
        line = rng.choice(lines)
        line["payment_status"] = "pending"
    opening = {"coffee_g": 5000, "milk_ml": 30000, "cans": 200, "mugs": 30, "takeaway_cups": 500}
    stock = {}
    for name, start in opening.items():
        left = start - used[name]
        if name == "coffee_g":
            left = round(left + rng.gauss(0, 3))
        elif name == "milk_ml":
            left = round(left + rng.gauss(0, 60))
        elif name == "cans" and rng.random() < .02:
            left += rng.choice([-1, 1])
        stock[name] = {"opening": start, "received": 0, "closing": round(left)}
    shift = {"shift_id": "sim", "menu": MENU, "tolerances": {}, "stock": stock, "log": log,
             "cash": {"opening_float": 10000, "counted": cash, "card_terminal_total": 0},
             "shot_counter": {"start": 0, "end": used["shots"]}}
    return shift, lines


def _made(shift: dict, sku: str, count: int) -> None:
    """Goods that left the shop without any ticket."""
    for _ in range(count):
        for name, amount in MENU[sku]["uses"].items():
            if name == "shots":
                shift["shot_counter"]["end"] += amount
            else:
                shift["stock"][name]["closing"] -= amount


def _revise(shift: dict, lines: list, rng: random.Random, **changes) -> None:
    """A paid coffee ticket changed afterwards, with its money gone from the drawer."""
    line = rng.choice([x for x in lines if x["sku"] in COFFEE and x["payment_status"] == "paid"])
    shift["cash"]["counted"] -= MENU[line["sku"]]["price"]
    lines.append({**line, "revision": 2, **changes})


def unrecorded_sale(shift, lines, rng):
    _made(shift, "espresso", 1)


def unrecorded_sales_x3(shift, lines, rng):
    _made(shift, "espresso", 3)


def unrecorded_can_sale(shift, lines, rng):
    _made(shift, "cola", 1)


def free_drink_to_friend(shift, lines, rng):
    _made(shift, "latte", 1)


def void_after_payment(shift, lines, rng):
    _revise(shift, lines, rng, payment_status="cancelled")


def waiter_and_barista(shift, lines, rng):
    _made(shift, "espresso", 5)
    _made(shift, "cola", 3)


def pair_with_own_supplies(shift, lines, rng):
    """They sell drinks they brought themselves: no ticket, and no cafe stock or machine is used."""


def unpaid_customer(shift, lines, rng):
    _revise(shift, lines, rng, payment_status="pending")


def unpaid_hidden_by_approved_void(shift, lines, rng):
    _revise(shift, lines, rng, payment_status="cancelled", manager_approved="yes")


def stolen_merchandise(shift, lines, rng):
    _made(shift, "mug", 1)


def honest_spill_unlogged(shift, lines, rng):
    _made(shift, "latte", 1)


def honest_spill_logged(shift, lines, rng):
    _made(shift, "latte", 1)
    shift["log"].append({"kind": "waste", "sku": "latte", "quantity": 1, "reason": "dropped"})


SCENARIOS = {f.__name__: f for f in (
    unrecorded_sale, unrecorded_sales_x3, unrecorded_can_sale, free_drink_to_friend, void_after_payment,
    waiter_and_barista, pair_with_own_supplies, unpaid_customer, unpaid_hidden_by_approved_void,
    stolen_merchandise, honest_spill_unlogged, honest_spill_logged)}


def calibrate(drinks: int, shifts: int, seed: int, quantile: float = .975) -> dict:
    """Allow each noisy item the difference that honest shifts of this size stay within."""
    rng = random.Random(seed)
    seen: dict = {name: [] for name in NOISY}
    for _ in range(shifts):
        found = {d["item"]: abs(d["difference"]) for d in check_shift(*honest_shift(rng, drinks))["differences"]
                 if d["difference"] is not None}
        for name in NOISY:
            seen[name].append(found.get("drawer" if name == "cash" else name, 0))
    return {name: {"fixed": sorted(values)[int(len(values) * quantile)]} for name, values in seen.items()}


def _differences(shift: dict, lines: list) -> set:
    return {(d["check"], d["item"] if d["check"] in {"stock", "cash", "shot_counter"} else "")
            for d in check_shift(shift, lines)["differences"]}


def run(tolerances: dict, drinks: int, shifts: int, seed: int, shot_counter: bool = True) -> dict:
    rng = random.Random(seed)
    honest_any, honest_by = 0, Counter()
    caught: Counter = Counter()
    by: dict = {name: Counter() for name in SCENARIOS}
    for _ in range(shifts):
        shift, lines = honest_shift(rng, drinks)
        shift["tolerances"] = tolerances
        case_seed = rng.random()
        versions = {"": (shift, lines)}
        for name, add in SCENARIOS.items():
            changed, changed_lines = copy.deepcopy((shift, lines))
            add(changed, changed_lines, random.Random(case_seed))
            versions[name] = (changed, changed_lines)
        if not shot_counter:
            for version, _ in versions.values():
                del version["shot_counter"]
        baseline = _differences(*versions[""])
        honest_any += bool(baseline)
        honest_by.update(check for check, _ in baseline)
        for name in SCENARIOS:
            new = _differences(*versions[name]) - baseline
            caught[name] += bool(new)
            by[name].update({check if check != "stock" else "stock " + item for check, item in new})
    return {"drinks_per_shift": drinks, "shifts": shifts, "shot_counter": shot_counter,
            "honest": {"shifts_with_any_difference": honest_any / shifts,
                       "by_check": {k: v / shifts for k, v in sorted(honest_by.items())}},
            "scenarios": {name: {"caught": caught[name] / shifts,
                                 "by": {k: v / shifts for k, v in sorted(by[name].items())}} for name in SCENARIOS}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--shifts", type=int, default=2000)
    parser.add_argument("--drinks", type=int, nargs="+", default=[50, 150, 300])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    results = []
    for drinks in args.drinks:
        for counter in (True, False):
            tolerances = calibrate(drinks, args.shifts, seed=1)
            result = run(tolerances, drinks, args.shifts, seed=3, shot_counter=counter)
            results.append({**result, "tolerances": tolerances})
    if args.output:
        args.output.write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    print(f"{'case':32}" + "".join(f"{r['drinks_per_shift']:>5}{'+ctr' if r['shot_counter'] else '    '}"
                                   for r in results))
    print(f"{'honest shift flagged (false alarm)':32}" + "".join(
        f"{r['honest']['shifts_with_any_difference']:>8.0%} " for r in results))
    for name in SCENARIOS:
        print(f"{name:32}" + "".join(f"{r['scenarios'][name]['caught']:>8.0%} " for r in results))


if __name__ == "__main__":
    main()
