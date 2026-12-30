"""HOTA, IDF1 and identity switches, following TrackEval's definitions.

A sequence is a list of frames: (truth, predictions), each a list of (track_id, box).
tests/data/tracking_reference.json holds TrackEval's own results for comparison.
"""
from __future__ import annotations

import numpy as np
from scipy.optimize import linear_sum_assignment

from .tracker import iou

ALPHAS = np.arange(0.05, 0.99, 0.05)
EPS = np.finfo(float).eps


def sequence_stats(frames: list) -> dict:
    """Additive counts for one recording; combine() pools recordings."""
    gids = {g: i for i, g in enumerate(dict.fromkeys(tid for truth, _ in frames for tid, _ in truth))}
    pids = {p: i for i, p in enumerate(dict.fromkeys(tid for _, pred in frames for tid, _ in pred))}
    rows = []
    for truth, pred in frames:
        similarity = np.array([[iou(tuple(a), tuple(b)) for _, b in pred] for _, a in truth],
                              dtype=float).reshape(len(truth), len(pred))
        rows.append((np.array([gids[t] for t, _ in truth], dtype=int),
                     np.array([pids[t] for t, _ in pred], dtype=int), similarity))
    gt_count, pr_count = np.zeros((len(gids), 1)), np.zeros((1, len(pids)))
    potential, identity = np.zeros((len(gids), len(pids))), np.zeros((len(gids), len(pids)))
    for gt, pr, sim in rows:
        denominator = sim.sum(0)[None, :] + sim.sum(1)[:, None] - sim
        potential[np.ix_(gt, pr)] += np.divide(sim, denominator, out=np.zeros_like(sim), where=denominator > EPS)
        identity[np.ix_(gt, pr)] += sim >= 0.5 - EPS
        gt_count[gt] += 1
        pr_count[0, pr] += 1
    alignment = potential / np.maximum(EPS, gt_count + pr_count - potential)
    tp = np.zeros(len(ALPHAS))
    matches = np.zeros((len(ALPHAS), len(gids), len(pids)))
    switches = 0
    last_id: dict[int, int] = {}
    previous_frame: dict[int, int] = {}
    for gt, pr, sim in rows:
        if not len(gt) or not len(pr):
            continue
        r, c = linear_sum_assignment(-(alignment[np.ix_(gt, pr)] * sim))
        for a, alpha in enumerate(ALPHAS):
            keep = sim[r, c] >= alpha - EPS
            tp[a] += keep.sum()
            matches[a][gt[r[keep]], pr[c[keep]]] += 1
        # CLEAR matching keeps last frame's pairing when it still overlaps.
        score = np.array([[1000.0 * (previous_frame.get(g) == p) for p in pr] for g in gt]) + sim
        score[sim < 0.5 - EPS] = 0
        r, c = linear_sum_assignment(-score)
        previous_frame = {}
        for i, j in zip(r, c):
            if score[i, j] <= EPS:
                continue
            g, p = int(gt[i]), int(pr[j])
            switches += g in last_id and last_id[g] != p
            last_id[g] = previous_frame[g] = p
    ass_tp = np.array([(m * m / np.maximum(1, gt_count + pr_count - m)).sum() for m in matches])
    idtp = 0.0
    if identity.size:
        r, c = linear_sum_assignment(-identity)
        idtp = float(identity[r, c].sum())
    return {"tp": tp, "ass_tp": ass_tp, "gt": float(gt_count.sum()), "pred": float(pr_count.sum()),
            "idtp": idtp, "switches": int(switches)}


def combine(stats: list[dict]) -> dict:
    gt, pred = sum(s["gt"] for s in stats), sum(s["pred"] for s in stats)
    if not gt:
        return {"HOTA": None, "DetA": None, "AssA": None, "IDF1": None, "ID_switches": None}
    tp = sum((s["tp"] for s in stats), np.zeros(len(ALPHAS)))
    ass_tp = sum((s["ass_tp"] for s in stats), np.zeros(len(ALPHAS)))
    det = tp / np.maximum(1, gt + pred - tp)
    ass = ass_tp / np.maximum(1, tp)
    return {"HOTA": float(np.mean(np.sqrt(det * ass))), "DetA": float(det.mean()), "AssA": float(ass.mean()),
            "IDF1": 2 * sum(s["idtp"] for s in stats) / (gt + pred), "ID_switches": sum(s["switches"] for s in stats)}
