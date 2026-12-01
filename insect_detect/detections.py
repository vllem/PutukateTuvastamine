"""Hardware-independent detection helpers (letterbox math, crops, filtering)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Detection:
    """One tracked insect in one frame. Box is normalized (0-1) to the full frame."""

    label: str
    confidence: float
    track_id: int
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    def pixels(self, width: int, height: int, padding: float = 0.0) -> tuple[int, int, int, int]:
        return to_pixels((self.x_min, self.y_min, self.x_max, self.y_max), width, height, padding)


def nn_fit_size(frame_size: tuple[int, int], nn_size: tuple[int, int]) -> tuple[int, int]:
    """Size of the frame scaled to fit inside the NN input while keeping its aspect.

    The camera delivers frames of this size to the NN branch, which are then
    letterboxed (padded) to ``nn_size``.
    """
    fw, fh = frame_size
    nw, nh = nn_size
    scale = min(nw / fw, nh / fh)
    # Even sizes keep the ISP/ImageManip happy.
    w = max(2, int(round(fw * scale / 2)) * 2)
    h = max(2, int(round(fh * scale / 2)) * 2)
    return min(w, nw), min(h, nh)


def deletterbox(bbox: tuple[float, float, float, float],
                frame_size: tuple[int, int],
                nn_size: tuple[int, int]) -> tuple[float, float, float, float]:
    """Map a box normalized to the letterboxed NN input back to the full frame (normalized)."""
    nw, nh = nn_size
    cw, ch = nn_fit_size(frame_size, nn_size)
    pad_x = (nw - cw) / 2
    pad_y = (nh - ch) / 2
    x0, y0, x1, y1 = bbox

    def fx(v: float) -> float:
        return _clip01((v * nw - pad_x) / cw)

    def fy(v: float) -> float:
        return _clip01((v * nh - pad_y) / ch)

    return fx(x0), fy(y0), fx(x1), fy(y1)


def to_pixels(bbox: tuple[float, float, float, float], width: int, height: int,
              padding: float = 0.0) -> tuple[int, int, int, int]:
    """Normalized box -> integer pixel box clipped to the image, at least 1x1 px.

    ``padding`` enlarges the box by that fraction of its width/height on each side.
    """
    x0, y0, x1, y1 = bbox
    pw = (x1 - x0) * padding
    ph = (y1 - y0) * padding
    px0 = int(max(0, min(width - 1, round((x0 - pw) * width))))
    py0 = int(max(0, min(height - 1, round((y0 - ph) * height))))
    px1 = int(max(px0 + 1, min(width, round((x1 + pw) * width))))
    py1 = int(max(py0 + 1, min(height, round((y1 + ph) * height))))
    return px0, py0, px1, py1


def square_box(box: tuple[int, int, int, int], width: int, height: int) -> tuple[int, int, int, int]:
    """Expand a pixel box to a square around its centre, shifted to stay inside the image."""
    x0, y0, x1, y1 = box
    side = min(max(x1 - x0, y1 - y0), width, height)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    nx0 = int(round(cx - side / 2))
    ny0 = int(round(cy - side / 2))
    nx0 = max(0, min(nx0, width - side))
    ny0 = max(0, min(ny0, height - side))
    return nx0, ny0, nx0 + side, ny0 + side


def zoom_size(frame_size: tuple[int, int], zoom: float) -> tuple[int, int]:
    """Size of the centre crop for a digital zoom (width multiple of 32, height of 8)."""
    fw, fh = frame_size
    if zoom <= 1.0:
        return fw, fh
    return max(32, int(fw / zoom) // 32 * 32), max(8, int(fh / zoom) // 8 * 8)


def centre_crop(outer: tuple[int, int], inner: tuple[int, int]) -> tuple[int, int, int, int]:
    """(x, y, w, h) of ``inner`` centred in ``outer``."""
    ow, oh = outer
    iw, ih = inner
    return (ow - iw) // 2, (oh - ih) // 2, iw, ih


def frame_sensor_roi(frame_size: tuple[int, int], zoomed_size: tuple[int, int],
                     sensor: tuple[int, int]) -> tuple[int, int, int, int]:
    """Area of the sensor (x, y, w, h in sensor pixels) that the saved frame shows.

    The camera crops the sensor to the frame's aspect ratio (centred); the
    digital zoom then crops the centre of that.
    """
    sw, sh = sensor
    fw, fh = frame_size
    if fw / fh > sw / sh:
        w, h = sw, sw * fh / fw
    else:
        w, h = sh * fw / fh, sh
    zw, zh = zoomed_size
    w, h = w * zw / fw, h * zh / fh
    return int((sw - w) / 2), int((sh - h) / 2), int(w), int(h)


def ae_region(det: Detection, roi: tuple[int, int, int, int],
              min_size: int = 10) -> tuple[int, int, int, int]:
    """Auto-exposure rectangle (sensor pixels) for a detection in a frame showing ``roi``."""
    rx, ry, rw, rh = roi
    x = rx + int(det.x_min * rw)
    y = ry + int(det.y_min * rh)
    w = max(min_size, int((det.x_max - det.x_min) * rw))
    h = max(min_size, int((det.y_max - det.y_min) * rh))
    w = min(w, rx + rw - x)
    h = min(h, ry + rh - y)
    return x, y, max(1, w), max(1, h)


class StaleFilter:
    """Drop tracklets whose box and confidence did not change since the last save.

    The OAK tracker keeps reporting a tracklet for a while after the insect has
    left; its box then stays frozen. Same idea as insect-detect's
    ``filter_stale_tracklets``.
    """

    def __init__(self) -> None:
        self._last: dict[int, tuple[float, ...]] = {}

    def filter(self, detections: list[Detection]) -> list[Detection]:
        fresh = []
        current: dict[int, tuple[float, ...]] = {}
        for d in detections:
            snap = tuple(round(v, 4) for v in (d.x_min, d.y_min, d.x_max, d.y_max, d.confidence))
            current[d.track_id] = snap
            if self._last.get(d.track_id) != snap:
                fresh.append(d)
        self._last = current
        return fresh


def _clip01(v: float) -> float:
    return 0.0 if v < 0.0 else 1.0 if v > 1.0 else v
