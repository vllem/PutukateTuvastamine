"""Host-side pairing of HQ frames with tracker results (the fix for capture saving nothing)."""

import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import depthai as dai

from insect_detect.config import Config
from insect_detect.oak import OakPipeline
from insect_detect.sync import TrackMatcher


def test_matcher_picks_closest_within_tolerance():
    m = TrackMatcher(tolerance_s=0.15)
    for ts in (10.0, 10.1, 10.2, 10.3):
        m.add(ts, f"t{ts}")
    assert m.match(10.12) == "t10.1"
    assert m.match(10.26) == "t10.3"
    assert m.match(10.5) is None              # nothing within 150 ms
    assert m.match(9.7) is None


def test_matcher_settled_and_pruning():
    m = TrackMatcher(tolerance_s=0.15, keep_s=1.0)
    assert not m.settled(5.0)
    m.add(4.9, "a")
    assert not m.settled(5.0)                 # a closer result may still come
    m.add(5.0, "b")
    assert m.settled(5.0)
    m.add(7.0, "c")                           # older than 1 s before 7.0 are dropped
    assert len(m) == 1 and m.match(5.0) is None


# -- OakPipeline.get with fake camera queues ----------------------------------------

class FakeQueue:
    def __init__(self):
        self.items = []
        self.lock = threading.Lock()

    def put(self, item):
        with self.lock:
            self.items.append(item)

    def tryGet(self):  # noqa: N802
        with self.lock:
            return self.items.pop(0) if self.items else None

    def get(self, timeout):
        deadline = time.monotonic() + timeout.total_seconds()
        while time.monotonic() < deadline:
            item = self.tryGet()
            if item is not None:
                return item
            time.sleep(0.002)
        return None


def _frame(ts):
    return SimpleNamespace(getTimestamp=lambda: timedelta(seconds=ts), getData=lambda: b"jpeg",
                           getLensPosition=lambda: 150, getSensitivity=lambda: 100,
                           getExposureTime=lambda: timedelta(milliseconds=5))


def _tracks(ts, status=dai.Tracklet.TrackingStatus.TRACKED):
    point = lambda x, y: SimpleNamespace(x=x, y=y)  # noqa: E731
    t = SimpleNamespace(status=status, label=0, id=7,
                        roi=SimpleNamespace(topLeft=lambda: point(0.25, 0.25),
                                            bottomRight=lambda: point(0.5, 0.5)),
                        srcImgDetection=SimpleNamespace(confidence=0.9))
    return SimpleNamespace(getTimestamp=lambda: timedelta(seconds=ts), tracklets=[t])


def _oak():
    o = OakPipeline.__new__(OakPipeline)
    o.cfg = Config()
    o.frame_size, o.nn_size, o.labels = (1280, 720), (800, 448), ["insect"]
    o.q_frames, o.q_tracks = FakeQueue(), FakeQueue()
    o.matcher = TrackMatcher(0.15)
    o._reset_diag()
    return o


def test_get_pairs_frame_with_lagging_tracker():
    o = _oak()
    o.q_frames.put(_frame(100.0))
    o.q_tracks.put(_tracks(99.9))
    # The tracker result for 100.0 is skipped (slow NN); the next one arrives late.
    threading.Timer(0.1, lambda: o.q_tracks.put(_tracks(100.05))).start()
    frame = o.get(timeout=1)
    assert frame.paired and len(frame.detections) == 1
    d = frame.detections[0]
    assert (d.label, d.track_id, d.confidence) == ("insect", 7, 0.9)
    assert frame.track_states == {"TRACKED": 1}


def test_get_without_tracker_result_still_returns_frame():
    o = _oak()
    o.q_frames.put(_frame(200.0))
    o.q_tracks.put(_tracks(150.0))            # far too old
    t0 = time.monotonic()
    frame = o.get(timeout=1)
    assert not frame.paired and frame.detections == []
    assert time.monotonic() - t0 < 1.0        # waited at most TRACK_WAIT_S


def test_get_many_frames_at_low_rate():
    """2 fps HQ frames vs a tracker producing results irregularly: every frame is paired."""
    o = _oak()
    for i in range(6):
        o.q_frames.put(_frame(10 + i * 0.5))
    ts = 10.0
    while ts < 13.0:                          # ~11 results/s with gaps
        o.q_tracks.put(_tracks(round(ts, 3)))
        ts += 0.09
    frames = [o.get(timeout=1) for _ in range(6)]
    assert all(f.paired for f in frames)
    assert o.get(timeout=0.05) is None


def test_diagnostics_report_tracker_side():
    o = _oak()
    o._reset_diag()
    o.q_frames.put(_frame(300.0))
    o.q_tracks.put(_tracks(299.6))            # 400 ms off: outside the tolerance
    o.q_tracks.put(_tracks(300.4))
    frame = o.get(timeout=1)
    assert not frame.paired
    text = o.diagnostics(1.0)
    assert "2 results" in text and "TRACKED 2" in text and "median 400 ms" in text
    assert "2 results" not in o.diagnostics(1.0)  # counters reset


def test_hq_every():
    from insect_detect.oak import THIN_SCRIPT, hq_every
    assert hq_every(15, 2) == 8      # ~1.9 frames/s kept
    assert hq_every(30, 2) == 15
    assert hq_every(15, 15) == 1     # stream / hq_fps = fps: no thinning
    assert hq_every(15, 0) == 15
    compile(THIN_SCRIPT.replace("EVERY", "8"), "thin_hq", "exec")  # valid Python
