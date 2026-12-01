import pytest

from insect_detect.config import DEFAULT_CONFIG_PATH, Config, from_dict, load_config


def test_defaults():
    cfg = from_dict({})
    assert cfg.camera.fps == 15
    assert cfg.gpio.ssd_led_pin == 16 and cfg.gpio.latch_button_pin == 19


def test_shipped_config_matches_defaults():
    assert load_config(DEFAULT_CONFIG_PATH) == Config()


def test_merge_and_clamp(caplog):
    cfg = from_dict({"camera": {"fps": 120, "jpeg_quality": 0}, "storage": {"path": "/x"}})
    assert cfg.camera.fps == 30
    assert cfg.camera.jpeg_quality == 1
    assert cfg.camera.resolution == "4k"  # untouched default
    assert cfg.storage.path == "/x"
    assert "out of range" in caplog.text


def test_unknown_key_ignored(caplog):
    cfg = from_dict({"camera": {"bogus": 1}, "nope": {}})
    assert cfg == Config()
    assert "camera.bogus" in caplog.text


@pytest.mark.parametrize("data", [
    {"camera": {"resolution": "8k"}},
    {"camera": {"fps": "fast"}},
    {"gpio": {"enabled": "yes"}},
    {"camera": 5},
])
def test_invalid(data):
    with pytest.raises(ValueError):
        from_dict(data)


def test_missing_file_gives_defaults(tmp_path):
    assert load_config(tmp_path / "missing.yaml") == Config()
