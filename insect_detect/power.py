"""Battery / power management with the Witty Pi 4 L3V7 (I2C, address 0x08).

Reads the input voltage (= battery voltage when on battery), output voltage and
current, the power source (USB-C or battery) and the board temperature. The
charge level is estimated from the battery voltage of the 3.7 V Li-ion cell,
using the same table as insect-detect.

Used for:
- not starting (or shutting down) when the battery is below ``charge_min``
- stopping detection after ``low_readings`` consecutive low readings
- optionally choosing the session length from the charge at start
- shutting the Pi down safely (the Witty Pi cuts power afterwards and can
  wake the Pi again on its schedule)
"""

from __future__ import annotations

import logging
import shlex
import subprocess
from dataclasses import dataclass
from typing import Protocol

from insect_detect.config import PowerConfig

log = logging.getLogger(__name__)

# Witty Pi 4 L3V7 firmware registers (read-only part of the map)
REG_VOLTAGE_IN_I = 1
REG_VOLTAGE_IN_D = 2
REG_VOLTAGE_OUT_I = 3
REG_VOLTAGE_OUT_D = 4
REG_CURRENT_OUT_I = 5
REG_CURRENT_OUT_D = 6
REG_POWER_MODE = 7          # 0 = powered via USB-C, 1 = battery
REG_LM75B_TEMPERATURE = 50  # word register

# Li-ion cell voltage -> state of charge (%)
VOLTAGE_TO_SOC: tuple[tuple[float, int], ...] = (
    (3.0, 0), (3.3, 10), (3.4, 20), (3.5, 30), (3.6, 40), (3.7, 50),
    (3.8, 60), (3.9, 70), (4.0, 80), (4.1, 90), (4.2, 100),
)


def voltage_to_charge(voltage: float) -> int:
    """Linear interpolation over VOLTAGE_TO_SOC, clamped to 0-100 %."""
    table = VOLTAGE_TO_SOC
    if voltage <= table[0][0]:
        return 0
    if voltage >= table[-1][0]:
        return 100
    for (v0, s0), (v1, s1) in zip(table, table[1:]):
        if v0 <= voltage <= v1:
            return int(s0 + (voltage - v0) * (s1 - s0) / (v1 - v0))
    return 0  # unreachable


def lm75b_to_celsius(word: int) -> float:
    """Decode the LM75B 11-bit two's complement temperature from an SMBus word read."""
    raw = ((word & 0xFF) << 8) | (word >> 8)  # SMBus words are little-endian, LM75B is big-endian
    value = raw >> 5
    if value >= 0x400:
        value -= 0x800
    return value * 0.125  # exact: the sensor resolution is 0.125 °C


@dataclass(frozen=True)
class PowerStatus:
    on_usb: bool
    voltage_in: float
    voltage_out: float
    current_out: float
    temperature: float | None

    @property
    def power_input(self) -> str:
        return "usb" if self.on_usb else "battery"

    @property
    def charge(self) -> int | None:
        """Battery charge in %, or None when running from USB-C (no battery reading)."""
        return None if self.on_usb else voltage_to_charge(self.voltage_in)


class PowerSource(Protocol):
    def read(self) -> PowerStatus | None: ...
    def close(self) -> None: ...


class WittyPi:
    def __init__(self, bus: int = 1, address: int = 0x08, retries: int = 5) -> None:
        from smbus2 import SMBus

        self.address = address
        self.retries = retries
        try:
            self.bus = SMBus(bus)
        except OSError as e:  # no /dev/i2c-N (I2C disabled) or no permission (i2c group)
            raise RuntimeError(f"Cannot open I2C bus {bus}: {e}. Enable I2C with raspi-config "
                               f"and add the user to the 'i2c' group.") from e
        if self.read() is None:
            self.bus.close()
            raise RuntimeError(f"No Witty Pi answering on I2C bus {bus} address {address:#04x}")

    def _byte(self, reg: int) -> int:
        return self.bus.read_byte_data(self.address, reg)

    def _decimal(self, reg_i: int, reg_d: int) -> float:
        return self._byte(reg_i) + self._byte(reg_d) / 100.0

    def read(self) -> PowerStatus | None:
        """One reading, retried on I2C errors; None if the board does not answer."""
        for _ in range(self.retries):
            try:
                temperature: float | None
                try:
                    temperature = lm75b_to_celsius(
                        self.bus.read_word_data(self.address, REG_LM75B_TEMPERATURE))
                except OSError:
                    temperature = None
                return PowerStatus(
                    on_usb=self._byte(REG_POWER_MODE) == 0,
                    voltage_in=self._decimal(REG_VOLTAGE_IN_I, REG_VOLTAGE_IN_D),
                    voltage_out=self._decimal(REG_VOLTAGE_OUT_I, REG_VOLTAGE_OUT_D),
                    current_out=self._decimal(REG_CURRENT_OUT_I, REG_CURRENT_OUT_D),
                    temperature=temperature,
                )
            except OSError as e:
                last = e
        log.warning("Witty Pi read failed: %s", last)
        return None

    def close(self) -> None:
        self.bus.close()


def make_power(cfg: PowerConfig) -> PowerSource | None:
    """The configured power board, or None when power management is disabled.

    Raises if it is enabled but the board cannot be reached: running a battery
    device blind could drain the battery without a safe shutdown.
    """
    if not cfg.enabled:
        return None
    if cfg.model != "wittypi":
        raise ValueError(f"Unsupported power.model {cfg.model!r} (supported: wittypi)")
    pw = WittyPi(cfg.i2c_bus, cfg.i2c_address)
    status = pw.read()
    log.info("Witty Pi: %s", describe(status))
    return pw


def describe(status: PowerStatus | None) -> str:
    if status is None:
        return "no reading"
    charge = "USB-C" if status.on_usb else f"battery {status.charge} %"
    return (f"{charge}, in {status.voltage_in:.2f} V, out {status.voltage_out:.2f} V "
            f"{status.current_out:.2f} A")


def is_low(status: PowerStatus | None, cfg: PowerConfig) -> bool:
    """Below ``charge_min`` on battery. A failed reading also counts as low (fail safe)."""
    if status is None:
        return True
    return not status.on_usb and (status.charge or 0) < cfg.charge_min


class LowBatteryMonitor:
    """True once ``low_readings`` consecutive readings were low (filters out glitches)."""

    def __init__(self, cfg: PowerConfig) -> None:
        self.cfg = cfg
        self.count = 0

    def update(self, status: PowerStatus | None) -> bool:
        self.count = self.count + 1 if is_low(status, self.cfg) else 0
        return self.count >= self.cfg.low_readings


def session_duration_min(status: PowerStatus | None, cfg: PowerConfig, default: float) -> float:
    """Session length by charge at start (insect-detect's battery durations).

    USB-C or >= 70 %: ``duration_high``; 50-69 %: ``duration_medium``;
    30-49 %: ``duration_low``; otherwise ``default``.
    """
    if status is None:
        return default
    charge = status.charge
    if status.on_usb or (charge is not None and charge >= 70):
        return cfg.duration_high_min
    if charge is not None and charge >= 50:
        return cfg.duration_medium_min
    if charge is not None and charge >= 30:
        return cfg.duration_low_min
    return default


def wants_shutdown(end_reason: str, cfg: PowerConfig) -> bool:
    """Should the Pi power off after a detection run that ended with ``end_reason``?"""
    if not cfg.enabled:
        return False
    if end_reason == "low_battery":
        return cfg.shutdown_on_low
    if end_reason == "duration":
        return cfg.shutdown_after_session
    return False


def shutdown(cfg: PowerConfig) -> None:
    log.warning("Shutting down the Raspberry Pi: %s", cfg.shutdown_cmd)
    try:
        subprocess.run(shlex.split(cfg.shutdown_cmd), check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        log.error("Shutdown command failed: %s", e)
