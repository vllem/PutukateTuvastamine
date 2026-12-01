import sqlite3
from datetime import datetime, timezone

import cv2
import numpy as np

from insect_detect.config import ProcessingConfig
from insect_detect.db import DetectionDB
from insect_detect.detections import Detection
from insect_detect.metrics import METRIC_COLUMNS, collect
from insect_detect.postprocess import overlay_path_for, process_pending

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _setup(tmp_path, with_crop=True):
    frames = tmp_path / "s" / "frames"
    frames.mkdir(parents=True)
    img = np.full((360, 640, 3), 128, np.uint8)
    cv2.imwrite(str(frames / "a.jpg"), img)
    crop = None
    if with_crop:
        (tmp_path / "s" / "crops").mkdir()
        cv2.imwrite(str(tmp_path / "s" / "crops" / "a_t1.jpg"), img[:10, :10])
        crop = "s/crops/a_t1.jpg"
    db = DetectionDB(tmp_path / "d.db")
    sid = db.start_session("s")
    db.add_event(sid, T0, "s/frames/a.jpg",
                 [(Detection("insect", 0.93, 1, 0.1, 0.1, 0.3, 0.4), crop, (64, 36, 192, 144))])
    return db


def test_overlay_and_delete(tmp_path):
    db = _setup(tmp_path)
    assert process_pending(db, tmp_path, ProcessingConfig(enabled=True, delete_frames=True)) == 1
    overlay, processed, deleted = db.conn.execute(
        "SELECT overlay_path, processed, frame_deleted FROM detections").fetchone()
    assert overlay == "s/overlays/a_overlay.jpg" == overlay_path_for("s/frames/a.jpg")
    assert processed == 1 and deleted == 1
    out = cv2.imread(str(tmp_path / overlay))
    assert out is not None and (out[36, 100] != 128).any()   # box drawn on the top edge
    assert not (tmp_path / "s/frames/a.jpg").exists()
    assert process_pending(db, tmp_path, ProcessingConfig()) == 0  # nothing left
    db.close()


def test_delete_needs_crop_or_overlay(tmp_path):
    db = _setup(tmp_path, with_crop=False)
    process_pending(db, tmp_path, ProcessingConfig(overlay=False, delete_frames=True))
    assert (tmp_path / "s/frames/a.jpg").exists()
    assert db.conn.execute("SELECT frame_deleted FROM detections").fetchone() == (0,)
    db.close()


def test_abort_leaves_work_pending(tmp_path):
    db = _setup(tmp_path)
    assert process_pending(db, tmp_path, ProcessingConfig(), should_abort=lambda: True) == 0
    assert db.unprocessed_frames() == ["s/frames/a.jpg"]
    db.close()


def test_migration_adds_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE sessions (id INTEGER PRIMARY KEY, hostname TEXT NOT NULL, start_ts TEXT NOT NULL,
            end_ts TEXT, end_reason TEXT, session_dir TEXT NOT NULL, config_json TEXT);
        CREATE TABLE detections (id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL, epoch REAL NOT NULL, delta_since_last_s REAL,
            image_path TEXT NOT NULL, crop_path TEXT, label TEXT NOT NULL, confidence REAL NOT NULL,
            track_id INTEGER NOT NULL, x_min REAL NOT NULL, y_min REAL NOT NULL, x_max REAL NOT NULL,
            y_max REAL NOT NULL, px_x_min INTEGER NOT NULL, px_y_min INTEGER NOT NULL,
            px_x_max INTEGER NOT NULL, px_y_max INTEGER NOT NULL);
        INSERT INTO sessions VALUES (1, 'pi', 'x', NULL, NULL, 's', NULL);
        INSERT INTO detections VALUES (1, 1, 't', 0, NULL, 'f.jpg', NULL, 'insect', 0.9, 1,
            0, 0, 1, 1, 0, 0, 1, 1);
    """)
    con.commit()
    con.close()
    with DetectionDB(path) as db:
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(detections)")}
        assert {"lens_position", "iso", "exposure_ms", "processed", "frame_deleted"} <= cols
        scols = {r[1] for r in db.conn.execute("PRAGMA table_info(sessions)")}
        assert {"latitude", "longitude", "altitude_m", "gps_hdop", "gps_satellites", "gps_time"} <= scols
        assert db.unprocessed_frames() == ["f.jpg"]


def test_metrics_roundtrip(tmp_path):
    row = collect(tmp_path)
    assert set(row) == set(METRIC_COLUMNS)
    assert row["disk_free_mb"] > 0 and row["rpi_ram_available_mb"] > 0
    assert row["oak_chip_temp"] is None and row["charge"] is None
    with DetectionDB(tmp_path / "d.db") as db:
        sid = db.start_session("s")
        db.add_metrics(sid, T0, row)
        assert db.conn.execute("SELECT disk_free_mb FROM metrics").fetchone()[0] == row["disk_free_mb"]
