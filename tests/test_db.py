from datetime import datetime, timedelta, timezone

from insect_detect.db import DetectionDB
from insect_detect.detections import Detection

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _row(track_id):
    return (Detection("bee", 0.9, track_id, 0.1, 0.2, 0.3, 0.4), f"crops/{track_id}.jpg",
            (10, 20, 30, 40))


def test_delta_since_last(tmp_path):
    with DetectionDB(tmp_path / "d.db") as db:
        sid = db.start_session("2026-06-01/12-00-00", {"a": 1}, T0)
        assert db.add_event(sid, T0, "f1.jpg", [_row(1), _row(2)]) is None
        assert db.add_event(sid, T0 + timedelta(seconds=2.5), "f2.jpg", [_row(1)]) == 2.5
        assert db.add_event(sid, T0 + timedelta(seconds=3), "f3.jpg", [_row(3)]) == 0.5
        db.end_session(sid, "stopped", T0 + timedelta(seconds=10))

        rows = db.conn.execute(
            "SELECT image_path, track_id, delta_since_last_s, x_min, px_x_max, crop_path "
            "FROM detections ORDER BY id").fetchall()
        assert rows == [
            ("f1.jpg", 1, None, 0.1, 30, "crops/1.jpg"),
            ("f1.jpg", 2, None, 0.1, 30, "crops/2.jpg"),
            ("f2.jpg", 1, 2.5, 0.1, 30, "crops/1.jpg"),
            ("f3.jpg", 3, 0.5, 0.1, 30, "crops/3.jpg"),
        ]
        end_ts, reason = db.conn.execute("SELECT end_ts, end_reason FROM sessions").fetchone()
        assert reason == "stopped" and end_ts.startswith("2026-06-01T12:00:10")


def test_new_session_resets_delta(tmp_path):
    with DetectionDB(tmp_path / "d.db") as db:
        s1 = db.start_session("a")
        db.add_event(s1, T0, "f1.jpg", [_row(1)])
        s2 = db.start_session("b")
        assert db.add_event(s2, T0 + timedelta(seconds=5), "f2.jpg", [_row(1)]) is None


def test_reopen_keeps_data(tmp_path):
    path = tmp_path / "d.db"
    with DetectionDB(path) as db:
        db.add_event(db.start_session("a"), T0, "f.jpg", [_row(1)])
    with DetectionDB(path) as db:
        assert db.conn.execute("SELECT COUNT(*) FROM detections").fetchone() == (1,)
