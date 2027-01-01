# Datasets for café counting (checked 2027-01-01)

Goal: people, tables, cups, glasses, bottles, plates and food, seen from high café camera angles.
No set found here meets the camera-angle goal. **Nothing below measures accuracy in a café.**

Scores are 1 (poor) to 5 (good), given by Claude after looking at 50 random images with their
labels drawn on them. They are a judgement, not a measurement.

| Set | Licence and origin | Inspected | Angle | Labels | Food | Verdict |
|---|---|---|---|---|---|---|
| Open Images V7, café-like part of validation and test | Annotations CC BY 4.0; images listed CC BY 2.0 (Flickr), no warranty from Google | 50 | 1 | 3 | 4 | **Use** |
| Taventra (GitHub) | Images CC BY 2.0 / 4.0 per `ATTRIBUTION.csv`; **no licence for the project's own labels**; labels reviewed by AI only | 50 | 2 | 4 | 2 | Reject |
| SENUS (Roboflow `b-harald/senus`) | Listed CC BY 4.0; image origin not stated; ceiling cameras per a third-party config; classes are customer, staff, dirty table | no | unverified | unverified | none | Needs your Roboflow account |
| Roboflow "AI Smart Restaurant Surveillance" | Listed CC BY 4.0; origin unclear | no | unverified | unverified | unverified | Blocked (HTTP 403), needs account |
| Roboflow "Restaurant Tables" | Listed CC BY 4.0; origin unclear | no | unverified | unverified | unverified | Blocked (HTTP 403), needs account |
| Clemson Cafeteria | Overhead cameras; no licence found | no | unverified | unverified | unverified | Reject |
| PUST Cafeteria Food (Mendeley) | Listed CC BY 4.0; hand-held phone photos, no people or tables | no | - | - | - | Not useful |
| Café (dk-kim) | No licence | - | - | - | - | Never train on it |
| Objects365 | Listed non-commercial | - | - | - | - | Never train on it |

## What the Open Images inspection showed

- None of the 50 pictures looks like a fixed, high café camera. Most are hand-held close-ups.
- Boxes that exist sit on the right object. Many glasses and most plates have no box.
  Unchecked classes are therefore not judged: an unmatched detection is counted as false only
  when someone checked that class on that image.
- A few pictures are not cafés (perfume bottles, a laboratory, a card table, a market stall).
  They are left in; remove them when you check the labels.

## The fixed test set

`docs/benchmarks/cafe_public_testset_v1.json` lists every image with its hash, author,
licence and labels: **163 test** and **59 validation** images. Test images are never used for
training or tuning. Validation images share no author and no near-copy with test images.
Labels have **not** been checked by a person on your side yet.

Rebuild (label files from the Open Images download page, images stay outside Git):

    python scripts/cafe_testset.py prepare --csv <csv folder> --output <new folder> --test 500 --val 200

Only 163 test and 62 validation pictures in Open Images show a table with something served,
so the requested 500 and 200 are not reached.

## Duplicates

Within Open Images: near-identical pictures removed by a 64-bit difference hash, and authors
are not shared between test and validation. No second set is used, so there is nothing to
deduplicate across sets. Overlap with the COCO pictures that the models were pretrained on
(also Flickr) has not been ruled out.
