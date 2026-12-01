"""GPS location from a GPS HAT/module on the Raspberry Pi's serial header.

The module (NEO-6M/M8N, L76X, MTK/Adafruit, ...) sends standard NMEA 0183
sentences on the Pi's UART (GPIO14/15, ``/dev/serial0``). This module reads
them directly with pyserial; no gpsd is needed. Used sentences:

- GGA: position, fix quality, satellites, HDOP, altitude, UTC time
- RMC: UTC date (for the full timestamp)
- GSA: 2D/3D fix

A background thread keeps the latest fix. Nothing here ever blocks detection:
without the serial port or without a fix the location simply stays empty.

The trap is assumed to stay in place during a session, so the location is
stored per session (``sessions`` table). ``LocationTracker`` decides when a
new fix is worth writing: the first fix, a move of more than
``gps.move_threshold_m``, a clearly better precision (HDOP) or 2D -> 3D.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass

from insect_detect.config import GpsConfig

log = logging.getLogger(__name__)

EARTH_RADIUS_M = 6_371_000.0


@dataclass(frozen=True)
class GpsFix:
    latitude: float
    longitude: float
    altitude_m: float | None   # above mean sea level
    hdop: float | None         # horizontal dilution of precision (lower = better, < 2 is good)
    satellites: int | None     # satellites used in the fix
    mode: int                  # 2 = 2D fix, 3 = 3D fix
    time: str | None           # UTC time of the fix from the module (ISO 8601)


# -- NMEA parsing --------------------------------------------------------------------

def nmea_fields(line: str) -> list[str] | None:
    """Split a checksummed NMEA sentence into fields; None if invalid.

    ``$GPGGA,...*47`` -> ``["GPGGA", ...]``. The talker ID (GP, GN, GL, ...) is kept.
    """
    line = line.strip()
    if not line.startswith("$") or "*" not in line:
        return None
    body, _, checksum = line[1:].partition("*")
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    try:
        if calc != int(checksum[:2], 16):
            return None
    except ValueError:
        return None
    return body.split(",")


def nmea_coord(value: str, hemisphere: str) -> float | None:
    """``"5822.8086", "N"`` (ddmm.mmmm / dddmm.mmmm) -> 58.38014 decimal degrees."""
    if not value or hemisphere not in ("N", "S", "E", "W"):
        return None
    try:
        dot = value.index(".") if "." in value else len(value)
        degrees = float(value[:dot - 2])
        minutes = float(value[dot - 2:])
    except ValueError:
        return None
    result = degrees + minutes / 60
    return -result if hemisphere in ("S", "W") else result


def _float(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def _iso_utc(date: str | None, hhmmss: str) -> str | None:
    """RMC date ``ddmmyy`` + GGA time ``hhmmss.ss`` -> ISO 8601 UTC."""
    if not date or len(date) != 6 or len(hhmmss) < 6:
        return None
    sec = hhmmss[4:]
    return (f"20{date[4:6]}-{date[2:4]}-{date[0:2]}T"
            f"{hhmmss[0:2]}:{hhmmss[2:4]}:{sec if '.' in sec else sec + '.00'}Z")


class NmeaParser:
    """Combines GGA/RMC/GSA sentences into fixes. Feed lines with ``feed()``."""

    def __init__(self) -> None:
        self.date: str | None = None
        self.mode: int | None = None

    def feed(self, line: str) -> GpsFix | None:
        """Process one line; returns a fix when a GGA sentence with a position arrives."""
        f = nmea_fields(line)
        if not f or len(f[0]) < 5:
            return None
        kind = f[0][-3:]
        if kind == "RMC" and len(f) > 9:
            self.date = f[9] or self.date
        elif kind == "GSA" and len(f) > 2 and f[2] in ("1", "2", "3"):
            self.mode = int(f[2])
        elif kind == "GGA" and len(f) > 9:
            return self._gga(f)
        return None

    def _gga(self, f: list[str]) -> GpsFix | None:
        quality = int(f[6]) if f[6].isdigit() else 0
        lat, lon = nmea_coord(f[2], f[3]), nmea_coord(f[4], f[5])
        if quality == 0 or lat is None or lon is None:
            return None
        if self.mode == 1:  # GSA says no fix
            return None
        mode = self.mode or 2
        alt = _float(f[9]) if mode == 3 else None
        return GpsFix(latitude=round(lat, 7), longitude=round(lon, 7),
                      altitude_m=None if alt is None else round(alt, 1),
                      hdop=_float(f[8]),
                      satellites=int(f[7]) if f[7].isdigit() else None,
                      mode=mode, time=_iso_utc(self.date, f[1]))


# -- location logic ------------------------------------------------------------------

def distance_m(a: GpsFix, b: GpsFix) -> float:
    """Great-circle (haversine) distance in metres."""
    la1, la2 = math.radians(a.latitude), math.radians(b.latitude)
    dla = la2 - la1
    dlo = math.radians(b.longitude - a.longitude)
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


class LocationTracker:
    """Decides when a fix should be (re)written to the session row."""

    def __init__(self, cfg: GpsConfig) -> None:
        self.cfg = cfg
        self.stored: GpsFix | None = None

    def should_update(self, fix: GpsFix | None) -> bool:
        if fix is None:
            return False
        old = self.stored
        if old is None:
            return True
        if distance_m(old, fix) > self.cfg.move_threshold_m:
            return True
        # Early fixes are often rough: take a clearly more precise one.
        if fix.hdop is not None and (old.hdop is None or fix.hdop < old.hdop / 2):
            return True
        return fix.mode > old.mode  # 2D -> 3D adds altitude

    def update(self, fix: GpsFix | None) -> GpsFix | None:
        """The fix to store now, or None."""
        if self.should_update(fix):
            self.stored = fix
            return fix
        return None


# -- serial reader -------------------------------------------------------------------

class GpsReader:
    """Background reader of the GPS module's serial port, reopening it as needed."""

    def __init__(self, cfg: GpsConfig) -> None:
        self.cfg = cfg
        self._fix: GpsFix | None = None
        self._fix_at = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="gps", daemon=True)
        self._warned = False

    def start(self) -> GpsReader:
        self._thread.start()
        return self

    @property
    def fix(self) -> GpsFix | None:
        """Latest fix, or None if there is none or it is older than ``max_age_s``."""
        with self._lock:
            if self._fix is None or time.monotonic() - self._fix_at > self.cfg.max_age_s:
                return None
            return self._fix

    def _set(self, fix: GpsFix) -> None:
        with self._lock:
            first = self._fix is None
            self._fix, self._fix_at = fix, time.monotonic()
        if first:
            log.info("GPS fix: %.6f, %.6f (HDOP %s, %s satellites, %dD)", fix.latitude,
                     fix.longitude, fix.hdop, fix.satellites, fix.mode)

    def _run(self) -> None:
        import serial  # pyserial

        while not self._stop.is_set():
            try:
                with serial.Serial(self.cfg.port, self.cfg.baudrate, timeout=1) as port:
                    log.info("Reading GPS from %s at %d baud", self.cfg.port, self.cfg.baudrate)
                    self._warned = False
                    self._read(port)
            except (OSError, serial.SerialException) as e:
                if not self._warned:
                    log.warning("GPS serial port %s not usable (%s); retrying in the background",
                                self.cfg.port, e)
                    self._warned = True
            self._stop.wait(5)

    def _read(self, port) -> None:
        parser = NmeaParser()
        while not self._stop.is_set():
            raw = port.readline()  # returns b"" after the 1 s timeout
            if not raw:
                continue
            fix = parser.feed(raw.decode("ascii", errors="replace"))
            if fix is not None:
                self._set(fix)

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(3)


def make_gps(cfg: GpsConfig) -> GpsReader | None:
    return GpsReader(cfg).start() if cfg.enabled else None
