"""Recorder end-to-end with a synthetic frame (no camera needed)."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import cv2
import numpy as np

from insect_detect.capture import Recorder
from insect_detect.config import Config
from insect_detect.db import DetectionDB, FrameMeta
from insect_detect.detections import Detection
from insect_detect.storage import create_session_dirs

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
META = FrameMeta(lens_position=156, iso=200, exposure_ms=8.3)


@dataclass
class FakeFrame:
    timestamp: datetime
    detections: list = field(default_factory=list)
    jpeg: bytes = b""
    meta: FrameMeta = META


def _jpeg(w=640, h=360):
    ok, buf = cv2.imencode(".jpg", np.zeros((h, w, 3), np.uint8))
    assert ok
    return buf.tobytes()


def _recorder(tmp_path, db, cfg=None):
    dirs = create_session_dirs(tmp_path, T0)
    return Recorder(cfg or Config(), db, db.start_session(dirs.rel(dirs.session)), dirs), dirs


def test_recorder_saves_frames_crops_and_rows(tmp_path):
    cfg = Config()
    cfg.recording.timelapse_interval_s = 0
    jpeg = _jpeg()
    dets = [Detection("bee", 0.9, 1, 0.1, 0.1, 0.2, 0.3), Detection("fly", 0.7, 2, 0.5, 0.5, 0.6, 0.6)]
    with DetectionDB(tmp_path / "detections.db") as db:
        rec, dirs = _recorder(tmp_path, db, cfg)

        assert not rec.handle(FakeFrame(T0, [], jpeg))                       # nothing detected
        assert rec.handle(FakeFrame(T0, dets, jpeg))
        assert not rec.handle(FakeFrame(T0 + timedelta(seconds=0.5), dets, jpeg))  # < interval
        moved = [Detection("bee", 0.9, 1, 0.15, 0.1, 0.25, 0.3)]
        assert rec.handle(FakeFrame(T0 + timedelta(seconds=1.5), moved, jpeg))

        rows = db.conn.execute("SELECT image_path, crop_path, label, delta_since_last_s, "
                               "px_x_min, px_y_min, px_x_max, px_y_max, lens_position, iso, "
                               "exposure_ms FROM detections").fetchall()
        assert db.conn.execute("SELECT COUNT(*) FROM timelapse").fetchone() == (0,)

    assert len(rows) == 3
    assert rows[0][2:] == ("bee", None, 64, 36, 128, 108, 156, 200, 8.3)
    assert rows[2][3] == 1.5
    for image_path, crop_path, *_ in rows:
        assert (tmp_path / image_path).is_file()
        crop = cv2.imread(str(tmp_path / crop_path))
        assert crop is not None and crop.size > 0
    assert len(list(dirs.frames.iterdir())) == 2
    assert {p.name for p in dirs.crops.iterdir()} == {"bee", "fly"}
    assert not dirs.timelapse.exists()


def test_timelapse_with_and_without_insects(tmp_path):
    cfg = Config()
    cfg.recording.timelapse_interval_s = 60
    jpeg = _jpeg()
    with DetectionDB(tmp_path / "detections.db") as db:
        rec, dirs = _recorder(tmp_path, db, cfg)
        rec.handle(FakeFrame(T0, [], jpeg))                           # first frame -> timelapse
        rec.handle(FakeFrame(T0 + timedelta(seconds=30), [], jpeg))   # not due
        rec.handle(FakeFrame(T0 + timedelta(seconds=60),
                             [Detection("bee", 0.9, 1, 0.1, 0.1, 0.2, 0.2)], jpeg))  # due + detection
        rows = db.conn.execute("SELECT image_path, iso FROM timelapse ORDER BY id").fetchall()
        n_det = db.conn.execute("SELECT COUNT(*) FROM detections").fetchone()[0]
    assert len(rows) == 2 and n_det == 1
    for path, iso in rows:
        assert path.endswith("_timelapse.jpg") and (tmp_path / path).is_file() and iso == 200
    assert rec.timelapse_frames == 2


def test_square_crops(tmp_path):
    cfg = Config()
    cfg.recording.timelapse_interval_s = 0
    cfg.recording.crop_method = "square"
    with DetectionDB(tmp_path / "detections.db") as db:
        rec, _ = _recorder(tmp_path, db, cfg)
        rec.handle(FakeFrame(T0, [Detection("bee", 0.9, 1, 0.1, 0.1, 0.3, 0.2)], _jpeg()))
        crop_path, px = db.conn.execute(
            "SELECT crop_path, px_x_max - px_x_min FROM detections").fetchone()
    crop = cv2.imread(str(tmp_path / crop_path))
    assert crop.shape[0] == crop.shape[1] == px == 128  # box stays as detected in the DB


def test_stats_show_where_frames_go(tmp_path):
    cfg = Config()
    cfg.recording.timelapse_interval_s = 0
    jpeg = _jpeg()
    still = [Detection("insect", 0.9, 1, 0.1, 0.1, 0.2, 0.2)]
    with DetectionDB(tmp_path / "detections.db") as db:
        rec, _ = _recorder(tmp_path, db, cfg)
        rec.handle(FakeFrame(T0, [], jpeg))                                # no insect
        rec.handle(FakeFrame(T0 + timedelta(seconds=1), still, jpeg))      # saved
        rec.handle(FakeFrame(T0 + timedelta(seconds=1.5), still, jpeg))    # interval
        rec.handle(FakeFrame(T0 + timedelta(seconds=3), still, jpeg))      # unchanged box: stale
    st = rec.stats
    assert (st.frames, st.with_insects, st.saved, st.skipped_interval, st.skipped_stale) == (4, 3, 1, 1, 1)
    assert "4 synced frames" in st.summary(30)
