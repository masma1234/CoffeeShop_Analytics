# End-of-shift check without a camera

It compares what was recorded (till tickets and counter tokens) with what is left (cash, stock
and the machine's shot counter). **A difference is a question, not proof.** It names nobody,
accuses nobody and must never be used to deduct pay.

## Rules at the counter

1. The barista makes nothing without a printed till ticket, or a token the waiter bought at the counter.
2. Every order has a table number. The table stays open in the till until it is paid.
3. Every payment gets a receipt. On the terrace you may take payment when ordering.
4. Calibration shots, spills and remakes, staff drinks and free drinks go in the log with a reason.
5. Voids and refunds need a manager.
6. Merchandise: one sample on display, stock behind the counter, counted daily.

## At shift end

1. One person counts the cash **before** anyone looks at the till total.
2. Weigh the coffee; count cups, cans, bottles and merchandise; measure milk.
3. Count the tokens in the barista's box. Read the shot counter if the machine or grinder has one.
4. Export the till lines as CSV and fill in the shift file.

Run:

    python -m coffee_ops shift-check --shift shift.json --pos till.csv

## Files

Till export columns: `order_id, line_id, sku, quantity, payment_status` (paid, pending,
cancelled, refunded). Optional: `revision, payment_method` (cash or card), `receipt_no, table,
takeaway` (yes), `manager_approved` (yes). Other columns are ignored. Staff names are not needed.

Money is in whole minor units (for example millimes or cents).

Shift file:

```json
{
  "shift_id": "2027-01-15-morning",
  "menu": {
    "espresso": {"price": 2500, "uses": {"coffee_g": 9, "shots": 1}, "takeaway_uses": {"takeaway_cups": 1}},
    "cola": {"price": 3000, "uses": {"cans": 1}}
  },
  "tolerances": {"coffee_g": {"fixed": 30}, "cash": {"fixed": 500}, "takeaway_cups": {"fixed": 2}},
  "cash": {"opening_float": 100000, "counted": 342500, "paid_out": 0, "card_terminal_total": 0},
  "tokens": {"sold": {"espresso": 20}, "in_box": {"espresso": 20}},
  "stock": {"coffee_g": {"opening": 5000, "received": 0, "closing": 3900},
            "cans": {"opening": 96, "received": 24, "closing": 101}},
  "shot_counter": {"start": 1200, "end": 1322},
  "log": [{"kind": "calibration", "uses": {"coffee_g": 36, "shots": 4}, "reason": "opening dial-in"},
          {"kind": "free", "sku": "espresso", "quantity": 1, "reason": "wrong order"}]
}
```

A tolerance is the difference you accept without asking. Set it from your first weeks of honest
shifts. Anything not counted is listed under `not_checked`; it is never treated as zero.

## What the simulation says

`python scripts/simulate_shifts.py` (2000 simulated shifts per column; **every number in the
model is invented**: dose spread, scale error, wrong change, unlogged remakes 1%). Tolerances
were set on one set of shifts and the table was measured on another, all with a shot counter.
**These rates are not predictions for your café.** Results, with and without the counter:
`docs/benchmarks/shift_simulation.json`.

"Flagged" means that any check reports a difference the honest version of the same shift did
not have. It does not mean the tool says what happened.

| Case | Check that flags it | 50 drinks | 150 | 300 |
|---|---|---|---|---|
| Honest shift flagged (false alarm) | any | 8% | 9% | 10% |
| Cancelled after payment, no manager | void without manager | 100% | 100% | 100% |
| Merchandise missing | merchandise count | 100% | 100% | 100% |
| Can or bottle sold without a ticket | can count | 98% | 98% | 98% |
| Table left unpaid | open table in the till | 98% | 98% | 98% |
| Waiter and barista together (5 coffees, 3 cans) | can count; coffee weight and shot counter | 100% | 100% | 99% |
| 3 coffees without a ticket | coffee weight, shot counter | 51% | 25% | 17% |
| 1 latte given to a friend | milk, coffee weight, shot counter | 31% | 18% | 13% |
| 1 latte honestly spilt, not logged | milk, coffee weight, shot counter | 31% | 18% | 13% |
| 1 latte honestly spilt and logged | none needed | 0% | 0% | 0% |
| 1 espresso without a ticket | coffee weight, shot counter | 5% | 4% | 3% |
| Unpaid table hidden by a manager-approved void | coffee weight, shot counter, milk | 15% | 9% | 9% |
| Waiter and barista selling their own supplies | none | 0% | 0% | 0% |

The token and receipt checks are tested case by case (`tests/test_shift.py`) but are not part
of this simulation.

- A catch on coffee weight or shots is weak: one drink hides inside normal waste, and more
  drinks per shift hide more. Shorter shifts and logging every remake help.
- A latte given away and a latte honestly spilt give the same numbers. The tool cannot tell
  them apart, which is why a difference is only a question.
- The waiter-and-barista case is caught mostly by the can count, not by the coffee.
- **Nothing reliably catches one espresso without a ticket**: it is flagged less often (3 to 5%)
  than an honest shift is flagged for something else (8 to 10%).
- **Nothing catches**: drinks sold from supplies the staff bring themselves, and an approval
  given by a manager who is part of it. Only a person watching, or customers expecting a
  receipt, helps there.
- The shot counter added little here, because honest remakes move it too.

## Tell the staff before you start

Give this to everyone who works a shift:

> From [date], each shift is checked at the end: till tickets, tokens, cash and stock are
> compared. Make nothing without a ticket or token. Write every spill, remake, staff drink and
> free drink in the log with the reason: an honest note is never a problem. A difference means we
> recount and ask what happened, together. It is not an accusation, and no money is taken from
> anyone's pay because of it. You can see the figures for your shift and add your explanation.

Check what your country requires before introducing staff monitoring (not checked yet).
