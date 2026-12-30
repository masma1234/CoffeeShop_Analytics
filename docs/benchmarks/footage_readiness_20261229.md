# Footage-readiness measurements, 29 December 2026

Every number here comes from public photos, synthetic data or simulation.
**Nothing was measured on cafe footage.** None of it is cafe accuracy.

Hardware: Windows 11, NVIDIA RTX 3050 6 GB laptop GPU (driver 610.60).
Model: `PekingU/rtdetr_v2_r18vd` revision `5650961749fa93567c0d46fc7f43ea4f9e914107`,
weights SHA-256 `d18309d0d7ea57048138885c4c6ecfcb1e24506fc6153b94ad484f8ab62c7115`.
Photos: the frozen 600-image COCO subset (300 calibration, 300 test). The test
split had already been used to compare three models, so it is a public reference,
not a fresh held-out set. Raw outputs are under `var/pilot-fixes-20261229/`
(ignored by Git).

## Locked CUDA runtime

`requirements-lock-cuda-windows.txt`: torch 2.13.0+cu126, torchvision 0.28.0+cu126,
transformers 5.25.0, no Ultralytics. The baseline, size sweep, miss analysis,
parity failure and soak below ran with transformers 5.23.0, the version locked
before the dependency patch of 29 December. Under 5.25.0 the 512 px predictions
on all clean, dim and blur photos are identical, and the parity result is the same.

`scripts/benchmark_public.py` (the baseline and size sweep below) also needs
`torchmetrics==1.9.0` and `faster-coco-eval==1.8.0`, which are not in the lock.
The application does not use them.

### 30-image parity check: failed as first specified, passes under the revised rule

`scripts/verify_gpu_parity.py` compares the application's detector worker (FP16)
with the 16 November FP16 predictions (torch 2.9.0+cu128, transformers 4.57.6).

| Measure | Result | Criterion |
|---|---:|---|
| Matched detections | 61 of 61, none missing or extra | 0 unmatched |
| Largest score difference | 0.0024 | at most 0.01 |
| Lowest box IoU | 0.9737 | at least 0.99 |
| Largest coordinate difference | 0.5 px | recorded |

The check **fails** on box IoU. The lowest box is a bottle about 19 by 50 pixels
whose edges moved by 0.2 to 0.3 px, about one FP16 step at that coordinate. The
first run is a recorded failure (`var/pilot-fixes-20261229/gpu-parity-fp16/`).

On 29 December the owner accepted that box and set the rule: a box passes with IoU
of at least 0.99, **or** with every edge within 0.5 px. Score and unmatched
criteria are unchanged. The rerun matches 61 of 61, passes one box on edge
tolerance, and passes. The 17 November CPU parity result does not cover CUDA.

## Public baseline reproduction (512 px)

The original torch 2.9 environment no longer exists, so the run uses the locked
stack. Person, bottle and cup counts on clean calibration and test photos are
identical to 16 November; test mAP50-95 is 0.4622 (was 0.4625). The only count
difference is in the synthetic dim-light stress set: cup true positives 56 (was 58).

To find the cause, unchanged commit `3f31343` ran the benchmark twice in the same
CUDA environment as this branch. Its predictions for all 600 clean, 300 dim and
300 blur photos are identical between the two runs and identical to this branch.
Against the 16 November files, `3f31343` itself differs on 597 clean, 298 dim and
297 blur photos, with the same mAP50-95 and dim-light cup figures as this branch.
**The differences do not come from this branch.** They come from the environment
(torch 2.9.0+cu128 and transformers 4.57.6 then) or from benchmark script edits
made before `3f31343`. The benchmark script first entered Git in that commit, two
days after the 16 November run, so these two causes cannot be separated.

Test split, thresholds 0.55 / 0.45 / 0.55:

| Class | TP | FP | FN | Precision | Recall |
|---|---:|---:|---:|---:|---:|
| person | 421 | 62 | 134 | 0.872 | 0.759 |
| bottle | 134 | 54 | 108 | 0.713 | 0.554 |
| cup | 69 | 21 | 95 | 0.767 | 0.421 |

## Why the 95 cups were missed

`scripts/analyze_misses.py`, sizes in source pixels (small under 32x32, large from 96x96).

| Cause | Small | Medium | Large | Total |
|---|---:|---:|---:|---:|
| Correct box scored below 0.55 | 37 | 33 | 7 | 77 |
| Poorly localized (IoU 0.1 to 0.5) | 9 | 1 | 0 | 10 |
| No candidate at all | 8 | 0 | 0 | 8 |

Most misses are a scoring problem rather than an unseen object, which is what the
tracker's low-score second pass addresses. Counting only proposals of 0.1 or more
(what the second pass can use) gives 73, 11 and 11.

Score of the best correct box for each cup that only the threshold rejected
(512 px, `analyze_misses.py`):

| Split | Cups | Below 0.1 | 0.1 to 0.2 | 0.2 to 0.3 | 0.3 to 0.4 | 0.4 to 0.55 | Median |
|---|---:|---:|---:|---:|---:|---:|---:|
| Test | 77 | 4 | 16 | 14 | 17 | 26 | 0.34 |
| Calibration | 52 | 6 | 13 | 4 | 12 | 17 | 0.32 |

Lowering the cup threshold recovers some of them at a high price. Calibration
split, 512 px:

| Cup threshold | 0.55 | 0.50 | 0.45 | 0.40 | 0.30 | 0.20 | 0.10 |
|---|---:|---:|---:|---:|---:|---:|---:|
| True positives | 58 | 61 | 65 | 75 | 87 | 91 | 104 |
| False positives | 31 | 41 | 73 | 117 | 230 | 585 | 2036 |
| F1 | 0.545 | 0.540 | 0.496 | 0.475 | 0.395 | 0.228 | 0.092 |

This is diagnosis only: no threshold changed. 0.55 has the best F1 of these on
the calibration split, and any new threshold must be selected there too.

## Input size

Chosen on the calibration split only. Fixed thresholds 0.55/0.45/0.55:

| Size | mAP50-95 | Cup TP / FP | Cup recall | p95 inference ms |
|---|---:|---:|---:|---:|
| 512 | 0.474 | 58 / 31 | 0.468 | 36.4 |
| 640 | 0.530 | 69 / 35 | 0.556 | 37.5 |
| 800 | 0.514 | 64 / 33 | 0.516 | 51.8 |

640 px was chosen and scored once on the test split: mAP50-95 0.507 against 0.462
at 512. With each size's own calibration-selected thresholds (640 px: person 0.65,
bottle 0.50, cup 0.60) test cup true positives are 69 at both sizes, with 20 false
positives against 21. With the 512 thresholds, 640 px finds 77 cups with 30 false
positives (recall 0.470 against 0.421, precision 0.720 against 0.767).

The shipped default stays 512 px, because its thresholds are the recorded ones.
640 px is the setting to try first on cafe validation footage.

### Counter crop, and speed on this laptop

A counter crop adds a second detector pass over part of the frame. COCO photos
have no counter, so the crop measured here is a **proxy**: the central 60 % of
width and height, fixed before any result, merged with the full frame as the
application does it. Calibration split only; the test split was not scored again.

| Setup | Thresholds person / bottle / cup | mAP50-95 | Cup TP / FP | Cup F1 |
|---|---|---:|---:|---:|
| 512 | 0.55 / 0.45 / 0.55 | 0.474 | 58 / 31 | 0.545 |
| 640 | 0.65 / 0.50 / 0.60 | 0.530 | 65 / 22 | 0.616 |
| 512 plus crop | 0.55 / 0.50 / 0.60 | not comparable | 60 / 25 | 0.574 |

mAP needs every low-score proposal, and at that floor the crop merge passes the
score of a box cut by the crop edge to any larger box around it. The application
merges only boxes already above their thresholds, as the cup columns do.

Speed: the soak clip offered at 20 fps for 3 minutes per setup, above every rate
reached, each with its thresholds above.

| Setup | Processed fps | Frame to stored p50 / p95 ms | Detector p50 / p95 ms | GPU MiB |
|---|---:|---:|---:|---:|
| 512 | 13.5, repeat 12.0 | 97 / 122, repeat 107 / 139 | 52 / 60, repeat 59 / 72 | 227 |
| 640 | 10.3 | 118 / 178 | 67 / 109 | 273 |
| 512 plus crop | 7.7 | 151 / 195 | 103 / 139 | 227 |

The laptop had 0.55 to 2.0 GB of RAM free and 16 to 40 % CPU before each run, and
two runs of 512 differ by 11 % in rate. A first round offered 60 fps and measured
about half these rates. The extra decoding and a busier machine were not
separated, so it is not used. Load also varied between these runs, so compare the
setups only approximately: in detector time 640 costs about 8 to 15 ms more than
512, and a crop nearly doubles it. In this proxy 640 has the higher cup F1 and is
faster than the crop. A real counter crop must be drawn and measured on the cafe
camera.

## Ledger growth

Synthetic frames with 14 tracks, same input for both versions.

| Version | KiB per processed frame | 12 h per camera at 5 fps |
|---|---:|---:|
| Before (schema 2) | 16.2 | 3.25 GiB |
| After (schema 3) | 5.9 | 1.22 GiB |

A migrated schema 2 database ends at 7.9 KiB per frame. Its daily report, table
status, visible products and exported frames match the old code; the export gained
a `reliable` field.

### Why the soak stored 14.4 KiB per frame, not 5.9

Both figures are right for their scene: the 5.9 KiB test had 14 tracks, the soak
clip about 33. A stored track costs about 320 bytes, so size follows the number
of objects in view.

| Part of the soak database (757 MB, 51,363 frames) | MB | Share |
|---|---:|---:|
| `observations` payload (33.2 tracks per frame) | 560 | 74 % |
| `events` payload (54,512, noisy because of the synthetic clip) | 32 | 4 % |
| `occupancy`, `frames`, inventory, alerts, health payloads | 33 | 4 % |
| Four secondary indexes and `heads_seq` | 30 | 4 % |
| Unique `(kind, id)` index, row columns, `heads`, page slack | about 100 | 13 % |

Nothing was changed. 18 % of stored tracks are missed-detection carries that
status and exports read, unconfirmed tracks are 1.5 %, and key names are half of
each track. Rounding floats would save 11 % of `observations` but change stored
values. Per 12-hour day per camera:

| Scene | 5 fps | 13.8 fps (rate reached in the soak) |
|---|---:|---:|
| 14 tracks | 1.3 GB | 3.6 GB |
| 33 tracks | 3.2 GB | 8.8 GB |

## Tracking metrics

IDF1, HOTA, DetA, AssA and identity switches agree with TrackEval 1.3.0 to nine
decimals on three recorded cases (`tests/data/tracking_reference.json`).

## Training script smoke run

`scripts/train_rtdetr.py` trained the pretrained checkpoint for one epoch on four
generated images at 640 px, batch 2, frozen backbone, then resumed for a second.
Peak allocated GPU memory 674 MiB. This shows the path runs; its scores mean
nothing. On CPU, a resumed run reproduces an uninterrupted one exactly. CUDA
training is not bit-for-bit deterministic. The script refuses to run when the
benchmark manifest is missing, unless `--allow-unchecked-benchmark` is given.

## Tracking under missed detections (synthetic)

`scripts/simulate_misses.py --trials 100 --seed 42`, 10 fps, exact boxes, no false
positives, **one object per scene**. "Bursty" misses come in runs of 4 frames on
average. Before is commit `3f31343`; final is this branch.

| Misses | Detector recall | Entry recall before | after | Cup transfer before | after |
|---|---:|---:|---:|---:|---:|
| independent | 1.00 | 1.00 | 1.00 | 0.00 | 1.00 |
| independent | 0.90 | 0.29 | 1.00 | 0.00 | 1.00 |
| independent | 0.76 | 0.06 | 1.00 | 0.00 | 0.91 |
| independent | 0.60 | 0.01 | 1.00 | 0.00 | 0.32 |
| independent | 0.42 | 0.00 | 0.98 | 0.00 | 0.00 |
| bursty | 1.00 | 1.00 | 1.00 | 0.00 | 1.00 |
| bursty | 0.90 | 0.67 | 0.95 | 0.00 | 0.91 |
| bursty | 0.76 | 0.30 | 0.86 | 0.00 | 0.80 |
| bursty | 0.60 | 0.09 | 0.80 | 0.00 | 0.58 |
| bursty | 0.42 | 0.00 | 0.77 | 0.00 | 0.18 |

No false exits in any row. At the measured public-photo cup recall of 0.42, expect
few transfers to be recorded at all.

An intermediate version widened the matching gate with the time a track had been
unseen. It scored higher on bursty cup transfer (0.96 against 0.80 at recall
0.76) and was rejected: it gave a vanished object's identity to a different object
appearing elsewhere, which records an event that did not happen. Of 46 transfers
it recovered that the final gate loses (recalls 0.76 and 0.60), 45 had three or
more consecutive misses while the cup moved. These scenes hold one object, so they
show the cost of a tight gate and not the false handoffs of a wide one.

## How often the doubt rule fires

A person box below the confirmation threshold now casts doubt on table, counter
and pickup zones and on door lines (crossings are never suppressed). The soak
clip was replayed once, all 900 frames, with a door line added at x=920:

| Marked uncertain | Frames |
|---|---:|
| Table zone | 1 of 900 |
| Counter zone | 414 of 900 |
| Door line | 270 of 900 |
| Any of the three | 628 of 900 |
| Frame with at least one borderline person box | 900 of 900 |

Traffic reporting leaves intervals with an uncertain door line out of observed
time, so on a scene like this it would cover far less of the day. The clip is one
crowded public photo with a moving patch, so these shares are not a cafe rate.
Check them on validation footage before relying on door counts or coverage.

## Tests and container checks

Code at commit `43e9d7d`, run locally.

| Profile | Result |
|---|---|
| Windows video, `scripts/check_quality.py` | 9 of 9 checks; 305 passed, none skipped; 88 % coverage |
| Windows CUDA environment, `unittest` | 305 run, 2 skipped (YOLO-only) |
| Clean local clone, Windows video environment | 305 passed |
| Linux video image (`Dockerfile`, `video-test`) | 305 run, none skipped; egress check passed |
| Linux RT-DETR image (`Dockerfile.permissive`, `test`) | 9 of 9 checks; 303 passed, 2 skipped (YOLO-only); 88 % coverage |
| RT-DETR runtime image, `scripts/verify_container.py` | passed: non-root, read-only root, authenticated health, no outbound network; no `ffmpeg` |

The CCTV-style clip tests need the `ffmpeg` program. Both test images now install
it, so no profile above skips them; the runtime image does not. CI's CPU jobs
still skip those three tests because they have no PyAV.

The first run of the RT-DETR image check on this branch failed: `mypy` rejected an
untyped list added with the private-memory sampler. It is fixed in `8ba3ef0`.

On GitHub, [run 52644795341](https://github.com/masma1234/CoffeeShop_Analytics/actions/runs/52644795341) on `8273e42` passed all four test jobs. Its
image job failed only for the missing root LICENSE; per-job results are in the
[release gates](../../GITHUB_READINESS.md).

## Windows CUDA environment audit, 29 December

`pip-audit` 2.10.1 on the installed packages, run from a separate environment.

| Environment | Known vulnerabilities |
|---|---|
| Built from the updated lock | pillow 13.0.0, CVE-2026-137940; no fixed version listed |
| Built from the old lock | the same, and transformers 5.23.0, CVE-2026-145808, fixed in 5.25.0 |

`pip-audit` cannot look up the `+cu126` builds of torch and torchvision, so their
base versions 2.13.0 and 0.28.0 were audited separately: none found. **Not
covered:** the NVIDIA libraries bundled in the torch wheels, other native code
inside wheels, and the Python interpreter. The Windows environment runs Python
3.13.2; update it to 3.13.17, the newest 3.13 release with a python.org Windows
installer. The Linux image pins 3.13.18, which is published as source only, so its
further security fixes have no Windows installer
([3.13.18 release notes](https://www.python.org/downloads/release/python-31318/),
checked 30 December 2026).

## Soak test, 62 minutes

`scripts/soak_test.py`, commit `da37ee8`, CUDA FP16 at 512 px, every frame
processed, laptop on mains power. Input: a 60 s 1280x720 clip looped at 15 fps,
made from one public photo with a moving patch and light noise (about 33 tracks).
No camera or network was involved.

| Measure | Result |
|---|---:|
| Frames offered / processed / dropped | 55800 / 51363 / 4437 (8.0 %) |
| End-to-end frames per second | 13.8 of 15 |
| Latency, frame offered to stored, p50 / p95 / max | 103 / 136 / 1840 ms |
| Working set, peak (first minute) / minutes 11 to 45 / end | 1.19 GB / 0.34 GB / 0.53 GB |
| GPU memory, device peak | 227 MiB |
| Database growth | 757 MB, 14.4 KiB per processed frame |
| Errors in the log | none |

Speed and latency did not degrade as the database grew. The memory figure is the
Windows working set, which the system trims while the model stays loaded. Private
and committed memory were not measured in this run (the next one measures private
memory), and it is not a RAM requirement (a 2-minute trial peaked at 1.95 GB). **The laptop did not sustain 15 fps with this scene**; sample at a lower
rate. At this scene density storage is about 3 GiB per 12 hours at 5 fps and
8 GiB at the rate measured here.

## Private memory, 60-minute soak

`scripts/soak_test.py`, commit `49c0968`, same clip and settings, transformers
5.25.0. The rule was fixed before the run: median private bytes per minute, first
15 minutes dropped, least-squares slope.

| Process | First kept minute | Last minute | Slope |
|---|---:|---:|---:|
| Application (parent) | 1192 MB | 1193 MB | +1.5 MB per hour |
| Detector worker | 3446 MB | 3446 MB | +0.5 MB per hour |

No growth worth noting over this hour, **but the run did not keep up: it reached
8.0 of 15 frames per second and dropped 46 % of the frames.** The result therefore
covers about 28,900 processed frames, not an hour at the offered rate. One hour
does not rule out a slow leak across days. Private memory is committed, not resident, but plan for this much:
the working set the system reports after trimming is far smaller.

| Also measured | Result |
|---|---:|
| Frames offered / processed / dropped | 54000 / 28909 / 25091 (46 %) |
| End-to-end frames per second | 8.0 of 15 |
| Latency, frame offered to stored, p50 / p95 / max | 148 / 228 / 3817 ms |
| GPU memory, device peak | 234 MiB |
| Database growth | 404 MB, 14.0 KiB per processed frame |
| Errors in the log | none |

This run was slower than the 13.8 fps soak above. The machine was loaded (1.6 GB
of RAM free at the start, 0.7 GB at the end, 44 to 70 % CPU, mostly other
containers), and every stage slowed, including the CPU-only ones: detector p50 77
against 52 ms, storage p95 38 against 13 ms. The 3-minute 512 runs under
[input size](#counter-crop-and-speed-on-this-laptop) used the same code and
transformers afterwards and reached detector p50 52 to 59 ms, so load is the
likely cause. Repeat on the café machine, with nothing else running, before
sizing it.
