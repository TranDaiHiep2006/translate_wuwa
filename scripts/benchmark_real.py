"""P4 benchmark: measure the pipeline on the three real screenshots.

The user reported that "the speed is not good" but sent no numbers, so the
tool measures its own. This script runs the real pipeline on the three real
game screenshots and prints the median of 5 runs per stage.

Usage::

    python scripts/benchmark_real.py
"""

from __future__ import annotations

import statistics
import sys
from pathlib import Path

import cv2

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.capture import frame_from_image
from src.config import load_config
from src.ocr import OCREngine
from src.pipeline import Pipeline

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "real"

REAL_FILES = [
    "real_1_open_world.png",
    "real_2_dialogue_mulan.png",
    "real_3_stale_overlays.png",
]

RUNS = 5


def median(values) -> float:
    return statistics.median(values)


def _with_a_change(image, path: Path):
    """Return a copy of the image with a small change in the middle.

    The real game always changes *something* (a dialogue line is typed, the
    camera moves), so the second frame of the real game goes through the ROI
    path. This measures that path on the real screenshots.
    """
    import numpy as np

    changed = image.copy()
    height, width = changed.shape[:2]
    # A small patch in the middle of the screen, the size of a text line.
    x1, y1 = width // 2 - 200, height // 2
    x2, y2 = x1 + 400, y1 + 60
    changed[y1:y2, x1:x2] = (255, 255, 255)
    return changed


def bench_one(engine, path: Path) -> dict:
    """Run the pipeline on one image and return the medians of the stages."""
    image = cv2.imread(str(path))
    if image is None:
        raise SystemExit(f"cannot read {path}")

    diffs, ocrs, translates, totals, filters, groups = [], [], [], [], [], []
    kept, dropped, tiles_read, tiles_total = 0, 0, 0, 0
    action = ""

    for run in range(RUNS):
        config = load_config()
        config.debounce_ms = 0
        # The benchmark must not pollute the real timing log.
        config.timings_log_enabled = False
        pipeline = Pipeline(config, ocr_engine=engine)

        result = pipeline.process_frame(frame_from_image(image))
        diffs.append(result.timings.diff)
        ocrs.append(result.timings.ocr)
        filters.append(result.timings.filter)
        groups.append(result.timings.group)
        translates.append(result.timings.translate)
        totals.append(result.timings.total)
        kept = result.filter_report.kept
        dropped = result.filter_report.dropped
        tiles_read = result.tiles_read
        tiles_total = result.tiles_total
        action = result.roi_action

    return {
        "file": path.name,
        "size": f"{image.shape[1]}x{image.shape[0]}",
        "action": action,
        "diff": median(diffs),
        "ocr": median(ocrs),
        "filter": median(filters),
        "group": median(groups),
        "translate": median(translates),
        "total": median(totals),
        "kept": kept,
        "dropped": dropped,
        "tiles": f"{tiles_read}/{tiles_total}",
    }


def bench_roi(engine, path: Path) -> dict:
    """Measure the **ROI** path: the base frame, then a frame with a change.

    This is the path the real game takes: only the changed part of the
    screen is read by the OCR.
    """
    image = cv2.imread(str(path))
    if image is None:
        raise SystemExit(f"cannot read {path}")

    diffs, ocrs, translates, totals = [], [], [], []
    action = ""
    tiles = ""

    for run in range(RUNS):
        config = load_config()
        config.debounce_ms = 0
        config.timings_log_enabled = False
        pipeline = Pipeline(config, ocr_engine=engine)

        # The first frame is the baseline.
        pipeline.process_frame(frame_from_image(image))
        # The second frame has a change: the ROI path is used.
        result = pipeline.process_frame(frame_from_image(_with_a_change(image, path)))
        diffs.append(result.timings.diff)
        ocrs.append(result.timings.ocr)
        translates.append(result.timings.translate)
        totals.append(result.timings.total)
        action = result.roi_action
        tiles = f"{result.tiles_read}/{result.tiles_total}"

    return {
        "file": path.name,
        "action": action,
        "diff": median(diffs),
        "ocr": median(ocrs),
        "translate": median(translates),
        "total": median(totals),
        "tiles": tiles,
    }


def bench_tiled(engine, path: Path) -> dict:
    """Measure the **scheduled tiled refresh**: every tile of the screen.

    This is the refresh that confirms that the stale text is really gone
    (P4, item A). It is the slowest path of the pipeline.
    """
    image = cv2.imread(str(path))
    if image is None:
        raise SystemExit(f"cannot read {path}")

    diffs, ocrs, totals = [], [], []
    action = ""
    tiles = ""

    for run in range(RUNS):
        config = load_config()
        config.debounce_ms = 0
        config.timings_log_enabled = False
        # The scheduled refresh runs on the very second frame too.
        config.roi_full_refresh_ms = 0
        config.roi_full_refresh_frames = 0
        pipeline = Pipeline(config, ocr_engine=engine)

        # The first frame is the baseline (the diff mask needs a previous
        # frame to be computed).
        pipeline.process_frame(frame_from_image(image))
        # The second frame has a small change, and the scheduled refresh is
        # due: every tile of the screen is read.
        result = pipeline.process_frame(frame_from_image(_with_a_change(image, path)))
        diffs.append(result.timings.diff)
        ocrs.append(result.timings.ocr)
        totals.append(result.timings.total)
        action = result.roi_action
        tiles = f"{result.tiles_read}/{result.tiles_total}"

    return {
        "file": path.name,
        "action": action,
        "diff": median(diffs),
        "ocr": median(ocrs),
        "total": median(totals),
        "tiles": tiles,
    }


def main() -> int:
    config = load_config()
    engine = OCREngine(
        device=config.translation.device,
        intra_threads=config.ocr_intra_threads,
        pool_size=max(config.roi_workers, config.tile_workers),
    )

    rows = []
    for name in REAL_FILES:
        path = FIXTURES / name
        if not path.exists():
            print(f"missing fixture: {path} (skipped)")
            continue
        rows.append(bench_one(engine, path))

    if not rows:
        print("no real fixture found")
        return 1

    header = (
        f"{'file':<28} {'size':<11} {'action':<7} {'diff':>8} {'ocr':>9} "
        f"{'filter':>8} {'group':>8} {'transl':>8} {'total':>9} "
        f"{'kept':>5} {'drop':>5} {'tiles':>8}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['file']:<28} {row['size']:<11} {row['action']:<7} "
            f"{row['diff']:>8.1f} {row['ocr']:>9.1f} {row['filter']:>8.2f} "
            f"{row['group']:>8.2f} {row['translate']:>8.1f} {row['total']:>9.1f} "
            f"{row['kept']:>5} {row['dropped']:>5} {row['tiles']:>8}"
        )
    print()
    print("All the numbers are the median of %d runs (ms)." % RUNS)
    print(
        "P3 reference: in-game ROI median 104.5 ms, tiled median 478.3 ms."
    )

    # -- the ROI path ------------------------------------------------------
    print()
    print("The ROI path (the base frame, then a frame with a small change):")
    header = (
        f"{'file':<28} {'action':<7} {'diff':>8} {'ocr':>9} "
        f"{'transl':>8} {'total':>9} {'tiles':>8}"
    )
    print(header)
    print("-" * len(header))
    for name in REAL_FILES:
        path = FIXTURES / name
        if not path.exists():
            continue
        row = bench_roi(engine, path)
        print(
            f"{row['file']:<28} {row['action']:<7} {row['diff']:>8.1f} "
            f"{row['ocr']:>9.1f} {row['translate']:>8.1f} {row['total']:>9.1f} "
            f"{row['tiles']:>8}"
        )

    # -- the scheduled tiled refresh --------------------------------------
    print()
    print("The scheduled tiled refresh (every tile is read):")
    header = f"{'file':<28} {'action':<7} {'diff':>8} {'ocr':>9} {'total':>9} {'tiles':>8}"
    print(header)
    print("-" * len(header))
    for name in REAL_FILES:
        path = FIXTURES / name
        if not path.exists():
            continue
        row = bench_tiled(engine, path)
        print(
            f"{row['file']:<28} {row['action']:<7} {row['diff']:>8.1f} "
            f"{row['ocr']:>9.1f} {row['total']:>9.1f} {row['tiles']:>8}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
