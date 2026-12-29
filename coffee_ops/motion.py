"""Camera-movement check against a fixed reference frame, ignoring detected people.

Small textured tiles of the reference are searched for in each frame. Several tiles
agreeing on one offset is evidence; anything less is "unknown", never "still".
"""
from __future__ import annotations

import cv2
import numpy as np

WIDTH, TILE = 160, 20
MIN_VOTES = 3
MIN_TEXTURE, MIN_SCORE = 5.0, 0.7  # grey-level standard deviation; normalised correlation


class CameraMotion:
    def __init__(self, threshold: float):
        self.threshold = threshold
        self.tiles: list[tuple[int, int, np.ndarray]] = []

    def check(self, image: np.ndarray, people: list[tuple]) -> str:
        """Return still, moved, unknown (comparison failed) or unverifiable (no usable reference)."""
        scale = WIDTH / image.shape[1]
        height = max(TILE, round(image.shape[0] * scale))
        gray = cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), (WIDTH, height), interpolation=cv2.INTER_AREA)
        if len(self.tiles) < MIN_VOTES:
            # shortcut: the reference is fixed once usable; a long run with a rearranged
            # scene turns "unknown" and needs a new run.
            self.tiles = self._textured(gray, [[value * scale for value in box] for box in people])
            return "unverifiable"
        votes = []
        for x, y, tile in self.tiles:
            scores = cv2.matchTemplate(gray, tile, cv2.TM_CCOEFF_NORMED)
            _, best, _, (bx, by) = cv2.minMaxLoc(scores)
            if best < MIN_SCORE:
                continue
            # Repeating floors match in many places; prefer "did not move" when equally good.
            votes.append((0, 0) if scores[y, x] >= best - 0.02 else (bx - x, by - y))
        if len(votes) < MIN_VOTES:
            return "unknown"
        offsets = np.array(votes, dtype=float)
        middle = np.median(offsets, axis=0)
        agree = int((np.abs(offsets - middle).max(axis=1) <= 2).sum())
        if agree < max(MIN_VOTES, len(votes) // 2 + 1):
            return "unknown"
        return "moved" if np.hypot(*middle) / max(gray.shape) > self.threshold else "still"

    @staticmethod
    def _textured(gray: np.ndarray, people: list[list[float]]) -> list[tuple[int, int, np.ndarray]]:
        tiles = []
        for y in range(0, gray.shape[0] - TILE + 1, TILE):
            for x in range(0, gray.shape[1] - TILE + 1, TILE):
                if any(x < x2 + 2 and x + TILE > x1 - 2 and y < y2 + 2 and y + TILE > y1 - 2
                       for x1, y1, x2, y2 in people):
                    continue
                tile = gray[y:y + TILE, x:x + TILE]
                if tile.std() >= MIN_TEXTURE:
                    tiles.append((x, y, tile.copy()))
        return tiles
