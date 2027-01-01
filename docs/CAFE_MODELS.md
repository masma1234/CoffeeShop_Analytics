# Café counting models (measured 2027-01-01)

**Nothing here measures accuracy in your café.** The public test set does not look like a
fixed café camera, and its labels have not been checked by a person on your side.

Full numbers, thresholds and weight hashes: `docs/benchmarks/cafe_models_v1.json`.

## Models compared

| Model | Licence | Pretrained on | Input |
|---|---|---|---|
| RT-DETRv2-R18 (current app) | Apache 2.0 | COCO | 512; two-pass adds drinks at 960 |
| D-FINE-S | Apache 2.0 | COCO | 512 and 640 |
| RF-DETR Small / Medium | Apache 2.0 | COCO, after **Objects365** pretraining (arXiv 2511.09554) | 512 / 576 |
| D-FINE-S fine-tuned here | see above | COCO, then Open Images café pictures | 640 |

Objects365 is listed as non-commercial. We never train on it. Whether you accept a model
whose authors pretrained on it is your decision; it is why only D-FINE-S was fine-tuned.

## Public test set

163 test images, thresholds chosen on 59 validation images, boxes matched at IoU 0.5.
See `docs/CAFE_DATASETS.md` for the set.

### How false boxes are judged

Open Images labels only some classes on each picture, so an unmatched box is counted as
false only when somebody checked for that class. Two rules are reported:

- **by class**: a `cup` box is false only if cups were checked on that picture.
- **by group**: a `cup` box is false if any drink label was checked.

Both are imperfect. The fine-tuned model answers `drink` or `food`, not `cup` or `pizza`, so
by class judges it more strictly than the pretrained models. By group is harsh on every
model: a real but unlabelled mug counts as false when somebody checked only bottles. **The
group rule was added after the first test scores had been seen.** Recall is the same under
both rules at the same threshold; the thresholds differ because they are chosen under each.

### Precision / recall, judged by class (pretrained models only)

| Model | Person | Table | Drink | Food | Count error per image, person | Median ms | Peak PyTorch MiB |
|---|---|---|---|---|---|---|---|
| RT-DETRv2, app thresholds | .838 / .737 | .469 / .792 | .493 / .335 | .905 / .320 | .40 | 41 | 79 |
| RT-DETRv2, validation thresholds | .866 / .698 | .831 / .655 | .766 / .302 | .866 / .401 | .41 | 41 | 79 |
| RT-DETRv2 two-pass, validation thresholds | .866 / .698 | .831 / .655 | .665 / .325 | .866 / .401 | .41 | 109 | 79 |
| RT-DETRv2 two-pass, app thresholds | .838 / .737 | .469 / .792 | .473 / .308 | .905 / .320 | .40 | 109 | 79 |
| D-FINE-S 512 | .833 / .772 | .849 / .695 | .738 / .313 | .902 / .482 | .37 | 49 | 59 |
| RF-DETR Small | .873 / .797 | .679 / .788 | .715 / .338 | .814 / .554 | .28 | 36 | 390 |
| RF-DETR Medium | .866 / .806 | .780 / .752 | .755 / .356 | .924 / .437 | .23 | 44 | 397 |

### Precision / recall, judged by group (all models)

| Model | Person | Table | Drink | Plate | Food |
|---|---|---|---|---|---|
| RT-DETRv2 512 | .866 / .698 | .831 / .655 | .608 / .287 | cannot | .457 / .320 |
| RT-DETRv2 two-pass, app thresholds | .838 / .737 | .469 / .792 | .321 / .308 | cannot | .457 / .320 |
| RT-DETRv2 two-pass, validation thresholds | .866 / .698 | .831 / .655 | .393 / .325 | cannot | .457 / .320 |
| D-FINE-S 512 | .833 / .772 | .849 / .695 | .602 / .273 | cannot | .562 / .184 |
| D-FINE-S 640 | .844 / .767 | .891 / .650 | .629 / .277 | cannot | .556 / .095 |
| RF-DETR Small | .873 / .797 | .679 / .788 | .604 / .279 | cannot | .508 / .296 |
| RF-DETR Medium | .866 / .806 | .780 / .752 | .579 / .290 | cannot | .717 / .205 |
| D-FINE-S fine-tuned 640 | .814 / .737 | .898 / .783 | .542 / .300 | .644 / .690 | .502 / .384 |

Speed and memory are not like for like: RT-DETRv2 and D-FINE-S ran in float16, RF-DETR in
float32 (library default, no optimised export). Memory is the peak PyTorch allocation, not
total GPU use.

The app reports food as not available in two-pass mode; its food figures here are what the
boxes would score.

COCO has no plate class. Only the fine-tuned model can find plates (42 plates in the test set).
COCO models can name only ten kinds of food; the labels cover all food.

### False boxes per image

Validation thresholds.

| Model | Person | Table | Drink, by class | Food, by class | Drink, by group | Food, by group | Plate |
|---|---|---|---|---|---|---|---|
| RT-DETRv2 512 | 0.15 | 0.18 | 0.29 | 0.16 | 0.59 | 0.98 | - |
| RT-DETRv2 two-pass | 0.15 | 0.18 | 0.52 | 0.16 | 1.60 | 0.98 | - |
| D-FINE-S 512 | 0.22 | 0.17 | 0.36 | 0.13 | 0.58 | 0.37 | - |
| D-FINE-S 640 | 0.20 | 0.11 | 0.64 | 0.37 | 0.52 | 0.20 | - |
| RF-DETR Small | 0.17 | 0.52 | 0.43 | 0.33 | 0.58 | 0.74 | - |
| RF-DETR Medium | 0.18 | 0.29 | 0.37 | 0.09 | 0.67 | 0.21 | - |
| D-FINE-S fine-tuned 640 | 0.24 | 0.12 | 0.81 | 0.98 | 0.81 | 0.98 | 0.10 |

At the app's own thresholds the two-pass mode draws 1.09 false drink boxes per image by class
(2.08 by group) and 1.25 false table boxes.

### What is beyond chance

Paired bootstrap over the test images (2000 resamples), 95% interval of the F1 difference.

Judged by class, against RT-DETRv2: RF-DETR Small and Medium are better on person, D-FINE-S
and RF-DETR Small are better on food. **No pretrained model's drink or table difference excludes zero.**

Judged by group, fine-tuned against base D-FINE-S 512:

| | F1 base | F1 fine-tuned | 95% interval of difference |
|---|---|---|---|
| Person | .801 | .774 | -.063 to +.006 |
| Table | .764 | .837 | +.029 to +.117 |
| Drink | .376 | .386 | -.034 to +.046 |
| Food | .277 | .435 | +.088 to +.226 |

Judged by class the same fine-tuned model is **worse** on drink (-.128 to -.014) and food
(-.248 to -.140), because that rule judges the COCO model more leniently.

### Why drinks are missed

337 of the 520 labelled drinks are less than 10% of the picture height. Recall on those was
8 to 12% for the pretrained models at their thresholds.

## Smoothing

With `--drinks-at-960` (off by default) the app also reports `people_smoothed` and
`drinks_smoothed`, the median of the last second, and writes them on the annotated video.
Food is not available in that mode.

## Proposed targets

These are proposals.

| Target | Best result on the public set | Verdict |
|---|---|---|
| Drink precision and recall 85% | precision .766 at most, recall .356 at most | **Fail** |
| Table empty/occupied 95% | not measurable on single pictures | see the owner report |
| Exact people per table 85% | not measurable without table zones | see the owner report |

## The fine-tune

- Data: 2314 Open Images train pictures with a table and something served, on which somebody
  checked for drinks. Authors and near-copies of the test and validation sets are removed.
- 10 348 boxes that nobody had checked were added by base D-FINE-S, so that unlabelled cups
  and people are less often learned as background. No person checked these boxes. Plates
  cannot be added this way.
- 20 epochs, backbone frozen, about 5 minutes per epoch, 1.3 GB GPU memory. Epoch 17 was
  kept (validation mAP50-95 0.387). The test images played no part.
- Rule set before the test run: adopt only if drinks improve and person does not get worse.
- **Result: not adopted.** Drinks did not improve under either judging rule. It is better
  for tables and plates; keep that in mind once your own footage is labelled.

Likely reasons, not verified: the added boxes repeat the base model's misses, and most drinks
are only a few pixels tall.

## Decision

Keep RT-DETRv2-R18 in the app for now. No detector tested here counts drinks well enough.
RF-DETR is measurably better on people; whether to use a model pretrained on Objects365 is
the owner's decision. The next useful step is labelled footage from your own camera
(`docs/CAPTURE_GUIDE.md`).

## Reproduce

    python scripts/cafe_testset.py predict --manifest <testset>/manifest.json --model dfine-small --revision f79e65b5fbb33ceb9d3ebba042955d7410c608f8 --output dfine.json
    python scripts/cafe_testset.py score --manifest <testset>/manifest.json --predictions dfine.json > dfine.score.json
    python scripts/cafe_testset.py score --manifest <testset>/manifest.json --predictions dfine.json --by-group
    python scripts/cafe_testset.py prepare-train --csv <csv> --train-csv <train csv> --testset <testset>/manifest.json --output <new folder> --thresholds dfine.score.json --revision f79e65b5fbb33ceb9d3ebba042955d7410c608f8
    python scripts/train_rtdetr.py --data <new folder>/manifest.json --checkpoint <D-FINE-S folder> --output <run folder> --batch 4

RF-DETR needs `rfdetr` 1.14.3 in its own environment and the published weights. The
bootstrap script is not in the repository.
