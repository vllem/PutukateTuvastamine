"""Pair saved-quality frames with tracker output by timestamp, on the host.

The camera sends two streams at different rates: encoded HQ frames (e.g. 2 fps
in capture mode) and tracker results (one per processed NN frame; fewer than
the camera FPS when the model cannot keep up, as it then skips frames). The
DepthAI ``Sync`` node could not pair these reliably, so pairing is done here:
each frame gets the tracker result whose timestamp is closest to it, if that
is within ``tolerance_s``.

Timestamps are seconds on the device clock (``msg.getTimestamp()``), which is
the same for both streams.
"""

from __future__ import annotations

from collections import deque
from typing import Generic, TypeVar

T = TypeVar("T")


class TrackMatcher(Generic[T]):
    def __init__(self, tolerance_s: float = 0.15, keep_s: float = 3.0) -> None:
        self.tolerance_s = tolerance_s
        self.keep_s = keep_s
        self._items: deque[tuple[float, T]] = deque()

    def add(self, ts: float, item: T) -> None:
        """Add a tracker result (in arrival order, i.e. increasing timestamps)."""
        self._items.append((ts, item))
        while self._items and self._items[0][0] < ts - self.keep_s:
            self._items.popleft()

    @property
    def newest(self) -> float | None:
        return self._items[-1][0] if self._items else None

    def settled(self, frame_ts: float) -> bool:
        """True once a result at or after ``frame_ts`` has arrived.

        Any later result is then farther away in time, so the best match can no
        longer improve and need not be waited for.
        """
        newest = self.newest
        return newest is not None and newest >= frame_ts

    def nearest_dt(self, frame_ts: float) -> float | None:
        """Time to the closest result, ignoring the tolerance (diagnostics)."""
        return min((abs(ts - frame_ts) for ts, _ in self._items), default=None)

    def match(self, frame_ts: float) -> T | None:
        """Closest tracker result within the tolerance, or None."""
        best: tuple[float, T] | None = None
        for ts, item in self._items:
            dt = abs(ts - frame_ts)
            if dt <= self.tolerance_s and (best is None or dt < best[0]):
                best = (dt, item)
        return None if best is None else best[1]

    def __len__(self) -> int:
        return len(self._items)
