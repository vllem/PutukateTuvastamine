from datetime import datetime
from pathlib import Path

from insect_detect.config import GpioConfig
from insect_detect.gpio import Board
from insect_detect.storage import create_session_dirs, mount_point, safe_name, storage_ready


def test_storage_ready(tmp_path):
    ok, _ = storage_ready(tmp_path / "not" / "yet" / "created")
    assert ok
    ok, reason = storage_ready(tmp_path, disk_min_mb=10**12)
    assert not ok and "free" in reason


def test_require_mount_rejects_root_fs(tmp_path):
    if mount_point(tmp_path) == Path("/"):
        ok, reason = storage_ready(tmp_path, require_mount=True)
        assert not ok and "mounted" in reason


def test_session_dirs(tmp_path):
    dirs = create_session_dirs(tmp_path, datetime(2026, 6, 1, 8, 30, 5))
    assert dirs.session == tmp_path / "2026-06-01" / "08-30-05"
    assert dirs.frames.is_dir() and dirs.crops.is_dir()
    assert dirs.crop_dir("Apis mellifera/x").name == "Apis_mellifera_x"
    assert dirs.rel(dirs.frames / "a.jpg") == "2026-06-01/08-30-05/frames/a.jpg"


def test_safe_name():
    assert safe_name("  ") == "unknown"
    assert safe_name("hover-fly_1.0") == "hover-fly_1.0"


def test_mock_board():
    with Board(GpioConfig(enabled=False)) as board:
        assert board.mock
        board.set(board.camera_led, True)
        assert board.camera_led.is_lit
        assert not board.latch.is_pressed
        board.latch.pressed = True
        assert board.latch.is_pressed
    assert not board.camera_led.is_lit
