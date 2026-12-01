"""Live MJPEG stream with detection boxes, viewable in a browser.

Open http://<pi-address>:5000/ on any device in the same network.
The camera is opened once; any number of browser clients share it.
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np

from insect_detect.capture import EXIT_OAK, EXIT_OK, setup_logging
from insect_detect.config import Config, load_config
from insect_detect.detections import Detection
from insect_detect.gpio import Board
from insect_detect.signals import StopFlag

log = logging.getLogger("insect_detect.stream")

BOUNDARY = "frame"
PAGE = b"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Insect detect - live</title>
<style>body{margin:0;background:#111;color:#ddd;font-family:sans-serif;text-align:center}
img{max-width:100%;max-height:95vh}</style></head>
<body><img src="/stream.mjpg" alt="live stream"><div>OAK-1 live stream</div></body></html>
"""


class FrameHub:
    """Latest JPEG frame, shared between the camera loop and HTTP clients."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._jpeg: bytes | None = None
        self._seq = 0
        self.closed = False

    def publish(self, jpeg: bytes) -> None:
        with self._cond:
            self._jpeg, self._seq = jpeg, self._seq + 1
            self._cond.notify_all()

    def wait_next(self, last_seq: int, timeout: float = 2.0) -> tuple[int, bytes | None]:
        with self._cond:
            self._cond.wait_for(lambda: self._seq != last_seq or self.closed, timeout)
            return self._seq, self._jpeg

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()


def draw(jpeg: bytes, detections: list[Detection], quality: int) -> bytes:
    """Draw boxes + labels; returns the original bytes when there is nothing to draw."""
    if not detections:
        return jpeg
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return jpeg
    h, w = img.shape[:2]
    thick = max(1, w // 640)
    for d in detections:
        x0, y0, x1, y1 = d.pixels(w, h)
        cv2.rectangle(img, (x0, y0), (x1, y1), (0, 0, 255), thick)
        text = f"{d.label} {d.confidence:.2f} #{d.track_id}"
        cv2.putText(img, text, (x0, max(15, y0 - 6)), cv2.FONT_HERSHEY_SIMPLEX,
                    0.5 * thick, (0, 0, 255), thick, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if ok else jpeg


def make_handler(hub: FrameHub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", PAGE)
            elif self.path.startswith("/stream.mjpg"):
                self._stream()
            elif self.path.startswith("/snapshot.jpg"):
                _, jpeg = hub.wait_next(-1, timeout=0)
                if jpeg is None:
                    self._send(HTTPStatus.SERVICE_UNAVAILABLE, "text/plain", b"no frame yet")
                else:
                    self._send(HTTPStatus.OK, "image/jpeg", jpeg)
            else:
                self._send(HTTPStatus.NOT_FOUND, "text/plain", b"not found")

        def _send(self, status: HTTPStatus, ctype: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _stream(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
            self.send_header("Cache-Control", "no-cache, private")
            self.send_header("Pragma", "no-cache")
            self.end_headers()
            seq = 0
            try:
                while not hub.closed:
                    seq, jpeg = hub.wait_next(seq)
                    if jpeg is None:
                        continue
                    self.wfile.write(f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                                     f"Content-Length: {len(jpeg)}\r\n\r\n".encode())
                    self.wfile.write(jpeg)
                    self.wfile.write(b"\r\n")
            except (BrokenPipeError, ConnectionResetError):
                pass  # client went away

        def log_message(self, fmt: str, *args: object) -> None:
            log.debug("%s - %s", self.address_string(), fmt % args)

    return Handler


def run(cfg: Config, stop: StopFlag, board: Board) -> int:
    from insect_detect.oak import OakPipeline, oak_connected  # needs depthai

    if not oak_connected():
        log.error("No OAK camera found")
        return EXIT_OAK

    hub = FrameHub()
    server = ThreadingHTTPServer((cfg.stream.host, cfg.stream.port), make_handler(hub))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    log.info("Streaming on http://%s:%d/", cfg.stream.host, cfg.stream.port)

    exit_code = EXIT_OK
    try:
        with OakPipeline(cfg, mode="stream") as oak:
            oak.start()
            board.camera_led.on()
            while not stop.is_set():
                if not oak.is_running():
                    raise RuntimeError("pipeline stopped")
                frame = oak.get(timeout=1.0)
                if frame is not None:
                    hub.publish(draw(frame.jpeg, frame.detections, cfg.stream.jpeg_quality))
    except RuntimeError as e:
        log.error("OAK error: %s", e)
        exit_code = EXIT_OAK
    finally:
        board.camera_led.off()
        hub.close()
        server.shutdown()
        server.server_close()
    return exit_code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--config", type=Path, help="YAML config (default configs/config.yaml)")
    ap.add_argument("--port", type=int, help="override stream.port")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(args.verbose)

    cfg = load_config(args.config)
    if args.port:
        cfg.stream.port = args.port
    stop = StopFlag().install()
    with Board(cfg.gpio) as board:
        return run(cfg, stop, board)


if __name__ == "__main__":
    sys.exit(main())
