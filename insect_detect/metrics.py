"""System metrics: Raspberry Pi, OAK-1 and battery, one row per sample.

Saved to the ``metrics`` table of the detection database (see db.py) so the
later benchmark suite can relate camera settings to load and temperatures.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psutil

from insect_detect.power import PowerStatus
from insect_detect.storage import free_mb

CPU_TEMP_FILE = Path("/sys/class/thermal/thermal_zone0/temp")

# Column order of the metrics table (besides id/session_id/timestamp/epoch).
METRIC_COLUMNS: tuple[str, ...] = (
    "rpi_cpu_temp", "rpi_cpu_usage", "rpi_ram_used_mb", "rpi_ram_available_mb", "disk_free_mb",
    "oak_chip_temp", "oak_cpu_css", "oak_cpu_mss", "oak_ddr_used_mb", "oak_ddr_total_mb",
    "power_input", "charge", "voltage_in", "voltage_out", "current_out", "wittypi_temp",
)


def rpi_cpu_temp() -> float | None:
    try:
        return round(int(CPU_TEMP_FILE.read_text().strip()) / 1000, 1)
    except (OSError, ValueError):
        return None


def collect(storage: Path, oak_info: Any = None, power: PowerStatus | None = None) -> dict[str, Any]:
    """One sample. ``oak_info`` is a ``dai.SystemInformation`` (or None)."""
    mem = psutil.virtual_memory()
    row: dict[str, Any] = dict.fromkeys(METRIC_COLUMNS)
    row.update(
        rpi_cpu_temp=rpi_cpu_temp(),
        rpi_cpu_usage=psutil.cpu_percent(interval=None),  # since the previous call
        rpi_ram_used_mb=round(mem.used / 1e6, 1),
        rpi_ram_available_mb=round(mem.available / 1e6, 1),
        disk_free_mb=round(free_mb(storage), 1),
    )
    if oak_info is not None:
        row.update(
            oak_chip_temp=round(oak_info.chipTemperature.average, 1),
            oak_cpu_css=round(oak_info.leonCssCpuUsage.average * 100, 1),
            oak_cpu_mss=round(oak_info.leonMssCpuUsage.average * 100, 1),
            oak_ddr_used_mb=round(oak_info.ddrMemoryUsage.used / 1e6, 1),
            oak_ddr_total_mb=round(oak_info.ddrMemoryUsage.total / 1e6, 1),
        )
    if power is not None:
        row.update(
            power_input=power.power_input, charge=power.charge,
            voltage_in=power.voltage_in, voltage_out=power.voltage_out,
            current_out=power.current_out, wittypi_temp=power.temperature,
        )
    return row
