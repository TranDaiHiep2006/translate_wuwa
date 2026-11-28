"""P4 diagnostic: log every pipeline stage for the three real screenshots.

This script is a *diagnostic tool*, not a test. It prints what the OCR found,
what the filter kept and dropped, how the lines were grouped, whether the
block reached the translator and what the overlay received.

Usage:
    python scripts/diagnose_real.py [real_1_open_world|real_2_dialogue_mulan|real_3_stale_overlays]
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import load_config
from src.filter import filter_lines
from src.grouping import adaptive_gaps, build_blocks
from src.ocr import OCREngine

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "real"


def diagnose(name: str) -> None:
    path = FIXTURES / name
    if not path.exists():
        print(f"missing fixture: {path}")
        return

    image = cv2.imread(str(path))
    if image is None:
        print(f"cannot read: {path}")
        return
    height, width = image.shape[:2]
    print("=" * 78)
    print(f"{name}   {width}x{height}")
    print("=" * 78)

    config = load_config()
    engine = OCREngine(
        device=config.translation.device,
        intra_threads=config.ocr_intra_threads,
        pool_size=max(config.roi_workers, config.tile_workers),
    )

    # -- stage 1: the OCR (the whole frame, two-step) --------------------
    t0 = time.perf_counter()
    lines = engine.read_detect_recognize(
        image,
        detect_scale=config.ocr_detect_scale,
        workers=config.ocr_rec_workers,
        intra_threads=config.ocr_rec_intra_threads,
    )
    ocr_ms = (time.perf_counter() - t0) * 1000.0
    print(f"\n[1] OCR: {len(lines)} lines in {ocr_ms:.1f} ms")
    for line in lines:
        print(
            f"    conf={line.confidence:5.3f}  bbox={line.bbox}  "
            f"h={line.height:3d}  {line.text!r}"
        )

    # -- stage 2: the filter ---------------------------------------------
    kept, report = filter_lines(
        lines,
        conf_min=config.ocr_conf_min,
        min_chars=config.min_line_chars,
    )
    print(f"\n[2] FILTER: {report.describe()}")
    for line in kept:
        print(f"    kept  conf={line.confidence:5.3f} {line.text!r}")
    dropped = {ln.text for ln in lines} - {ln.text for ln in kept}
    for text in sorted(dropped):
        print(f"    DROP  {text!r}")

    # -- stage 3: the grouping -------------------------------------------
    scale = height / 1080.0
    group_gap, speaker_gap = adaptive_gaps(
        kept,
        reference_group_gap=config.group_gap_px,
        reference_speaker_gap=config.speaker_gap_px,
        group_ratio=config.group_gap_ratio,
        speaker_ratio=config.speaker_gap_ratio,
        scale=scale,
        min_lines=config.adaptive_min_lines,
    )
    print(
        f"\n[3] GROUP: group_gap={group_gap} speaker_gap={speaker_gap} "
        f"(measured font height)"
    )
    blocks = build_blocks(
        kept,
        gap_px=group_gap,
        speaker_gap_px=speaker_gap,
        scale=1.0,
        max_words=config.speaker_max_words,
    )
    print(f"    {len(blocks)} blocks")
    for block in blocks:
        print(
            f"    speaker={block.speaker!r}  bbox={block.bbox}  "
            f"text={block.text!r}"
        )


def main() -> None:
    names = sys.argv[1:] or [
        "real_1_open_world.png",
        "real_2_dialogue_mulan.png",
        "real_3_stale_overlays.png",
    ]
    for name in names:
        if not name.endswith(".png"):
            name += ".png"
        diagnose(name)


if __name__ == "__main__":
    main()
