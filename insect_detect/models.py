"""Download the default insect detection model (DepthAI NN archive) and verify it.

The model is the one published with insect-detect v2.0.0 (maxsitt/insect-detect).
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import shutil
import sys
import urllib.request
from pathlib import Path

from insect_detect import PROJECT_ROOT

log = logging.getLogger("insect_detect.models")

MODELS = {
    "platform_insect-detect-tiled_v2-0-0.tar.xz": {
        "url": "https://github.com/maxsitt/insect-detect/releases/download/v2.0.0/"
               "platform_insect-detect-tiled_v2-0-0.tar.xz",
        "sha256": "4e50fe20324f19a9f9b722e8b949b35b3b4db60cff6cf9dacb6f11a8eec46362",
    },
}
MODELS_DIR = PROJECT_ROOT / "models"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(name: str, dest_dir: Path = MODELS_DIR, force: bool = False) -> Path:
    info = MODELS[name]
    dest = dest_dir / name
    if dest.exists() and not force and sha256(dest) == info["sha256"]:
        log.info("%s already present and verified", dest)
        return dest
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    log.info("Downloading %s", info["url"])
    with urllib.request.urlopen(info["url"], timeout=60) as r, tmp.open("wb") as f:
        shutil.copyfileobj(r, f)
    digest = sha256(tmp)
    if digest != info["sha256"]:
        tmp.unlink()
        raise RuntimeError(f"SHA-256 mismatch for {name}: got {digest}")
    tmp.replace(dest)
    log.info("Saved %s", dest)
    return dest


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force", action="store_true", help="download even if present")
    args = ap.parse_args(argv)
    for name in MODELS:
        download(name, force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())
