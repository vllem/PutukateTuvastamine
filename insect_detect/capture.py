"""Save insect detections to the storage medium and log them in SQLite.

Each detection event (a frame with at least one active tracklet, at most one per
``recording.detection_interval``) produces:
  <storage>/<date>/<time>/frames/<host>_<timestamp>.jpg            full frame
  <storage>/<date>/<time>/crops/<label>/<host>_<timestamp>_t<id>.jpg   one per insect
and one row per insect in <storage>/detections.db. Every
``recording.timelapse_interval_s`` one frame is also saved to timelapse/,
with or without insects.

Exit codes (for systemd): 0 clean stop / duration reached, 2 storage problem,
3 OAK missing/disconnected, 4 OAK overheated, 5 battery low.
"""

from __future__ import annotations

import argparse
import logging
import socket
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from insect_detect import power as pw
from insect_detect.config import Config, load_config
from insect_detect.db import DetectionDB
from insect_detect.detections import StaleFilter, square_box
from insect_detect.gpio import Board
from insect_detect.gps import GpsReader, LocationTracker, make_gps
from insect_detect.metrics import collect as collect_metrics
from insect_detect.postprocess import process_pending
from insect_detect.signals import StopFlag
from insect_detect.storage import SessionDirs, create_session_dirs, free_mb, storage_ready

log = logging.getLogger("insect_detect.capture")

EXIT_OK, EXIT_STORAGE, EXIT_OAK, EXIT_TEMP, EXIT_POWER = 0, 2, 3, 4, 5
STATS_INTERVAL_S = 30   # status line with frame counters
NO_FRAMES_WARN_S = 10   # warn when the camera delivers no synced frames this long
HOSTNAME = socket.gethostname()


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    end_reason: str  # stopped | duration | latch_off | SIGTERM | low_battery | disk_full | ...


@dataclass
class RecorderStats:
    """Counters since the last status log: where synced frames go."""

    frames: int = 0            # frames received from the camera
    unpaired: int = 0          # ... without a tracker result close in time (counted as no insects)
    with_insects: int = 0      # ... that had at least one NEW/TRACKED tracklet
    skipped_interval: int = 0  # ... dropped: within detection_interval of the last save
    skipped_stale: int = 0     # ... dropped: all boxes unchanged (filter_stale_tracklets)
    saved: int = 0
    track_states: dict[str, int] = field(default_factory=dict)

    def summary(self, seconds: float) -> str:
        states = ", ".join(f"{k} {v}" for k, v in sorted(self.track_states.items())) or "none"
        return (f"last {seconds:.0f} s: {self.frames} frames "
                f"({self.frames / seconds:.1f}/s, {self.unpaired} without tracker result), "
                f"{self.with_insects} with insects, "
                f"{self.saved} saved, skipped {self.skipped_interval} by interval and "
                f"{self.skipped_stale} as stale; tracklet states seen: {states}")


class Recorder:
    """Turns synced frames into files + DB rows."""

    def __init__(self, cfg: Config, db: DetectionDB, session_id: int, dirs: SessionDirs) -> None:
        self.cfg, self.db, self.session_id, self.dirs = cfg, db, session_id, dirs
        self.stale = StaleFilter() if cfg.tracking.filter_stale_tracklets else None
        self.last_save: float | None = None
        self.last_timelapse: float | None = None
        self.events = 0
        self.rows = 0
        self.timelapse_frames = 0
        self.stats = RecorderStats()

    @staticmethod
    def _stem(frame) -> str:
        return f"{HOSTNAME}_{frame.timestamp.strftime('%Y-%m-%d_%H-%M-%S-%f')}"

    def handle(self, frame) -> bool:
        """Save ``frame`` (an ``oak.SyncedFrame``) if due. Returns True if a detection was saved."""
        self._timelapse(frame)
        return self._detection(frame)

    def _timelapse(self, frame) -> None:
        interval = self.cfg.recording.timelapse_interval_s
        epoch = frame.timestamp.timestamp()
        if not interval or (self.last_timelapse is not None
                            and epoch - self.last_timelapse < interval):
            return
        self.dirs.timelapse.mkdir(exist_ok=True)
        path = self.dirs.timelapse / f"{self._stem(frame)}_timelapse.jpg"
        path.write_bytes(frame.jpeg)
        self.db.add_timelapse(self.session_id, frame.timestamp, self.dirs.rel(path), frame.meta)
        self.last_timelapse = epoch
        self.timelapse_frames += 1
        log.info("Saved timelapse frame %s", path.name)

    def _detection(self, frame) -> bool:
        st = self.stats
        st.frames += 1
        if not getattr(frame, "paired", True):
            st.unpaired += 1
        for state, n in getattr(frame, "track_states", {}).items():
            st.track_states[state] = st.track_states.get(state, 0) + n
        if not frame.detections:
            return False
        st.with_insects += 1
        epoch = frame.timestamp.timestamp()
        if self.last_save is not None and epoch - self.last_save < self.cfg.recording.detection_interval:
            st.skipped_interval += 1
            return False
        detections = self.stale.filter(frame.detections) if self.stale else frame.detections
        if not detections:
            st.skipped_stale += 1
            return False
        st.saved += 1

        rec = self.cfg.recording
        stem = self._stem(frame)
        frame_path = self.dirs.frames / f"{stem}.jpg"
        frame_path.write_bytes(frame.jpeg)  # already JPEG from the OAK, no re-encode

        image = cv2.imdecode(np.frombuffer(frame.jpeg, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            log.warning("Could not decode frame %s, skipping crops", frame_path.name)
            height = width = None
        else:
            height, width = image.shape[:2]

        rows = []
        for d in detections:
            if width is None:
                rows.append((d, None, (0, 0, 0, 0)))
                continue
            px = d.pixels(width, height, rec.crop_padding)
            crop_rel = None
            if rec.save_crops:
                x0, y0, x1, y1 = square_box(px, width, height) if rec.crop_method == "square" else px
                crop_path = self.dirs.crop_dir(d.label) / f"{stem}_t{d.track_id}.jpg"
                cv2.imwrite(str(crop_path), image[y0:y1, x0:x1],
                            [cv2.IMWRITE_JPEG_QUALITY, self.cfg.camera.jpeg_quality])
                crop_rel = self.dirs.rel(crop_path)
            rows.append((d, crop_rel, px))

        delta = self.db.add_event(self.session_id, frame.timestamp, self.dirs.rel(frame_path),
                                  rows, frame.meta)
        self.last_save = epoch
        self.events += 1
        self.rows += len(rows)
        log.info("Saved %s: %s (delta %s s)", frame_path.name,
                 ", ".join(f"{d.label}#{d.track_id} {d.confidence:.2f}" for d in detections),
                 "-" if delta is None else f"{delta:.2f}")
        return True


def _charge(status: pw.PowerStatus | None) -> int | None:
    return None if status is None else status.charge


def run(cfg: Config, stop: StopFlag, board: Board,
        power: pw.PowerSource | None = None, gps: GpsReader | None = None) -> RunResult:
    """One detection session. ``power``/``gps`` are the (already opened) devices, if any."""
    from insect_detect.oak import OakPipeline, oak_connected  # needs depthai

    root = cfg.storage_path
    ok, reason = storage_ready(root, cfg.storage.disk_min_mb, cfg.storage.require_mount)
    board.set(board.ssd_led, ok)
    if not ok:
        log.error("Storage not ready: %s", reason)
        return RunResult(EXIT_STORAGE, "storage_not_ready")
    log.info("Storage %s: %s", root, reason)

    power_status = power.read() if power else None
    if power and pw.is_low(power_status, cfg.power):
        log.error("Battery too low to start: %s", pw.describe(power_status))
        return RunResult(EXIT_POWER, "low_battery")

    if not oak_connected():
        log.error("No OAK camera found")
        return RunResult(EXIT_OAK, "oak_missing")

    duration_min = cfg.recording.duration_min
    if power and cfg.power.duration_by_charge:
        duration_min = pw.session_duration_min(power_status, cfg.power, duration_min)
        log.info("Session duration from battery (%s): %s min",
                 pw.describe(power_status), duration_min or "unlimited")

    start = datetime.now().astimezone()
    dirs = create_session_dirs(root, start)
    exit_code, end_reason = EXIT_OK, "stopped"

    with DetectionDB(root / cfg.storage.db_name) as db:
        session_id = db.start_session(dirs.rel(dirs.session), cfg.to_dict(), start,
                                      charge=_charge(power_status))
        recorder = Recorder(cfg, db, session_id, dirs)
        stop.status = lambda: (f"session {session_id}, {recorder.events} events, "
                               f"{recorder.rows} detections, {recorder.timelapse_frames} timelapse, "
                               f"{free_mb(root):.0f} MB free")
        log.info("Session %d -> %s", session_id, dirs.session)

        low_battery = pw.LowBatteryMonitor(cfg.power)
        location = LocationTracker(cfg.gps)

        def store_location() -> None:
            fix = location.update(gps.fix) if gps else None
            if fix is not None:
                db.set_session_location(session_id, fix)
                log.info("Session location: %.6f, %.6f (HDOP %s, %s satellites)",
                         fix.latitude, fix.longitude, fix.hdop, fix.satellites)

        store_location()
        if gps and location.stored is None:
            log.info("No GPS fix yet; the location is stored as soon as there is one")
        t0 = time.monotonic()
        next_disk = t0 + cfg.storage.disk_check_s
        next_temp = t0 + cfg.oak.temp_check_s
        next_power = t0 + cfg.power.charge_check_s
        next_metrics = t0 + min(4.0, cfg.metrics.interval_s)  # first sample shortly after start
        next_gps = t0 + cfg.gps.check_s
        next_stats = t0 + STATS_INTERVAL_S
        last_frame = t0
        warned_no_frames = False
        duration_s = duration_min * 60
        try:
            with OakPipeline(cfg, mode="capture") as oak:
                oak.start()
                board.camera_led.on()
                last_frame = time.monotonic()  # model loading does not count as "no frames"
                while not stop.is_set():
                    if not oak.is_running():
                        raise RuntimeError("pipeline stopped")
                    frame = oak.get(timeout=1.0)
                    if frame is not None:
                        recorder.handle(frame)
                        last_frame = time.monotonic()
                        warned_no_frames = False
                    elif not warned_no_frames and time.monotonic() - last_frame > NO_FRAMES_WARN_S:
                        log.warning("No frames from the camera for %d s (expected %d fps)",
                                    NO_FRAMES_WARN_S, oak.hq_fps)
                        warned_no_frames = True

                    now = time.monotonic()
                    if duration_s and now - t0 >= duration_s:
                        end_reason = "duration"
                        break
                    if now >= next_disk:
                        next_disk = now + cfg.storage.disk_check_s
                        if free_mb(root) < cfg.storage.disk_min_mb:
                            log.warning("Disk almost full, stopping")
                            end_reason, exit_code = "disk_full", EXIT_STORAGE
                            break
                    if now >= next_temp:
                        next_temp = now + cfg.oak.temp_check_s
                        temp = oak.chip_temperature()
                        if temp is not None and temp >= cfg.oak.temp_max:
                            log.error("OAK chip temperature %.1f °C, stopping", temp)
                            end_reason, exit_code = "oak_overheat", EXIT_TEMP
                            break
                        oak.correct_focus()
                    if power and now >= next_power:
                        next_power = now + cfg.power.charge_check_s
                        power_status = power.read()
                        if low_battery.update(power_status):
                            log.warning("Battery low (%s), stopping", pw.describe(power_status))
                            end_reason, exit_code = "low_battery", EXIT_POWER
                            break
                    if now >= next_stats:
                        period = now - next_stats + STATS_INTERVAL_S
                        log.info("Capture %s", recorder.stats.summary(period))
                        log.info("Camera %s", oak.diagnostics(period))
                        recorder.stats = RecorderStats()
                        next_stats = now + STATS_INTERVAL_S
                    if gps and now >= next_gps:
                        next_gps = now + cfg.gps.check_s
                        store_location()
                    if cfg.metrics.enabled and now >= next_metrics:
                        next_metrics = now + cfg.metrics.interval_s
                        db.add_metrics(session_id, datetime.now().astimezone(),
                                       collect_metrics(root, oak.system_info(), power_status))
        except RuntimeError as e:  # includes dai.XLinkError (USB unplugged/reset)
            log.error("OAK error: %s", e)
            end_reason, exit_code = "oak_disconnected", EXIT_OAK
        except OSError as e:
            if isinstance(e, FileNotFoundError) and not root.exists():
                log.error("Storage disappeared: %s", e)
            elif isinstance(e, FileNotFoundError):
                raise  # e.g. missing model file: a setup error, don't hide it
            else:
                log.error("Storage write failed: %s", e)
            end_reason, exit_code = "storage_error", EXIT_STORAGE
        finally:
            board.camera_led.off()
            if stop.is_set():
                end_reason = stop.reason or end_reason
            charge_end = _charge(power.read()) if power else None
            try:
                db.end_session(session_id, end_reason, charge=charge_end)
            except Exception as e:  # storage may be gone
                log.error("Could not close session in DB: %s", e)
            log.info("Session %d ended (%s): %d events, %d detections, %d timelapse frames",
                     session_id, end_reason, recorder.events, recorder.rows,
                     recorder.timelapse_frames)

        # After-session processing: skipped when shutting down or the storage failed;
        # unprocessed frames are picked up by the next session.
        if (cfg.processing.enabled and exit_code != EXIT_STORAGE
                and end_reason != "low_battery" and not stop.urgent):
            try:
                process_pending(db, root, cfg.processing, should_abort=lambda: stop.urgent)
            except Exception:
                log.exception("Post-processing failed")
    return RunResult(exit_code, end_reason)


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--config", type=Path, help="YAML config (default configs/config.yaml)")
    ap.add_argument("-s", "--storage", help="override storage.path")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(args.verbose)

    cfg = load_config(args.config)
    if args.storage:
        cfg.storage.path = args.storage
    stop = StopFlag().install()
    try:
        power = pw.make_power(cfg.power)
    except (RuntimeError, ValueError) as e:
        log.error("Power management: %s", e)
        return EXIT_POWER
    gps = make_gps(cfg.gps)
    try:
        with Board(cfg.gpio) as board:
            result = run(cfg, stop, board, power, gps)
    finally:
        if power:
            power.close()
        if gps:
            gps.close()
    if pw.wants_shutdown(result.end_reason, cfg.power):
        pw.shutdown(cfg.power)
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
