"""SQLite storage for sessions, detections, timelapse frames and metrics.

One database per storage medium (``<storage>/detections.db``). Image paths are
stored relative to the storage root so the drive can be mounted elsewhere.

``delta_since_last_s`` is the time between this detection event (saved frame)
and the previous saved event of the same session; NULL for the first one. All
rows written for the same frame share the same value.
"""

from __future__ import annotations

import json
import socket
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from insect_detect.detections import Detection
from insect_detect.gps import GpsFix
from insect_detect.metrics import METRIC_COLUMNS

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    hostname     TEXT NOT NULL,
    start_ts     TEXT NOT NULL,
    end_ts       TEXT,
    end_reason   TEXT,
    session_dir  TEXT NOT NULL,
    config_json  TEXT,
    charge_start INTEGER,           -- battery % (NULL: no power board or on USB)
    charge_end   INTEGER,
    latitude       REAL,            -- GPS location (WGS84), NULL until a fix
    longitude      REAL,
    altitude_m     REAL,            -- above mean sea level, 3D fix only
    gps_hdop       REAL,            -- horizontal dilution of precision (lower = better)
    gps_satellites INTEGER,         -- satellites used in the fix
    gps_mode       INTEGER,         -- 2 = 2D, 3 = 3D fix
    gps_time       TEXT             -- UTC time of the stored fix
);

CREATE TABLE IF NOT EXISTS detections (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id         INTEGER NOT NULL REFERENCES sessions(id),
    timestamp          TEXT NOT NULL,   -- ISO 8601, local time with offset
    epoch              REAL NOT NULL,   -- unix seconds
    delta_since_last_s REAL,            -- seconds since previous saved event, NULL for first
    image_path         TEXT NOT NULL,   -- full frame, relative to storage root
    crop_path          TEXT,            -- crop of this insect, relative to storage root
    label              TEXT NOT NULL,
    confidence         REAL NOT NULL,
    track_id           INTEGER NOT NULL,
    x_min REAL NOT NULL, y_min REAL NOT NULL, x_max REAL NOT NULL, y_max REAL NOT NULL,
    px_x_min INTEGER NOT NULL, px_y_min INTEGER NOT NULL,
    px_x_max INTEGER NOT NULL, px_y_max INTEGER NOT NULL,
    lens_position      INTEGER,         -- camera state of the frame
    iso                INTEGER,
    exposure_ms        REAL,
    overlay_path       TEXT,            -- after-session processing
    processed          INTEGER NOT NULL DEFAULT 0,
    frame_deleted      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS timelapse (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES sessions(id),
    timestamp     TEXT NOT NULL,
    epoch         REAL NOT NULL,
    image_path    TEXT NOT NULL,
    lens_position INTEGER,
    iso           INTEGER,
    exposure_ms   REAL
);

CREATE TABLE IF NOT EXISTS metrics (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    timestamp  TEXT NOT NULL,
    epoch      REAL NOT NULL,
    rpi_cpu_temp REAL, rpi_cpu_usage REAL, rpi_ram_used_mb REAL, rpi_ram_available_mb REAL,
    disk_free_mb REAL,
    oak_chip_temp REAL, oak_cpu_css REAL, oak_cpu_mss REAL,
    oak_ddr_used_mb REAL, oak_ddr_total_mb REAL,
    power_input TEXT, charge INTEGER, voltage_in REAL, voltage_out REAL, current_out REAL,
    wittypi_temp REAL
);

CREATE INDEX IF NOT EXISTS idx_detections_session ON detections(session_id, epoch);
CREATE INDEX IF NOT EXISTS idx_detections_label ON detections(label);
CREATE INDEX IF NOT EXISTS idx_detections_processed ON detections(processed);
"""

# Columns added after the first version: (table, column, definition)
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("sessions", "charge_start", "INTEGER"),
    ("sessions", "charge_end", "INTEGER"),
    ("sessions", "latitude", "REAL"),
    ("sessions", "longitude", "REAL"),
    ("sessions", "altitude_m", "REAL"),
    ("sessions", "gps_hdop", "REAL"),
    ("sessions", "gps_satellites", "INTEGER"),
    ("sessions", "gps_mode", "INTEGER"),
    ("sessions", "gps_time", "TEXT"),
    ("detections", "lens_position", "INTEGER"),
    ("detections", "iso", "INTEGER"),
    ("detections", "exposure_ms", "REAL"),
    ("detections", "overlay_path", "TEXT"),
    ("detections", "processed", "INTEGER NOT NULL DEFAULT 0"),
    ("detections", "frame_deleted", "INTEGER NOT NULL DEFAULT 0"),
)


@dataclass(frozen=True)
class FrameMeta:
    """Camera state of a saved frame."""

    lens_position: int | None = None
    iso: int | None = None
    exposure_ms: float | None = None


class DetectionDB:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        # check_same_thread=False: the supervisor's worker thread owns the
        # connection while recording; access is never concurrent.
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")   # robust against power loss
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._last_epoch: dict[int, float] = {}

    def _migrate(self) -> None:
        for table, column, definition in MIGRATIONS:
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if cols and column not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    # -- sessions -------------------------------------------------------------------

    def start_session(self, session_dir: str, config: dict[str, Any] | None = None,
                      start: datetime | None = None, charge: int | None = None) -> int:
        start = start or datetime.now().astimezone()
        cur = self.conn.execute(
            "INSERT INTO sessions (hostname, start_ts, session_dir, config_json, charge_start) "
            "VALUES (?, ?, ?, ?, ?)",
            (socket.gethostname(), start.isoformat(), session_dir,
             json.dumps(config) if config is not None else None, charge),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def end_session(self, session_id: int, reason: str, end: datetime | None = None,
                    charge: int | None = None) -> None:
        end = end or datetime.now().astimezone()
        self.conn.execute(
            "UPDATE sessions SET end_ts = ?, end_reason = ?, charge_end = ? WHERE id = ?",
            (end.isoformat(), reason, charge, session_id))
        self.conn.commit()

    def set_session_location(self, session_id: int, fix: GpsFix) -> None:
        self.conn.execute(
            "UPDATE sessions SET latitude = ?, longitude = ?, altitude_m = ?, gps_hdop = ?, "
            "gps_satellites = ?, gps_mode = ?, gps_time = ? WHERE id = ?",
            (round(fix.latitude, 7), round(fix.longitude, 7), fix.altitude_m, fix.hdop,
             fix.satellites, fix.mode, fix.time, session_id))
        self.conn.commit()

    # -- detections -----------------------------------------------------------------

    def add_event(self, session_id: int, timestamp: datetime, image_path: str,
                  detections: list[tuple[Detection, str | None, tuple[int, int, int, int]]],
                  meta: FrameMeta | None = None) -> float | None:
        """Insert all detections of one saved frame in a single transaction.

        ``detections`` items are ``(detection, crop_path, pixel_box)``.
        Returns the delta since the previous event (None for the first).
        """
        meta = meta or FrameMeta()
        epoch = timestamp.timestamp()
        prev = self._last_epoch.get(session_id)
        delta = None if prev is None else round(epoch - prev, 6)
        rows = [
            (session_id, timestamp.isoformat(), epoch, delta, image_path, crop_path,
             d.label, round(d.confidence, 4), d.track_id,
             round(d.x_min, 5), round(d.y_min, 5), round(d.x_max, 5), round(d.y_max, 5),
             *px, meta.lens_position, meta.iso, meta.exposure_ms)
            for d, crop_path, px in detections
        ]
        with self.conn:
            self.conn.executemany(
                """INSERT INTO detections (session_id, timestamp, epoch, delta_since_last_s,
                       image_path, crop_path, label, confidence, track_id,
                       x_min, y_min, x_max, y_max, px_x_min, px_y_min, px_x_max, px_y_max,
                       lens_position, iso, exposure_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
        self._last_epoch[session_id] = epoch
        return delta

    # -- timelapse / metrics --------------------------------------------------------

    def add_timelapse(self, session_id: int, timestamp: datetime, image_path: str,
                      meta: FrameMeta | None = None) -> None:
        meta = meta or FrameMeta()
        with self.conn:
            self.conn.execute(
                "INSERT INTO timelapse (session_id, timestamp, epoch, image_path, "
                "lens_position, iso, exposure_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, timestamp.isoformat(), timestamp.timestamp(), image_path,
                 meta.lens_position, meta.iso, meta.exposure_ms))

    def add_metrics(self, session_id: int, timestamp: datetime, row: dict[str, Any]) -> None:
        cols = ", ".join(METRIC_COLUMNS)
        marks = ", ".join("?" for _ in METRIC_COLUMNS)
        with self.conn:
            self.conn.execute(
                f"INSERT INTO metrics (session_id, timestamp, epoch, {cols}) "
                f"VALUES (?, ?, ?, {marks})",
                (session_id, timestamp.isoformat(), timestamp.timestamp(),
                 *(row.get(c) for c in METRIC_COLUMNS)))

    # -- after-session processing ---------------------------------------------------

    def unprocessed_frames(self) -> list[str]:
        """Image paths that still have unprocessed detections (any session)."""
        rows = self.conn.execute(
            "SELECT DISTINCT image_path FROM detections WHERE processed = 0 ORDER BY image_path")
        return [r[0] for r in rows]

    def detections_for_frame(self, image_path: str) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        cur.row_factory = sqlite3.Row
        return cur.execute(
            "SELECT * FROM detections WHERE image_path = ? ORDER BY id", (image_path,)).fetchall()

    def mark_processed(self, image_path: str, overlay_path: str | None, frame_deleted: bool) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE detections SET processed = 1, overlay_path = ?, frame_deleted = ? "
                "WHERE image_path = ?", (overlay_path, int(frame_deleted), image_path))

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> DetectionDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
