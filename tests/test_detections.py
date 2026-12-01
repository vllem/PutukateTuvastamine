import pytest

from insect_detect.detections import Detection, StaleFilter, deletterbox, nn_fit_size, to_pixels


def test_nn_fit_size():
    assert nn_fit_size((3840, 2160), (320, 320)) == (320, 180)
    assert nn_fit_size((1088, 1080), (320, 320)) == (320, 318)


def test_deletterbox_roundtrip():
    frame, nn = (3840, 2160), (320, 320)
    # Content occupies y in [70, 250] of the 320 px letterboxed input.
    full = deletterbox((0.0, 70 / 320, 1.0, 250 / 320), frame, nn)
    assert full == pytest.approx((0.0, 0.0, 1.0, 1.0))
    centre = deletterbox((0.25, 0.5, 0.75, 0.5), frame, nn)
    assert centre == pytest.approx((0.25, 0.5, 0.75, 0.5))


def test_deletterbox_clips_padding():
    assert deletterbox((0, 0, 1, 1), (3840, 2160), (320, 320)) == (0, 0, 1, 1)


def test_to_pixels():
    assert to_pixels((0.1, 0.2, 0.3, 0.4), 1000, 500) == (100, 100, 300, 200)
    assert to_pixels((0.1, 0.2, 0.3, 0.4), 1000, 500, padding=0.5) == (0, 50, 400, 250)
    # degenerate box still gives at least 1x1 px inside the image
    x0, y0, x1, y1 = to_pixels((1.0, 1.0, 1.0, 1.0), 100, 100)
    assert 0 <= x0 < x1 <= 100 and 0 <= y0 < y1 <= 100


def _det(track_id, x=0.1, conf=0.8):
    return Detection("bee", conf, track_id, x, 0.1, x + 0.1, 0.2)


def test_stale_filter():
    f = StaleFilter()
    assert len(f.filter([_det(1), _det(2)])) == 2
    # track 1 frozen, track 2 moved
    out = f.filter([_det(1), _det(2, x=0.3)])
    assert [d.track_id for d in out] == [2]
    assert f.filter([_det(1)]) == []
    assert len(f.filter([_det(1, conf=0.9)])) == 1


def test_default_model_input_shape():
    # platform_insect-detect-tiled_v2-0-0 takes 800x448 input
    frame, nn = (3840, 2160), (800, 448)
    cw, ch = nn_fit_size(frame, nn)
    assert (cw, ch) == (796, 448)
    pad = (800 - cw) / 2 / 800
    assert deletterbox((pad, 0.0, 1 - pad, 1.0), frame, nn) == pytest.approx((0, 0, 1, 1))
    assert deletterbox((0.5, 0.5, 0.5, 0.5), frame, nn) == pytest.approx((0.5, 0.5, 0.5, 0.5))


def test_square_box():
    from insect_detect.detections import square_box
    assert square_box((10, 10, 50, 30), 100, 100) == (10, 0, 50, 40)      # 40x20 -> 40x40
    assert square_box((0, 0, 20, 60), 100, 100) == (0, 0, 60, 60)         # pushed inside
    assert square_box((90, 0, 100, 100), 100, 50) == (50, 0, 100, 50)     # side capped by height


def test_zoom_size_and_crop():
    from insect_detect.detections import centre_crop, zoom_size
    assert zoom_size((3840, 2160), 1.0) == (3840, 2160)
    assert zoom_size((3840, 2160), 2.0) == (1920, 1080)
    w, h = zoom_size((3840, 2160), 1.5)
    assert w % 32 == 0 and h % 8 == 0 and w <= 2560 and h <= 1440
    assert centre_crop((3840, 2160), (1920, 1080)) == (960, 540, 1920, 1080)


def test_frame_sensor_roi():
    from insect_detect.detections import frame_sensor_roi
    sensor = (3840, 2160)
    assert frame_sensor_roi((3840, 2160), (3840, 2160), sensor) == (0, 0, 3840, 2160)
    assert frame_sensor_roi((1920, 1080), (1920, 1080), sensor) == (0, 0, 3840, 2160)
    assert frame_sensor_roi((2176, 2160), (2176, 2160), sensor) == (832, 0, 2176, 2160)
    assert frame_sensor_roi((3840, 2160), (1920, 1080), sensor) == (960, 540, 1920, 1080)


def test_ae_region():
    from insect_detect.detections import ae_region
    d = Detection("insect", 0.9, 1, 0.5, 0.5, 0.75, 1.0)
    assert ae_region(d, (960, 540, 1920, 1080)) == (1920, 1080, 480, 540)
    tiny = Detection("insect", 0.9, 1, 0.999, 0.999, 1.0, 1.0)
    x, y, w, h = ae_region(tiny, (0, 0, 3840, 2160))
    assert x + w <= 3840 and y + h <= 2160 and w >= 1 and h >= 1
