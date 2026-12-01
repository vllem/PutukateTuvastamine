"""Lens position correction for OAK chip temperature (manual focus only).

The OAK-1's lens focus drifts as the camera warms up. insect-detect measured a
linear relation of about 0.373 lens-position steps per °C:

    lens = lens_position + coeff * (chip_temp - reference_temp)

``reference_temp`` is the chip temperature at which ``lens_position`` is sharp;
0 means "use the temperature at session start" (i.e. only correct the drift
during the session). Small changes inside a dead band are ignored so the lens
does not hunt between two positions.
"""

from __future__ import annotations

from insect_detect.config import FocusConfig

DEADBAND = 0.6  # lens-position steps


class FocusCompensator:
    def __init__(self, cfg: FocusConfig) -> None:
        self.cfg = cfg
        self.reference_temp: float | None = cfg.reference_temp or None
        self.current = cfg.lens_position
        self._exact = float(cfg.lens_position)

    def update(self, chip_temp: float | None) -> int | None:
        """New lens position to send, or None if nothing should change."""
        if chip_temp is None:
            return None
        if self.reference_temp is None:
            self.reference_temp = chip_temp
            return None
        target = self.cfg.lens_position + self.cfg.coeff * (chip_temp - self.reference_temp)
        target = min(255.0, max(0.0, target))
        if abs(target - self._exact) < DEADBAND:
            return None
        self._exact = target
        new = int(round(target))
        if new == self.current:
            return None
        self.current = new
        return new
