import pytest

from insect_detect import power as pw
from insect_detect.config import FocusConfig, PowerConfig
from insect_detect.focus import FocusCompensator
from insect_detect.power import PowerStatus


def _batt(v, usb=False):
    return PowerStatus(on_usb=usb, voltage_in=v, voltage_out=5.1, current_out=0.4, temperature=20.0)


@pytest.mark.parametrize("v,charge", [
    (2.5, 0), (3.0, 0), (3.3, 10), (3.45, 25), (3.7, 50), (3.95, 75), (4.2, 100), (4.4, 100),
])
def test_voltage_to_charge(v, charge):
    assert pw.voltage_to_charge(v) == charge


def test_lm75b_decoding():
    # 25.0 °C = 200 * 0.125 -> register 200 << 5 = 0x1900 big-endian -> SMBus word 0x0019
    assert pw.lm75b_to_celsius(0x0019) == 25.0
    # -0.125 °C = 0xFFE0 big-endian -> 0xE0FF
    assert pw.lm75b_to_celsius(0xE0FF) == -0.125


def test_charge_none_on_usb():
    assert _batt(5.0, usb=True).charge is None
    assert _batt(3.7).charge == 50


def test_is_low():
    cfg = PowerConfig(charge_min=30)
    assert pw.is_low(_batt(3.4), cfg)          # 20 %
    assert not pw.is_low(_batt(3.6), cfg)      # 40 %
    assert not pw.is_low(_batt(4.9, usb=True), cfg)
    assert pw.is_low(None, cfg)                # failed read counts as low


def test_low_battery_monitor_needs_consecutive():
    m = pw.LowBatteryMonitor(PowerConfig(low_readings=3))
    low, ok = _batt(3.3), _batt(3.9)
    assert not m.update(low) and not m.update(low)
    assert not m.update(ok)                     # glitch filtered: counter resets
    assert not m.update(low) and not m.update(low)
    assert m.update(low)


@pytest.mark.parametrize("status,expected", [
    (_batt(4.9, usb=True), 40), (_batt(4.0), 40), (_batt(3.85), 20), (_batt(3.55), 10),
    (_batt(3.3), 99), (None, 99),
])
def test_session_duration(status, expected):
    assert pw.session_duration_min(status, PowerConfig(), default=99) == expected


def test_wants_shutdown():
    cfg = PowerConfig(enabled=True)
    assert pw.wants_shutdown("low_battery", cfg)
    assert not pw.wants_shutdown("duration", cfg)
    assert not pw.wants_shutdown("latch_off", cfg)
    cfg.shutdown_after_session = True
    assert pw.wants_shutdown("duration", cfg)
    assert not pw.wants_shutdown("low_battery", PowerConfig(enabled=False))


def test_shutdown_runs_command(monkeypatch):
    calls = []
    monkeypatch.setattr(pw.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    pw.shutdown(PowerConfig(shutdown_cmd="sudo shutdown -h now"))
    assert calls == [["sudo", "shutdown", "-h", "now"]]


def test_make_power_disabled():
    assert pw.make_power(PowerConfig(enabled=False)) is None


def test_focus_compensation_from_session_start():
    comp = FocusCompensator(FocusConfig(mode="manual", lens_position=156, compensation=True))
    assert comp.update(None) is None
    assert comp.update(40.0) is None           # first reading becomes the reference
    assert comp.update(41.0) is None           # 0.373 steps: inside the dead band
    assert comp.update(43.0) == 157            # 156 + 1.119
    assert comp.update(43.2) is None
    assert comp.update(48.0) == 159            # 156 + 2.984


def test_focus_compensation_fixed_reference():
    comp = FocusCompensator(FocusConfig(lens_position=150, compensation=True,
                                        coeff=0.5, reference_temp=30.0))
    assert comp.update(40.0) == 155
    assert comp.update(20.0) == 145
