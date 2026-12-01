import os
import time
import tty

import pytest

from insect_detect.config import GpsConfig
from insect_detect.db import DetectionDB
from insect_detect.gps import (GpsFix, GpsReader, LocationTracker, NmeaParser, distance_m,
                               nmea_coord, nmea_fields)


def nmea(body: str) -> str:
    """Add $ and the checksum to a sentence body."""
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}\r\n"


# Tartu, Raekoja plats: 58.380143 N, 26.722487 E
GGA = nmea("GPGGA,093005.00,5822.80858,N,02643.34922,E,1,08,0.9,41.3,M,19.2,M,,")
GGA_NOFIX = nmea("GPGGA,093004.00,,,,,0,00,99.9,,M,,M,,")
RMC = nmea("GPRMC,093005.00,A,5822.80858,N,02643.34922,E,0.02,,010626,,,A")
GSA_3D = nmea("GPGSA,A,3,04,05,09,12,24,25,29,31,,,,,1.8,0.9,1.5")
GSA_2D = nmea("GNGSA,A,2,04,05,09,,,,,,,,,,2.5,2.1,1.0")


def _fix(lat=58.380143, lon=26.722487, hdop=1.0, mode=3):
    return GpsFix(lat, lon, 41.0 if mode == 3 else None, hdop, 8, mode, None)


def test_checksum():
    assert nmea_fields(GGA)[0] == "GPGGA"
    assert nmea_fields(GGA.replace("5822", "5823")) is None  # corrupted
    assert nmea_fields("GPGGA,no,dollar") is None
    assert nmea_fields("$GPGGA,1,2*ZZ") is None


@pytest.mark.parametrize("value,hem,expected", [
    ("5822.80858", "N", 58.380143), ("02643.34922", "E", 26.722487),
    ("3351.0000", "S", -33.85), ("15112.0000", "W", -151.2), ("", "N", None), ("5822.8", "X", None),
])
def test_nmea_coord(value, hem, expected):
    result = nmea_coord(value, hem)
    assert result == (None if expected is None else pytest.approx(expected, abs=1e-6))


def test_parser_combines_sentences():
    p = NmeaParser()
    assert p.feed(GGA_NOFIX) is None
    assert p.feed(RMC) is None and p.feed(GSA_3D) is None
    fix = p.feed(GGA)
    assert fix == GpsFix(58.380143, 26.722487, 41.3, 0.9, 8, 3, "2026-06-01T09:30:05.00Z")


def test_parser_2d_and_unknown_mode():
    p = NmeaParser()
    fix = p.feed(GGA)  # no GSA/RMC yet: 2D assumed, no altitude, no date
    assert fix.mode == 2 and fix.altitude_m is None and fix.time is None
    p.feed(GSA_2D)     # GN talker (multi-GNSS) works too
    assert p.feed(GGA).mode == 2
    assert p.feed("garbage\r\n") is None and p.feed("") is None


def test_distance():
    a = _fix()
    assert distance_m(a, a) == 0
    assert distance_m(a, _fix(lat=58.381143)) == pytest.approx(111.2, abs=0.5)  # 0.001° lat


def test_location_tracker():
    t = LocationTracker(GpsConfig(move_threshold_m=50))
    assert t.update(None) is None
    first = _fix(hdop=4.0, mode=2)
    assert t.update(first) == first                              # first fix
    assert t.update(_fix(lat=58.38015, hdop=3.0, mode=2)) is None  # jitter, similar precision
    better = _fix(lat=58.38016, hdop=1.2, mode=2)
    assert t.update(better) == better                            # much more precise
    assert t.update(_fix(lat=58.38017, hdop=1.2, mode=3)) is not None  # 2D -> 3D
    assert t.update(_fix(lat=58.38018, hdop=1.1)) is None
    moved = _fix(lat=58.381, hdop=1.1)
    assert t.update(moved) == moved                              # moved ~95 m


def test_reader_from_serial_port():
    master, slave = os.openpty()  # pseudo-terminal stands in for /dev/serial0
    tty.setraw(slave)
    reader = GpsReader(GpsConfig(enabled=True, port=os.ttyname(slave))).start()
    try:
        deadline = time.monotonic() + 5
        while reader.fix is None and time.monotonic() < deadline:
            os.write(master, (GGA_NOFIX + RMC + GSA_3D + GGA).encode())
            time.sleep(0.2)
        fix = reader.fix
        assert fix is not None
        assert (fix.latitude, fix.longitude, fix.mode, fix.satellites) == (58.380143, 26.722487, 3, 8)
    finally:
        reader.close()
        os.close(master)
        os.close(slave)


def test_reader_without_port_does_not_block(tmp_path):
    t0 = time.monotonic()
    reader = GpsReader(GpsConfig(enabled=True, port=str(tmp_path / "no-such-tty"))).start()
    assert reader.fix is None
    reader.close()
    assert time.monotonic() - t0 < 4


def test_fix_expires():
    reader = GpsReader(GpsConfig(max_age_s=1))
    reader._set(_fix())
    assert reader.fix is not None
    reader._fix_at -= 2
    assert reader.fix is None


def test_session_location_in_db(tmp_path):
    p = NmeaParser()
    for line in (RMC, GSA_3D):
        p.feed(line)
    with DetectionDB(tmp_path / "d.db") as db:
        sid = db.start_session("s")
        db.set_session_location(sid, p.feed(GGA))
        row = db.conn.execute("SELECT latitude, longitude, altitude_m, gps_hdop, gps_satellites, "
                              "gps_mode, gps_time FROM sessions WHERE id = ?", (sid,)).fetchone()
    assert row == (58.380143, 26.722487, 41.3, 0.9, 8, 3, "2026-06-01T09:30:05.00Z")
