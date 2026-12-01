"""Configuration: dataclass defaults merged with an optional YAML file.

Missing keys keep their defaults, unknown keys are logged and ignored and
numbers outside their allowed range are clamped (with a warning).
"""

from __future__ import annotations

import dataclasses
import logging
import typing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from insect_detect import PROJECT_ROOT

log = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = PROJECT_ROOT / "configs" / "config.yaml"

# Sensor resolution of the OAK-1 (IMX378) used for the 4K presets.
SENSOR_RES: tuple[int, int] = (3840, 2160)

# name -> (width, height) of the saved high-quality frames.
RESOLUTION_PRESETS: dict[str, tuple[int, int]] = {
    "4k": (3840, 2160),
    "4k-square": (2176, 2160),
    "1080p": (1920, 1080),
    "1080p-square": (1088, 1080),
    "720p": (1280, 720),
}


def _rng(lo: float, hi: float) -> dict[str, Any]:
    return {"range": (lo, hi)}


@dataclass
class FocusConfig:
    mode: str = "continuous"  # continuous | range | manual
    lens_position: int = field(default=156, metadata=_rng(0, 255))  # manual mode
    range_min: int = field(default=154, metadata=_rng(0, 255))      # range mode (infinity side)
    range_max: int = field(default=165, metadata=_rng(0, 255))      # range mode (macro side)
    # Manual mode only: shift the lens with OAK chip temperature (lens drifts when warm).
    # lens = lens_position + coeff * (chip_temp - reference_temp)
    compensation: bool = False
    coeff: float = field(default=0.373, metadata=_rng(-5.0, 5.0))
    reference_temp: float = field(default=0.0, metadata=_rng(-40, 125))  # 0 = temp at session start


@dataclass
class CameraConfig:
    fps: int = field(default=15, metadata=_rng(1, 30))
    resolution: str = "4k"  # key of RESOLUTION_PRESETS, used for saved frames
    jpeg_quality: int = field(default=80, metadata=_rng(1, 100))
    usb2_mode: bool = True  # force USB2 (more stable on the Pi with long cables)
    # Rate of the saved-quality (HQ) frames in capture mode. 0 = auto: two per
    # detection interval. Set to ``fps`` to send every frame like the stream does.
    hq_fps: int = field(default=0, metadata=_rng(0, 30))
    zoom: float = field(default=1.0, metadata=_rng(1.0, 3.0))  # digital centre zoom, 1 = off
    ae_region: bool = False  # auto exposure on the tracked insect instead of the whole frame
    focus: FocusConfig = field(default_factory=FocusConfig)


@dataclass
class DetectionConfig:
    model: str = "models/platform_insect-detect-tiled_v2-0-0.tar.xz"
    conf_threshold: float = field(default=0.5, metadata=_rng(0.01, 0.99))
    num_shaves: int = field(default=4, metadata=_rng(1, 16))


@dataclass
class TrackingConfig:
    type: str = "SHORT_TERM_IMAGELESS"
    occlusion_ratio_threshold: float = field(default=0.5, metadata=_rng(0.0, 1.0))
    tracklet_birth_threshold: int = field(default=15, metadata=_rng(0, 100))
    tracklet_max_lifespan: int = field(default=60, metadata=_rng(1, 1000))
    filter_stale_tracklets: bool = True


@dataclass
class RecordingConfig:
    detection_interval: float = field(default=1.0, metadata=_rng(0.1, 3600))
    duration_min: float = field(default=0, metadata=_rng(0, 100000))  # 0 = unlimited
    timelapse_interval_s: float = field(default=600.0, metadata=_rng(0, 86400))  # 0 = off
    save_crops: bool = True
    crop_method: str = "original"  # original | square
    crop_padding: float = field(default=0.0, metadata=_rng(0.0, 1.0))  # fraction of bbox size


@dataclass
class ProcessingConfig:
    """After-session processing of the saved detection frames."""

    enabled: bool = False
    overlay: bool = True         # write frames with boxes + labels to overlays/
    delete_frames: bool = False  # delete full frames afterwards (keeps crops/overlays)


@dataclass
class PowerConfig:
    enabled: bool = False
    model: str = "wittypi"  # Witty Pi 4 L3V7
    i2c_bus: int = field(default=1, metadata=_rng(0, 20))
    i2c_address: int = field(default=0x08, metadata=_rng(0x03, 0x77))
    charge_min: int = field(default=30, metadata=_rng(0, 100))       # % on battery
    charge_check_s: int = field(default=30, metadata=_rng(5, 3600))
    low_readings: int = field(default=3, metadata=_rng(1, 100))      # consecutive, before stopping
    shutdown_on_low: bool = True          # power off the Pi when the battery is low
    shutdown_after_session: bool = False  # power off when the session duration ends
    shutdown_cmd: str = "sudo shutdown -h now"
    duration_by_charge: bool = False      # session length from charge at start (below)
    duration_high_min: float = field(default=40, metadata=_rng(0, 100000))    # USB or >= 70 %
    duration_medium_min: float = field(default=20, metadata=_rng(0, 100000))  # 50-69 %
    duration_low_min: float = field(default=10, metadata=_rng(0, 100000))     # 30-49 %


@dataclass
class GpsConfig:
    """GPS HAT/module on the serial header (NMEA); location stored per session."""

    enabled: bool = False
    port: str = "/dev/serial0"  # Pi UART on GPIO14/15
    baudrate: int = field(default=9600, metadata=_rng(1200, 921600))
    check_s: float = field(default=30, metadata=_rng(1, 3600))          # how often to look at the fix
    max_age_s: float = field(default=60, metadata=_rng(1, 3600))        # older fixes are ignored
    move_threshold_m: float = field(default=50, metadata=_rng(1, 100000))  # update if moved more


@dataclass
class MetricsConfig:
    enabled: bool = False
    interval_s: float = field(default=30, metadata=_rng(1, 3600))


@dataclass
class StorageConfig:
    path: str = "data"  # relative paths are resolved against the project root
    db_name: str = "detections.db"
    disk_min_mb: int = field(default=1000, metadata=_rng(0, 10_000_000))
    disk_check_s: int = field(default=60, metadata=_rng(5, 3600))
    require_mount: bool = False  # True: refuse to write unless path is on a mounted drive


@dataclass
class StreamConfig:
    host: str = "0.0.0.0"
    port: int = field(default=5000, metadata=_rng(1, 65535))
    resolution: str = "720p"
    jpeg_quality: int = field(default=70, metadata=_rng(1, 100))


@dataclass
class GpioConfig:
    enabled: bool = False
    ssd_led_pin: int = 16
    button_led_pin: int = 27  # not 17: the Witty Pi 4 uses GPIO17
    camera_led_pin: int = 18
    latch_button_pin: int = 19
    latch_pull_up: bool = False  # False: button pulls the pin high when latched


@dataclass
class SupervisorConfig:
    poll_s: float = field(default=1.0, metadata=_rng(0.1, 60))          # check SSD/latch/camera
    retry_s: float = field(default=10.0, metadata=_rng(0, 3600))        # wait after a failed run
    stop_timeout_s: float = field(default=20.0, metadata=_rng(1, 300))  # wait for capture to stop


@dataclass
class OakConfig:
    temp_max: float = field(default=100.0, metadata=_rng(30, 125))
    temp_check_s: int = field(default=30, metadata=_rng(1, 3600))


@dataclass
class Config:
    camera: CameraConfig = field(default_factory=CameraConfig)
    detection: DetectionConfig = field(default_factory=DetectionConfig)
    tracking: TrackingConfig = field(default_factory=TrackingConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    stream: StreamConfig = field(default_factory=StreamConfig)
    gpio: GpioConfig = field(default_factory=GpioConfig)
    supervisor: SupervisorConfig = field(default_factory=SupervisorConfig)
    processing: ProcessingConfig = field(default_factory=ProcessingConfig)
    power: PowerConfig = field(default_factory=PowerConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    gps: GpsConfig = field(default_factory=GpsConfig)
    oak: OakConfig = field(default_factory=OakConfig)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @property
    def storage_path(self) -> Path:
        return resolve_path(self.storage.path)

    @property
    def model_path(self) -> Path:
        return resolve_path(self.detection.model)


def resolve_path(p: str | Path) -> Path:
    path = Path(p).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


def _build(cls: type, data: dict[str, Any] | None, prefix: str = "") -> Any:
    """Recursively build dataclass ``cls`` from ``data`` over its defaults."""
    data = dict(data or {})
    hints = typing.get_type_hints(cls)
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(cls):
        if f.name not in data:
            continue
        value = data.pop(f.name)
        ftype = hints[f.name]
        key = f"{prefix}{f.name}"
        if dataclasses.is_dataclass(ftype):
            if not isinstance(value, dict):
                raise ValueError(f"config section '{key}' must be a mapping")
            kwargs[f.name] = _build(ftype, value, prefix=f"{key}.")
            continue
        kwargs[f.name] = _coerce(key, value, ftype, f.metadata.get("range"))
    for unknown in data:
        log.warning("Ignoring unknown config key '%s%s'", prefix, unknown)
    return cls(**kwargs)


def _coerce(key: str, value: Any, ftype: type, rng: tuple[float, float] | None) -> Any:
    if ftype is bool:
        if not isinstance(value, bool):
            raise ValueError(f"config key '{key}' must be true/false, got {value!r}")
        return value
    if ftype in (int, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"config key '{key}' must be a number, got {value!r}")
        value = ftype(value)
        if rng is not None:
            lo, hi = rng
            clamped = min(max(value, lo), hi)
            if clamped != value:
                log.warning("Config key '%s'=%s out of range [%s, %s], using %s",
                            key, value, lo, hi, clamped)
            value = ftype(clamped)
        return value
    if ftype is str:
        return str(value)
    return value


def _validate(cfg: Config) -> None:
    for key, res in (("camera.resolution", cfg.camera.resolution),
                     ("stream.resolution", cfg.stream.resolution)):
        if res not in RESOLUTION_PRESETS:
            raise ValueError(f"{key} must be one of {sorted(RESOLUTION_PRESETS)}, got {res!r}")
    focus = cfg.camera.focus
    if focus.mode not in ("continuous", "range", "manual"):
        raise ValueError("camera.focus.mode must be 'continuous', 'range' or 'manual'")
    if focus.range_min >= focus.range_max:
        raise ValueError("camera.focus.range_min must be below range_max")
    if cfg.recording.crop_method not in ("original", "square"):
        raise ValueError("recording.crop_method must be 'original' or 'square'")


def from_dict(data: dict[str, Any] | None) -> Config:
    cfg = _build(Config, data)
    _validate(cfg)
    return cfg


def load_config(path: str | Path | None = None) -> Config:
    """Load ``path`` (default ``configs/config.yaml``); missing file -> defaults."""
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not path.exists():
        log.warning("Config file %s not found, using defaults", path)
        return from_dict({})
    with path.open() as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    return from_dict(data)
