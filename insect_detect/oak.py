"""OAK-1 pipeline (DepthAI v3), shared by the stream and capture scripts.

Camera ──HQ NV12──► [ImageManip zoom crop] ► VideoEncoder (MJPEG) ────────────► host queue "frames"
   └────NN BGR────► ImageManip ([zoom crop] + letterbox) ► DetectionNetwork ► ObjectTracker ► host queue "tracks"
Host: each frame is paired with the tracker result closest in time (sync.TrackMatcher)
Host ► Camera.inputControl  (autofocus mode, focus correction, auto-exposure region)
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import depthai as dai

from insect_detect.config import RESOLUTION_PRESETS, SENSOR_RES, Config
from insect_detect.db import FrameMeta
from insect_detect.detections import (Detection, ae_region, centre_crop, deletterbox,
                                      frame_sensor_roi, nn_fit_size, zoom_size)
from insect_detect.focus import FocusCompensator
from insect_detect.sync import TrackMatcher

log = logging.getLogger(__name__)

ACTIVE_STATUSES = (dai.Tracklet.TrackingStatus.NEW, dai.Tracklet.TrackingStatus.TRACKED)
AE_UPDATE_S = 1.0  # max rate of auto-exposure region updates
SYNC_TOLERANCE_S = 0.15  # max time between a frame and the tracker result paired with it
TRACK_WAIT_S = 0.5       # how long to wait for tracker results to catch up with a frame

# Device-side script: forward every EVERY-th HQ frame to the encoder.
# (node.inputs/outputs is the DepthAI v3 API, node.io the v2 one.)
THIN_SCRIPT = """
try:
    src, dst = node.inputs['in'], node.outputs['out']
except Exception:
    src, dst = node.io['in'], node.io['out']
n = 0
while True:
    frame = src.get()
    if n % EVERY == 0:
        dst.send(frame)
    n += 1
"""


def hq_every(fps: int, hq_fps: int) -> int:
    """Keep every n-th camera frame for the HQ (saved) stream."""
    return max(1, round(fps / max(1, hq_fps)))


def oak_connected() -> bool:
    """True if an OAK device is plugged in and not used by another process."""
    try:
        return len(dai.Device.getAllAvailableDevices()) > 0
    except RuntimeError:
        return False


@dataclass
class SyncedFrame:
    jpeg: bytes                  # full-resolution MJPEG frame
    timestamp: datetime          # wall-clock time the frame was captured
    detections: list[Detection]  # active tracklets, boxes normalized to the full frame
    meta: FrameMeta              # lens position, ISO, exposure of this frame
    track_states: dict[str, int] = field(default_factory=dict)  # all tracklets by status
    paired: bool = True          # False: no tracker result close enough in time (no detections)


class OakPipeline:
    """Build and run the pipeline. Use as a context manager.

    ``mode="stream"`` uses ``stream.resolution``/``stream.jpeg_quality`` at the
    full camera FPS. ``mode="capture"`` uses ``camera.resolution`` and limits the
    encoded HQ stream to what the detection/timelapse intervals need (saves USB
    bandwidth).
    """

    def __init__(self, cfg: Config, mode: str = "capture") -> None:
        if mode not in ("stream", "capture"):
            raise ValueError(f"unknown mode {mode!r}")
        self.cfg = cfg
        self.mode = mode
        model_path = cfg.model_path
        if not model_path.exists():
            raise FileNotFoundError(
                f"Model {model_path} not found. Run 'uv run insect-download-models' first.")
        self.archive = dai.NNArchive(str(model_path))
        self.nn_size = (self.archive.getInputWidth(), self.archive.getInputHeight())

        if mode == "stream":
            self.base_size = RESOLUTION_PRESETS[cfg.stream.resolution]
            self.hq_fps = cfg.camera.fps
            self._quality = cfg.stream.jpeg_quality
        else:
            self.base_size = RESOLUTION_PRESETS[cfg.camera.resolution]
            # Two HQ frames per detection interval are enough (fewer frames over USB),
            # unless camera.hq_fps sets the rate explicitly.
            auto = max(1, round(2 / cfg.recording.detection_interval))
            self.hq_fps = min(cfg.camera.fps, cfg.camera.hq_fps or auto)
            self._quality = cfg.camera.jpeg_quality
        # Saved frame size after the digital zoom (== base_size without zoom).
        self.frame_size = zoom_size(self.base_size, cfg.camera.zoom)
        self.sensor_roi = frame_sensor_roi(self.base_size, self.frame_size, SENSOR_RES)

        self.focus_comp = (FocusCompensator(cfg.camera.focus)
                           if cfg.camera.focus.mode == "manual" and cfg.camera.focus.compensation
                           else None)
        self._ae_target: int | None = None
        self._ae_last = 0.0
        self._sysinfo: Any = None

        usb = dai.UsbSpeed.HIGH if cfg.camera.usb2_mode else dai.UsbSpeed.SUPER
        self.device = dai.Device(usb)
        self.pipeline = dai.Pipeline(self.device)
        self.labels: list[str] = []
        self._build()

    # -- pipeline -----------------------------------------------------------------

    def _build(self) -> None:
        cfg, p = self.cfg, self.pipeline
        focus = cfg.camera.focus
        zoomed = self.frame_size != self.base_size

        cam = p.create(dai.node.Camera).build(
            dai.CameraBoardSocket.CAM_A, sensorResolution=SENSOR_RES, sensorFps=cfg.camera.fps)
        # Same pool sizes as insect-detect; with the defaults the low-rate HQ output
        # stalled after its first frame.
        cam.setNumFramesPools(4, 4, 4)
        ctrl = cam.initialControl
        if focus.mode == "manual":
            ctrl.setAutoFocusMode(dai.CameraControl.AutoFocusMode.OFF)
            ctrl.setManualFocus(focus.lens_position)
        elif focus.mode == "range":
            ctrl.setAutoFocusLensRange(focus.range_min, focus.range_max)
        if zoomed or self.base_size != SENSOR_RES:
            ctrl.setAutoExposureRegion(*self.sensor_roi)  # expose for what is actually saved

        # HQ branch -> [zoom crop] -> MJPEG on the device (no re-encoding on the Pi).
        # All camera outputs run at the full camera FPS: asking for outputs at
        # different rates froze the whole camera after one frame. The HQ stream is
        # thinned on the device instead (Script node), before the JPEG encoder.
        hq = cam.requestOutput(self.base_size, type=dai.ImgFrame.Type.NV12,
                               resizeMode=dai.ImgResizeMode.CROP, fps=cfg.camera.fps)
        every = hq_every(cfg.camera.fps, self.hq_fps)
        if every > 1:
            thin = p.create(dai.node.Script)
            thin.setScript(THIN_SCRIPT.replace("EVERY", str(every)), "thin_hq")
            thin.inputs["in"].setBlocking(False)
            thin.inputs["in"].setMaxSize(1)
            hq.link(thin.inputs["in"])
            hq = thin.outputs["out"]
        if zoomed:
            zw, zh = self.frame_size
            hq_manip = p.create(dai.node.ImageManip)
            hq_manip.initialConfig.addCrop(*centre_crop(self.base_size, self.frame_size))
            hq_manip.initialConfig.setFrameType(dai.ImgFrame.Type.NV12)
            hq_manip.setMaxOutputFrameSize(zw * zh * 3 // 2)
            hq.link(hq_manip.inputImage)
            hq = hq_manip.out
        encoder = p.create(dai.node.VideoEncoder).build(
            hq, frameRate=self.hq_fps,
            profile=dai.VideoEncoderProperties.Profile.MJPEG, quality=self._quality)
        # Never let a busy encoder hold back the camera (and with it the NN branch).
        encoder.input.setBlocking(False)
        encoder.input.setMaxSize(2)

        # NN branch: same field of view, scaled to fit the model input, then letterboxed.
        nn_w, nn_h = self.nn_size
        fit = nn_fit_size(self.frame_size, self.nn_size)
        manip = p.create(dai.node.ImageManip)
        if zoomed:
            # Request a larger frame of the un-zoomed view and crop its centre,
            # so the NN keeps its full input resolution when zoomed.
            scale = cfg.camera.zoom
            req = (int(round(fit[0] * scale / 2)) * 2, int(round(fit[1] * scale / 2)) * 2)
            manip.initialConfig.addCrop(*centre_crop(req, fit))
        else:
            req = fit
        nn_frames = cam.requestOutput(req, type=dai.ImgFrame.Type.BGR888p,
                                      resizeMode=dai.ImgResizeMode.CROP, fps=cfg.camera.fps)
        manip.initialConfig.setOutputSize(nn_w, nn_h, dai.ImageManipConfig.ResizeMode.LETTERBOX)
        manip.initialConfig.setFrameType(dai.ImgFrame.Type.BGR888p)
        manip.setMaxOutputFrameSize(nn_w * nn_h * 3)
        manip.inputImage.setMaxSize(1)
        manip.inputImage.setBlocking(False)
        nn_frames.link(manip.inputImage)

        nn = p.create(dai.node.DetectionNetwork)
        nn.setNNArchive(self.archive, numShaves=cfg.detection.num_shaves)
        nn.setConfidenceThreshold(cfg.detection.conf_threshold)
        nn.setNumInferenceThreads(2)
        nn.input.setMaxSize(1)
        nn.input.setBlocking(False)
        manip.out.link(nn.input)
        self.labels = list(nn.getClasses() or [])

        tracker = p.create(dai.node.ObjectTracker)
        tracker.setTrackerType(getattr(dai.TrackerType, cfg.tracking.type))
        tracker.setTrackerIdAssignmentPolicy(dai.TrackerIdAssignmentPolicy.UNIQUE_ID)
        tracker.setOcclusionRatioThreshold(cfg.tracking.occlusion_ratio_threshold)
        tracker.setTrackletBirthThreshold(cfg.tracking.tracklet_birth_threshold)
        tracker.setTrackletMaxLifespan(cfg.tracking.tracklet_max_lifespan)
        nn.passthrough.link(tracker.inputTrackerFrame)
        nn.passthrough.link(tracker.inputDetectionFrame)
        nn.out.link(tracker.inputDetections)

        syslog = p.create(dai.node.SystemLogger)
        syslog.setRate(1)

        # Frames and tracker results are paired on the host (see sync.py).
        self.q_frames = encoder.bitstream.createOutputQueue(maxSize=4, blocking=False)
        self.q_tracks = tracker.out.createOutputQueue(maxSize=64, blocking=False)
        self.matcher: TrackMatcher[Any] = TrackMatcher(SYNC_TOLERANCE_S)
        self._reset_diag()
        self.q_syslog = syslog.out.createOutputQueue(maxSize=2, blocking=False)
        self.q_ctrl = cam.inputControl.createInputQueue(maxSize=1, blocking=False)

        log.info("Pipeline: %s mode, frames %dx%d @ %d fps (HQ, zoom %.1fx), NN %dx%d @ %d fps, "
                 "focus %s, %d labels", self.mode, *self.frame_size, self.hq_fps,
                 cfg.camera.zoom, nn_w, nn_h, cfg.camera.fps, focus.mode, len(self.labels))

    # -- runtime ------------------------------------------------------------------

    def start(self) -> None:
        self.pipeline.start()
        if self.cfg.camera.focus.mode != "manual":
            ctrl = dai.CameraControl()
            ctrl.setAutoFocusMode(dai.CameraControl.AutoFocusMode.CONTINUOUS_VIDEO)
            self.q_ctrl.send(ctrl)

    def is_running(self) -> bool:
        return self.pipeline.isRunning() and not self.device.isClosed()

    def get(self, timeout: float = 1.0) -> SyncedFrame | None:
        """Next frame paired with its tracker result, or None if no frame arrived in ``timeout`` s.

        A frame without a tracker result close enough in time is still returned
        (``paired=False``, no detections), so timelapse frames keep working.
        """
        msg = self.q_frames.get(timedelta(seconds=timeout))
        if isinstance(msg, tuple):  # some depthai builds return (msg, timed_out)
            msg = msg[0]
        if msg is None:
            self._drain_tracks()
            return None
        frame_ts = msg.getTimestamp().total_seconds()
        # The NN branch usually lags the encoder: wait until tracker results reach this frame.
        deadline = time.monotonic() + TRACK_WAIT_S
        self._drain_tracks()
        while not self.matcher.settled(frame_ts) and time.monotonic() < deadline:
            time.sleep(0.005)
            self._drain_tracks()
        self._diag_offsets.append(self.matcher.nearest_dt(frame_ts))
        frame = self._parse(msg, self.matcher.match(frame_ts))
        if self.cfg.camera.ae_region:
            self._update_ae_region(frame.detections)
        return frame

    def _drain_tracks(self) -> None:
        while (tracks := self.q_tracks.tryGet()) is not None:
            self.matcher.add(tracks.getTimestamp().total_seconds(), tracks)
            self._diag_results += 1
            for t in tracks.tracklets:
                self._diag_states[t.status.name] = self._diag_states.get(t.status.name, 0) + 1

    def _reset_diag(self) -> None:
        self._diag_results = 0
        self._diag_states: dict[str, int] = {}
        self._diag_offsets: list[float | None] = []

    def diagnostics(self, seconds: float) -> str:
        """Tracker side since the last call: result rate, tracklets, frame<->result timing."""
        offs = sorted(o for o in self._diag_offsets if o is not None)
        none = sum(o is None for o in self._diag_offsets)
        timing = (f"median {offs[len(offs) // 2] * 1000:.0f} ms, max {offs[-1] * 1000:.0f} ms"
                  if offs else "n/a")
        states = ", ".join(f"{k} {v}" for k, v in sorted(self._diag_states.items())) or "none"
        text = (f"tracker: {self._diag_results} results ({self._diag_results / seconds:.1f}/s), "
                f"tracklets {states}; frame to nearest tracker result: {timing} "
                f"(tolerance {SYNC_TOLERANCE_S * 1000:.0f} ms, {none} frames with no result at all)")
        self._reset_diag()
        return text

    def _parse(self, frame: Any, tracks: Any) -> SyncedFrame:
        # Device timestamps are on the host's monotonic clock (dai.Clock); convert to wall time.
        age = dai.Clock.now() - frame.getTimestamp()
        timestamp = datetime.now().astimezone() - age

        detections = []
        states: dict[str, int] = {}
        for t in (tracks.tracklets if tracks is not None else []):
            states[t.status.name] = states.get(t.status.name, 0) + 1
            if t.status not in ACTIVE_STATUSES:
                continue
            roi = t.roi
            tl, br = roi.topLeft(), roi.bottomRight()
            x0, y0, x1, y1 = deletterbox((tl.x, tl.y, br.x, br.y), self.frame_size, self.nn_size)
            label = self.labels[t.label] if 0 <= t.label < len(self.labels) else str(t.label)
            detections.append(Detection(label=label, confidence=float(t.srcImgDetection.confidence),
                                        track_id=int(t.id),
                                        x_min=x0, y_min=y0, x_max=x1, y_max=y1))
        lens = frame.getLensPosition()
        meta = FrameMeta(lens_position=lens if lens >= 0 else None,
                         iso=int(frame.getSensitivity()),
                         exposure_ms=round(frame.getExposureTime().total_seconds() * 1000, 3))
        return SyncedFrame(jpeg=bytes(frame.getData()), timestamp=timestamp,
                           detections=detections, meta=meta, track_states=states,
                           paired=tracks is not None)

    def _update_ae_region(self, detections: list[Detection]) -> None:
        """Expose for the newest tracked insect; back to the whole frame when none (max 1 Hz)."""
        now = time.monotonic()
        if now - self._ae_last < AE_UPDATE_S:
            return
        target = max(detections, key=lambda d: d.track_id) if detections else None
        target_id = target.track_id if target else None
        if target is None and self._ae_target is None:
            return
        rect = ae_region(target, self.sensor_roi) if target else self.sensor_roi
        ctrl = dai.CameraControl()
        ctrl.setAutoExposureRegion(*rect)
        self.q_ctrl.send(ctrl)
        self._ae_target, self._ae_last = target_id, now

    def system_info(self) -> Any:
        """Latest ``dai.SystemInformation`` (chip temperature, CPU, memory) or None."""
        while (info := self.q_syslog.tryGet()) is not None:
            self._sysinfo = info
        return self._sysinfo

    def chip_temperature(self) -> float | None:
        info = self.system_info()
        return None if info is None else float(info.chipTemperature.average)

    def correct_focus(self) -> None:
        """Apply temperature focus compensation (manual focus + compensation enabled)."""
        if self.focus_comp is None:
            return
        lens = self.focus_comp.update(self.chip_temperature())
        if lens is not None:
            ctrl = dai.CameraControl()
            ctrl.setManualFocus(lens)
            self.q_ctrl.send(ctrl)
            log.info("Focus compensation: lens position %d", lens)

    def close(self) -> None:
        try:
            if self.pipeline.isRunning():
                self.pipeline.stop()
        finally:
            self.device.close()

    def __enter__(self) -> OakPipeline:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def model_info(path: Path) -> tuple[tuple[int, int], str]:
    """(input size, model type) of an NN archive, for logging/benchmarks."""
    archive = dai.NNArchive(str(path))
    return (archive.getInputWidth(), archive.getInputHeight()), str(archive.getModelType())
