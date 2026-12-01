"""Supervisor: wait for SSD + latch button + OAK-1 (+ battery), then run detection.

The loop from the hardware design:

    loop:
        while not (storage_plugged_in and LATCH_BUTTON and oak1_plugged_in):
            SSD_LED    = storage_plugged_in
            BUTTON_LED = LATCH_BUTTON
            CAMERA_LED = oak1_plugged_in
        start_detection()   # runs until the latch is turned off (or something ends it)

Detection (``capture.run``) runs in a worker thread so this loop keeps
updating the LEDs and watching the latch. Turning the latch off stops the
detection cleanly.

When it ends by itself:
- camera unplugged, SSD full/removed, overheating -> wait, restart when ready
  (after ``supervisor.retry_s``)
- session duration reached -> power off if ``power.shutdown_after_session``,
  otherwise wait until the latch is turned off and on again
- battery low -> power off if ``power.shutdown_on_low``, otherwise wait

With power management enabled the battery is also checked while waiting:
detection does not start below ``power.charge_min``, and after
``power.low_readings`` low readings the Pi is shut down (``shutdown_on_low``).
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from insect_detect import capture
from insect_detect import power as pw
from insect_detect.capture import RunResult, setup_logging
from insect_detect.config import Config, load_config
from insect_detect.gpio import Board
from insect_detect.gps import GpsReader, make_gps
from insect_detect.signals import StopFlag
from insect_detect.storage import storage_ready

log = logging.getLogger("insect_detect.supervisor")

CaptureFn = Callable[[Config, StopFlag, Board, "pw.PowerSource | None", "GpsReader | None"],
                     RunResult]


def _oak_connected() -> bool:
    from insect_detect.oak import oak_connected  # needs depthai

    return oak_connected()


class Supervisor:
    """One ``step()`` = one poll of SSD/latch/camera/battery. ``run()`` loops until stopped.

    The checks, capture function, shutdown action and clock can be replaced (tests).
    """

    def __init__(self, cfg: Config, board: Board, stop: StopFlag,
                 power: pw.PowerSource | None = None,
                 gps: GpsReader | None = None,
                 storage_check: Callable[[], bool] | None = None,
                 camera_check: Callable[[], bool] | None = None,
                 capture_fn: CaptureFn = capture.run,
                 shutdown_fn: Callable[[], None] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.cfg, self.board, self.stop, self.power = cfg, board, stop, power
        self.gps = gps
        self.storage_check = storage_check or self._storage_ready
        self.camera_check = camera_check or _oak_connected
        self.capture_fn = capture_fn
        self.shutdown_fn = shutdown_fn or (lambda: pw.shutdown(cfg.power))
        self.clock = clock
        self.worker: threading.Thread | None = None
        self.capture_stop: StopFlag | None = None
        self.last_result: RunResult | None = None
        self.retry_at = 0.0
        self.need_latch_cycle = False  # after a timed session: latch off+on to start again
        self.runs = 0
        self.low_battery = pw.LowBatteryMonitor(cfg.power)
        self.battery_ok = True
        self.next_power_check = 0.0
        self.shutting_down = False
        self._state = ""

    def _storage_ready(self) -> bool:
        s = self.cfg.storage
        return storage_ready(self.cfg.storage_path, s.disk_min_mb, s.require_mount)[0]

    @property
    def recording(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    # -- loop ---------------------------------------------------------------------

    def step(self) -> None:
        b = self.board
        latch = b.latch.is_pressed
        b.set(b.button_led, latch)
        ssd = self.storage_check()
        b.set(b.ssd_led, ssd)

        if self.recording:
            # The camera is busy (not "available") while recording; capture drives
            # CAMERA_LED and checks the battery itself.
            if not latch and self.capture_stop and not self.capture_stop.is_set():
                log.info("Latch turned off, stopping detection")
                self.capture_stop.stop("latch_off")
            return

        self._reap()
        if self.shutting_down:
            return
        if not latch:
            self.need_latch_cycle = False
        cam = self.camera_check()
        b.set(b.camera_led, cam)
        self._check_battery()
        if self.shutting_down:
            return
        self._log_state(ssd, latch, cam)
        if (ssd and latch and cam and self.battery_ok and not self.need_latch_cycle
                and self.clock() >= self.retry_at):
            self._start_capture()

    def run(self) -> int:
        log.info("Supervisor started, waiting for SSD + latch + camera")
        try:
            while not self.stop.is_set() and not self.shutting_down:
                self.step()
                self.stop.wait(self.cfg.supervisor.poll_s)
        finally:
            if self.recording:
                self._stop_capture(self.stop.reason or "supervisor_stop")
            self._reap()
            self.board.all_off()
        log.info("Supervisor stopped")
        if self.shutting_down:
            self.shutdown_fn()
        return 0

    # -- battery --------------------------------------------------------------------

    def _check_battery(self) -> None:
        if self.power is None:
            return
        now = self.clock()
        if now < self.next_power_check:
            return
        self.next_power_check = now + self.cfg.power.charge_check_s
        status = self.power.read()
        self.battery_ok = not pw.is_low(status, self.cfg.power)
        if not self.battery_ok:
            log.warning("Battery low while waiting: %s", pw.describe(status))
        if self.low_battery.update(status) and self.cfg.power.shutdown_on_low:
            self._begin_shutdown("battery low")

    def _begin_shutdown(self, why: str) -> None:
        log.warning("%s: shutting down", why)
        self.shutting_down = True

    # -- capture worker -------------------------------------------------------------

    def _start_capture(self) -> None:
        self.runs += 1
        log.info("SSD, latch and camera ready: starting detection (run %d)", self.runs)
        stop = StopFlag()
        self.capture_stop = stop
        self.last_result = None

        def target() -> None:
            try:
                self.last_result = self.capture_fn(self.cfg, stop, self.board, self.power, self.gps)
            except Exception:
                log.exception("Detection crashed")
                self.last_result = RunResult(1, "crashed")

        self.worker = threading.Thread(target=target, name="capture", daemon=True)
        self.worker.start()

    def _stop_capture(self, reason: str) -> None:
        """Stop the worker and wait for it (used when the supervisor itself exits)."""
        assert self.capture_stop is not None and self.worker is not None
        self.capture_stop.stop(reason)
        self.worker.join(self.cfg.supervisor.stop_timeout_s)
        if self.worker.is_alive():
            log.error("Detection did not stop within %.0f s", self.cfg.supervisor.stop_timeout_s)

    def _reap(self) -> None:
        """Handle a finished worker: log the result and decide what happens next."""
        if self.worker is None or self.worker.is_alive():
            return
        self.worker.join()
        result = self.last_result or RunResult(1, "unknown")
        self.worker = self.capture_stop = None
        log.info("Detection finished: %s (exit %d)", result.end_reason, result.exit_code)

        if pw.wants_shutdown(result.end_reason, self.cfg.power):
            self._begin_shutdown(f"detection ended ({result.end_reason})")
        elif result.end_reason == "duration":
            self.need_latch_cycle = True
            log.info("Session duration reached: turn the latch off and on to record again")
        elif result.exit_code != capture.EXIT_OK:
            self.retry_at = self.clock() + self.cfg.supervisor.retry_s
            log.warning("Retrying in %.0f s when everything is ready", self.cfg.supervisor.retry_s)

    def _log_state(self, ssd: bool, latch: bool, cam: bool) -> None:
        state = f"SSD={'ok' if ssd else 'missing'} latch={'on' if latch else 'off'} " \
                f"camera={'ok' if cam else 'missing'}"
        if self.power is not None:
            state += f" battery={'ok' if self.battery_ok else 'low'}"
        if self.need_latch_cycle and latch:
            state += " (session done, cycle latch to restart)"
        if state != self._state:
            log.info("Waiting: %s", state)
            self._state = state

    def status(self) -> str:
        if self.recording:
            stop = self.capture_stop
            inner = stop.status() if stop and stop.status else "starting"
            return f"recording (run {self.runs}): {inner}"
        return f"waiting ({self._state or 'not polled yet'}), {self.runs} runs so far"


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
    if not cfg.gpio.enabled:
        log.warning("gpio.enabled is false: using mock pins, the latch will never be on")
    stop = StopFlag().install()
    try:
        power = pw.make_power(cfg.power)
    except (RuntimeError, ValueError) as e:
        log.error("Power management: %s", e)
        return capture.EXIT_POWER
    gps = make_gps(cfg.gps)  # started now so the receiver gets a fix while waiting
    try:
        with Board(cfg.gpio) as board:
            sup = Supervisor(cfg, board, stop, power, gps)
            stop.status = sup.status
            return sup.run()
    finally:
        if power:
            power.close()
        if gps:
            gps.close()


if __name__ == "__main__":
    sys.exit(main())
