"""P4 acceptance check: run the real pipeline on the real screenshots.

It prints what the pipeline does with the three real game screenshots:

* **real_1**: the "User ID" watermark must never reach the overlay;
* **real_2**: the Mulan dialogue must be translated;
* **real_3**: the garbage must be gone and the Terminal blocks must not
  stay on the screen.

Usage::

    python scripts/verify_real.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import cv2

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.cache import TranslationCache
from src.capture import frame_from_image
from src.config import load_config
from src.glossary import Glossary
from src.ocr import OCREngine
from src.pipeline import Pipeline, Translator
from src.translator import create_engine

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "real"

GARBAGE = [
    "MAX Ca ngoi Acent Hallowed reach Expration: 100%",
    "Lahai-Roi: Bang tai cac tu cuoi",
    "Tran That",
    "Thang 26 7",
]

NOISE = ["User ID: 906042256", "Activate Windows", "Go to Settings to activate Windows"]


def run(name: str, translator) -> None:
    path = FIXTURES / name
    if not path.exists():
        print(f"missing fixture: {path}")
        return
    image = cv2.imread(str(path))

    config = load_config()
    config.debounce_ms = 0
    config.timings_log_enabled = False
    pipeline = Pipeline(config, ocr_engine=OCREngine(), translator=translator)

    result = pipeline.process_frame(frame_from_image(image))

    print("=" * 78)
    print(name)
    print("=" * 78)
    print(
        f"filter: {result.filter_report.describe()}  "
        f"roi={result.roi_action}  total={result.timings.total:.0f} ms"
    )
    print("-- the blocks that reach the overlay:")
    for block in result.blocks:
        if not block.translation.strip():
            continue
        print(f"   EN : {block.block.text}")
        print(f"   VI : {block.translation}")

    overlay_text = " ".join(
        f"{b.block.text} {b.translation}" for b in result.blocks if b.translation.strip()
    )
    print("-- the checks:")
    for garbage in GARBAGE:
        ok = garbage not in overlay_text
        print(f"   [{'OK' if ok else 'FAIL'}] the garbage {garbage!r} is not shown")
    for noise in NOISE:
        ok = noise not in overlay_text
        print(f"   [{'OK' if ok else 'FAIL'}] the noise {noise!r} is not shown")
    print()


def main() -> int:
    config = load_config()
    engine = create_engine(config.translation.engine, device=config.translation.device)
    engine.load()
    cache = TranslationCache(PROJECT_ROOT / "data" / "verify_cache.db")
    glossary = Glossary.from_file(config.glossary_path)
    translator = Translator(
        engine,
        cache,
        glossary,
        split_sentences=config.translation.split_sentences,
    )
    try:
        for name in (
            "real_1_open_world.png",
            "real_2_dialogue_mulan.png",
            "real_3_stale_overlays.png",
        ):
            run(name, translator)
    finally:
        cache.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
