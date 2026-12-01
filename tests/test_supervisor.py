"""Supervisor state machine with fake SSD/camera/battery and a fake capture."""

import threading

import pytest

from insect_detect.capture import EXIT_OAK, EXIT_OK, EXIT_POWER, RunResult
from insect_detect.config import Config
from insect_detect.gpio import Board
from insect_detect.power import PowerStatus
from insect_detect.signals import StopFlag
from insect_detect.supervisor import Supervisor

BATTERY_FULL = PowerStatus(on_usb=False, voltage_in=4.1, voltage_out=5.1, current_out=0.5,
                           temperature=25.0)
BATTERY_LOW = PowerStatus(on_usb=False, voltage_in=3.35, voltage_out=5.1, current_out=0.5,
                          temperature=25.0)


class FakePower:
    def __init__(self, status=BATTERY_FULL):
        self.status = status

    def read(self):
        return self.status

    def close(self):
        pass


class FakeCapture:
    """Runs until stopped (like capture.run), or returns ``result`` at once if set."""

    def __init__(self):
        self.started = threading.Event()
        self.calls = 0
        self.result = None
        self.reasons = []

    def __call__(self, cfg, stop, board, power, gps):
        self.calls += 1
        self.started.set()
        if self.result is not None:
            return self.result
        board.camera_led.on()
        stop.wait(5)
        board.camera_led.off()
        self.reasons.append(stop.reason)
        return RunResult(EXIT_OK, stop.reason)


def make_env(power=None):
    cfg = Config()
    cfg.supervisor.retry_s = 10
    cfg.power.enabled = power is not None
    hw = {"ssd": False, "cam": False, "t": 0.0, "shutdowns": 0}
    board = Board(cfg.gpio)  # mock pins
    cap = FakeCapture()

    def shutdown():
        hw["shutdowns"] += 1

    sup = Supervisor(cfg, board, StopFlag(), power=power,
                     storage_check=lambda: hw["ssd"], camera_check=lambda: hw["cam"],
                     capture_fn=cap, shutdown_fn=shutdown, clock=lambda: hw["t"])
    return sup, board, cap, hw


@pytest.fixture
def env():
    sup, board, cap, hw = make_env()
    yield sup, board, cap, hw
    if sup.recording:
        sup._stop_capture("test_end")


def _ready(board, hw):
    hw["ssd"] = hw["cam"] = True
    board.latch.pressed = True


def _finish(sup):
    """Wait for the worker to end and let the supervisor handle it."""
    sup.worker.join(2)
    assert not sup.worker.is_alive()
    sup.step()


def test_leds_follow_inputs_while_waiting(env):
    sup, board, cap, hw = env
    sup.step()
    assert not (board.ssd_led.is_lit or board.button_led.is_lit or board.camera_led.is_lit)

    hw["ssd"] = True
    sup.step()
    assert board.ssd_led.is_lit and not board.button_led.is_lit and not board.camera_led.is_lit

    board.latch.pressed = True
    hw["ssd"] = False
    sup.step()
    assert not board.ssd_led.is_lit and board.button_led.is_lit
    assert cap.calls == 0  # SSD and camera still missing


@pytest.mark.parametrize("missing", ["ssd", "cam", "latch"])
def test_needs_all_three(env, missing):
    sup, board, cap, hw = env
    hw["ssd"] = missing != "ssd"
    hw["cam"] = missing != "cam"
    board.latch.pressed = missing != "latch"
    sup.step()
    assert cap.calls == 0 and not sup.recording


def test_latch_off_stops_detection(env):
    sup, board, cap, hw = env
    _ready(board, hw)
    sup.step()
    assert cap.started.wait(2) and sup.recording and board.camera_led.is_lit

    board.latch.pressed = False
    sup.step()  # requests the stop without blocking the loop
    assert not board.button_led.is_lit
    _finish(sup)
    assert cap.reasons == ["latch_off"] and not sup.recording

    board.latch.pressed = True  # latch on again -> restarts right away
    sup.step()
    assert cap.calls == 2 and sup.recording


def test_failed_run_waits_before_retry(env):
    sup, board, cap, hw = env
    cap.result = RunResult(EXIT_OAK, "oak_disconnected")
    _ready(board, hw)
    sup.step()
    _finish(sup)  # reaps the failed run, schedules retry at t=10
    assert cap.calls == 1 and sup.retry_at == 10
    hw["t"] = 9.9
    sup.step()
    assert cap.calls == 1
    hw["t"] = 10.0
    sup.step()
    assert cap.calls == 2


def test_duration_end_needs_latch_cycle(env):
    sup, board, cap, hw = env
    cap.result = RunResult(EXIT_OK, "duration")
    _ready(board, hw)
    sup.step()
    _finish(sup)
    sup.step()
    assert cap.calls == 1 and hw["shutdowns"] == 0  # latch still on: no new session
    board.latch.pressed = False
    sup.step()
    board.latch.pressed = True
    sup.step()
    assert cap.calls == 2


def test_duration_end_shutdown_when_configured():
    sup, board, cap, hw = make_env(power=FakePower())
    sup.cfg.power.shutdown_after_session = True
    cap.result = RunResult(EXIT_OK, "duration")
    _ready(board, hw)
    sup.step()
    _finish(sup)
    assert sup.shutting_down
    assert sup.run() == 0 and hw["shutdowns"] == 1


def test_low_battery_blocks_start_then_shuts_down():
    power = FakePower(BATTERY_LOW)
    sup, board, cap, hw = make_env(power=power)
    sup.cfg.power.low_readings = 2
    _ready(board, hw)
    sup.step()
    assert cap.calls == 0 and not sup.shutting_down  # one low reading: just don't start
    hw["t"] += sup.cfg.power.charge_check_s
    sup.step()
    assert sup.shutting_down and cap.calls == 0
    sup.run()
    assert hw["shutdowns"] == 1


def test_battery_recovers_before_shutdown():
    power = FakePower(BATTERY_LOW)
    sup, board, cap, hw = make_env(power=power)
    _ready(board, hw)
    sup.step()
    assert cap.calls == 0
    power.status = PowerStatus(on_usb=True, voltage_in=5.0, voltage_out=5.1, current_out=0.5,
                               temperature=25.0)  # plugged into USB-C
    hw["t"] += sup.cfg.power.charge_check_s
    sup.step()
    assert cap.calls == 1
    sup._stop_capture("test_end")


def test_low_battery_during_detection_shuts_down():
    sup, board, cap, hw = make_env(power=FakePower())
    cap.result = RunResult(EXIT_POWER, "low_battery")
    _ready(board, hw)
    sup.step()
    _finish(sup)
    assert sup.shutting_down


def test_run_stops_capture_on_signal(env):
    sup, board, cap, hw = env
    sup.cfg.supervisor.poll_s = 0.05
    _ready(board, hw)
    t = threading.Thread(target=sup.run, daemon=True)
    t.start()
    try:
        assert cap.started.wait(2)
    finally:
        sup.stop.stop("SIGTERM")
        t.join(5)
    assert not t.is_alive()
    assert cap.reasons == ["SIGTERM"] and hw["shutdowns"] == 0
    assert not (board.ssd_led.is_lit or board.button_led.is_lit or board.camera_led.is_lit)


def test_crash_is_contained(env):
    sup, board, cap, hw = env

    def boom(cfg, stop, board, power, gps):
        raise ValueError("bug")

    sup.capture_fn = boom
    _ready(board, hw)
    sup.step()
    _finish(sup)
    assert sup.retry_at == 10  # treated as a failure


def test_urgent_reason_overrides():
    stop = StopFlag()
    stop.stop("latch_off")
    assert not stop.urgent
    stop.stop("SIGTERM")
    assert stop.urgent and stop.reason == "SIGTERM"
    stop.stop("latch_off")  # a normal reason never replaces an urgent one
    assert stop.reason == "SIGTERM"
