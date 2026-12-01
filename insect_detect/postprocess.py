"""After-session processing of saved detection frames (``processing`` in the YAML).

For every saved frame whose detections are not processed yet (any session):
- ``overlay``: write ``<session>/overlays/<frame>_overlay.jpg`` with boxes, labels,
  confidences and track IDs drawn on it, and store the path in the DB
- ``delete_frames``: delete the full frame afterwards, but only if a crop or
  overlay of it exists (so no detection is lost)

It runs at the end of each capture session when ``processing.enabled`` is true,
and can be run by hand: ``uv run insect-postprocess -s /media/ssd/insect-data``.
Work is tracked in the DB (``detections.processed``), so an interrupted run
continues where it stopped.
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import cv2

from insect_detect.config import ProcessingConfig, load_config
from insect_detect.db import DetectionDB

log = logging.getLogger("insect_detect.postprocess")

BOX_COLOR = (0, 0, 255)  # BGR red
OVERLAY_QUALITY = 80


def overlay_path_for(image_path: str) -> str:
    """frames/<stem>.jpg -> overlays/<stem>_overlay.jpg (same session dir)."""
    p = Path(image_path)
    return (p.parent.parent / "overlays" / f"{p.stem}_overlay.jpg").as_posix()


def draw_overlay(img, rows: Sequence[sqlite3.Row]) -> None:
    """Draw boxes + 'label conf' and 'ID: n' (white text with black outline) in place."""
    h, w = img.shape[:2]
    large = w > 2000
    scale_label, scale_id = (1.3, 1.5) if large else (0.9, 1.1)
    text_thick, box_thick = (2, 3) if large else (1, 2)
    font = cv2.FONT_HERSHEY_DUPLEX
    for r in rows:
        x0, y0 = int(r["x_min"] * w), int(r["y_min"] * h)
        x1, y1 = int(r["x_max"] * w), int(r["y_max"] * h)
        cv2.rectangle(img, (x0, y0), (x1, y1), BOX_COLOR, box_thick)
        lines = ((f"{r['label']} {r['confidence']:.2f}", scale_label),
                 (f"ID: {r['track_id']}", scale_id))
        heights = [cv2.getTextSize(t, font, s, text_thick)[0][1] + 8 for t, s in lines]
        below = y1 + sum(heights) + 4 < h
        y = y1 + heights[0] + 2 if below else max(heights[0], y0 - sum(heights) + heights[0] - 4)
        for (text, scale), lh in zip(lines, heights):
            for color, thick in (((0, 0, 0), text_thick + 3), ((255, 255, 255), text_thick)):
                cv2.putText(img, text, (x0, y), font, scale, color, thick, cv2.LINE_AA)
            y += lh


def process_frame(db: DetectionDB, root: Path, image_path: str, cfg: ProcessingConfig) -> None:
    rows = db.detections_for_frame(image_path)
    frame_file = root / image_path
    if not frame_file.exists():
        log.warning("Frame %s is missing, marking as processed", image_path)
        db.mark_processed(image_path, None, frame_deleted=True)
        return

    overlay_rel = None
    if cfg.overlay:
        img = cv2.imread(str(frame_file))
        if img is None:
            log.warning("Cannot read %s, skipping overlay", image_path)
        else:
            draw_overlay(img, rows)
            overlay_rel = overlay_path_for(image_path)
            out = root / overlay_rel
            out.parent.mkdir(parents=True, exist_ok=True)
            if not cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, OVERLAY_QUALITY]):
                raise OSError(f"could not write {out}")

    deleted = False
    if cfg.delete_frames:
        has_crops = all(r["crop_path"] and (root / r["crop_path"]).exists() for r in rows)
        if overlay_rel or has_crops:
            frame_file.unlink()
            deleted = True
        else:
            log.warning("Keeping %s: no overlay or crops to replace it", image_path)
    db.mark_processed(image_path, overlay_rel, frame_deleted=deleted)


def process_pending(db: DetectionDB, root: Path, cfg: ProcessingConfig,
                    should_abort: Callable[[], bool] = lambda: False) -> int:
    """Process all unprocessed frames; returns how many were done."""
    pending = db.unprocessed_frames()
    if not pending:
        return 0
    log.info("Post-processing %d frames (overlay=%s, delete_frames=%s)",
             len(pending), cfg.overlay, cfg.delete_frames)
    done = 0
    for image_path in pending:
        if should_abort():
            log.info("Post-processing interrupted after %d/%d frames (continues next time)",
                     done, len(pending))
            break
        process_frame(db, root, image_path, cfg)
        done += 1
    else:
        log.info("Post-processing done: %d frames", done)
    return done


def main(argv: list[str] | None = None) -> int:
    from insect_detect.capture import setup_logging

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--config", type=Path, help="YAML config (default configs/config.yaml)")
    ap.add_argument("-s", "--storage", help="override storage.path")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(args.verbose)

    cfg = load_config(args.config)
    if args.storage:
        cfg.storage.path = args.storage
    db_path = cfg.storage_path / cfg.storage.db_name
    if not db_path.exists():
        log.error("No database at %s", db_path)
        return 1
    with DetectionDB(db_path) as db:
        process_pending(db, cfg.storage_path, cfg.processing)
    return 0


if __name__ == "__main__":
    sys.exit(main())
