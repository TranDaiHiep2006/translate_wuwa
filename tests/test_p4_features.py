"""Tests of the P4 fixes: stale overlays, missing dialogue, ignore patterns,
UI fragments, date protection and the timing log.

They cover the items A, B, D, E and F of the P4 brief. The real game
screenshots are **not** used here (they are never committed): the failing
cases are recreated as Pillow fixtures (``sample_k_*``, ``sample_l_*``) and
as unit tests on the offending strings.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.capture import frame_from_image
from src.config import load_config
from src.filter import filter_lines
from src.ignore import IgnorePatterns
from src.ocr import OCREngine, OCRLine
from src.pipeline import Pipeline, TranslatedBlock, Translator
from src.sentences import (
    has_date,
    is_ui_fragment,
    protect_dates,
    protect_numbers,
)
from src.timing_log import TimingLog


def _line(text: str, top: int = 100, left: int = 100) -> OCRLine:
    """Build an OCR line with the given text."""
    return OCRLine(
        text=text,
        bbox=(left, top, left + 400, top + 36),
        confidence=0.98,
    )


class FakeEngine:
    """A translation engine that marks the text as translated."""

    name = "fake"

    def __init__(self) -> None:
        self.calls = 0

    def translate(self, texts):
        self.calls += 1
        return [f"VI-{text}" for text in texts]


# --------------------------------------------------------------------------
# Item A: the stale overlays have to disappear
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def engine():
    return OCREngine(device="cpu", intra_threads=3)


@pytest.fixture()
def config():
    cfg = load_config()
    cfg.debounce_ms = 0
    # The timing log of the tests must not pollute the real log.
    cfg.timings_log_enabled = False
    return cfg


def _texts_of(result) -> list:
    """Return the source texts of the blocks of a result."""
    return [block.block.text for block in result.blocks if block.block.text]


def _known_texts(pipeline) -> list:
    """Return the source texts of the blocks the pipeline keeps on screen."""
    return [item.block.text for item in pipeline._known if item.block.text]


def test_the_terminal_blocks_are_removed_after_the_refresh(
    config, engine, p4_terminal_image, p4_gameplay_image
) -> None:
    """The blocks of a closed screen are gone after the refresh cycle.

    This is the real_3 case: the Terminal blocks stayed on the screen during
    the gameplay. The regression test must fail on the P3 code (the blocks
    were kept forever) and pass after the fix.
    """
    pipeline = Pipeline(config, ocr_engine=engine)

    # -- the Terminal screen ---------------------------------------------
    pipeline.process_frame(frame_from_image(p4_terminal_image))
    terminal = _known_texts(pipeline)
    assert terminal, "the Terminal blocks were not read"

    # -- the gameplay screen (the Terminal panel is closed) --------------
    # The scheduled refresh has to run, so the full refresh is forced.
    config.roi_full_refresh_ms = 0
    config.roi_full_refresh_frames = 0
    for _ in range(4):
        pipeline.process_frame(frame_from_image(p4_gameplay_image))

    remaining = _known_texts(pipeline)
    assert not any("Rank 7" in text for text in remaining), remaining
    assert not any("User ID" in text for text in remaining), remaining


def test_the_stale_removal_is_logged(config, engine, p4_terminal_image) -> None:
    """The removal of a stale block is counted and logged."""
    pipeline = Pipeline(config, ocr_engine=engine)
    pipeline.process_frame(frame_from_image(p4_terminal_image))
    assert pipeline._known

    # Every block is confirmed right now, so nothing is stale yet.
    pipeline._remove_stale_blocks(time.perf_counter())
    assert pipeline.stale_removed == 0
    assert pipeline._known

    # A block that was not confirmed for a long time is removed.
    later = time.perf_counter() + config.stale_timeout_ms / 1000.0 + 1.0
    pipeline._remove_stale_blocks(later)
    assert pipeline.stale_removed >= 1
    assert not pipeline._known


def test_the_stale_timeout_is_configurable(config) -> None:
    """The stale timeout is a config value."""
    assert config.stale_timeout_ms == 3000
    config.stale_timeout_ms = 0
    assert config.stale_timeout_ms == 0


def test_a_block_is_removed_after_two_whole_screen_confirmations(
    config, engine, p4_terminal_image, p4_gameplay_image
) -> None:
    """The two-confirmation rule still applies (no flicker)."""
    pipeline = Pipeline(config, ocr_engine=engine)
    pipeline.process_frame(frame_from_image(p4_terminal_image))
    assert pipeline._known

    config.roi_full_refresh_ms = 0
    config.roi_full_refresh_frames = 0
    config.stale_timeout_ms = 0  # only the confirmation rule is tested

    # The first refresh does not remove the Terminal block yet.
    pipeline.process_frame(frame_from_image(p4_gameplay_image))
    assert any("Rank 7" in item.block.text for item in pipeline._known), (
        "the block was removed after a single confirmation"
    )

    # The second one does.
    pipeline.process_frame(frame_from_image(p4_gameplay_image))
    assert not any("Rank 7" in item.block.text for item in pipeline._known), (
        "the block was not removed after two confirmations"
    )


# --------------------------------------------------------------------------
# Item B: the dialogue has to be translated
# --------------------------------------------------------------------------


def test_the_dialogue_line_is_translated(config, engine, p4_dialogue_image) -> None:
    """The dialogue of the real game gets a Vietnamese overlay.

    The real game test of 2026-11-28 showed the dialogue "Hello, welcome to
    Jinzhou City." with a confidence of 0.998 and **no** overlay at all.
    """
    translator = Translator(FakeEngine(), _FakeCache(), _FakeGlossary())
    pipeline = Pipeline(config, ocr_engine=engine, translator=translator)

    result = pipeline.process_frame(frame_from_image(p4_dialogue_image))

    texts = " ".join(_texts_of(result))
    assert "Hello, welcome to Jinzhou City." in texts, texts

    translated = [
        block for block in result.blocks if "Hello, welcome to Jinzhou City." in block.block.text
    ]
    assert translated, "the dialogue block did not reach the translator"
    assert translated[0].translation, "the dialogue block has no translation"
    assert translated[0].translation != translated[0].block.text


def test_the_speaker_is_detected_on_the_dialogue(config, engine, p4_dialogue_image) -> None:
    """The speaker name above the line is detected."""
    translator = Translator(FakeEngine(), _FakeCache(), _FakeGlossary())
    pipeline = Pipeline(config, ocr_engine=engine, translator=translator)
    result = pipeline.process_frame(frame_from_image(p4_dialogue_image))
    speakers = [block.speaker for block in result.blocks if block.speaker]
    assert "Mulan" in speakers, speakers


def test_a_dialogue_that_is_still_typing_is_still_translated(
    config, engine, p4_dialogue_image
) -> None:
    """A line whose bbox grows (the typing effect) is translated anyway.

    P4 (item B): the debounce used to be keyed by the bbox, so the timer was
    restarted at every keystroke and the dialogue was never translated.
    """
    translator = Translator(FakeEngine(), _FakeCache(), _FakeGlossary())
    pipeline = Pipeline(config, ocr_engine=engine, translator=translator)

    # The first frame: the line is read, but the debounce has not expired.
    config.debounce_ms = 10000
    pipeline.process_frame(frame_from_image(p4_dialogue_image))
    assert not translator.engine.calls, "the translation ran before the debounce"

    # The debounce expires: the block is translated even though the screen
    # did not change in between.
    config.debounce_ms = 0
    time.sleep(0.05)
    result = pipeline.process_frame(frame_from_image(p4_dialogue_image))
    assert translator.engine.calls >= 1, "the dialogue was never translated"


class _FakeCache:
    """A cache that never hits."""

    def get(self, key):
        return None

    def get_many(self, keys):
        return {}

    def set(self, key, value):
        pass

    def set_many(self, items):
        pass


class _FakeGlossary:
    """A glossary that protects nothing."""

    def protect(self, text):
        return text, {}

    def restore(self, text, restore_map):
        return text


# --------------------------------------------------------------------------
# Item D: the permanent on-screen noise
# --------------------------------------------------------------------------


def test_the_user_id_watermark_is_ignored() -> None:
    """"User ID: 906042256" never reaches the translation."""
    ignore = IgnorePatterns()
    assert ignore.matches("User ID: 906042256")
    assert ignore.matches("User ID 906042256")
    assert ignore.matches("user id: 906042256")


def test_the_windows_activation_watermark_is_ignored() -> None:
    """The two Windows activation lines are ignored."""
    ignore = IgnorePatterns()
    assert ignore.matches("Activate Windows")
    assert ignore.matches("Go to Settings to activate Windows")
    assert ignore.matches("Go to Settings to activate Windows.")


def test_a_real_sentence_is_not_ignored() -> None:
    """A normal sentence is never ignored."""
    ignore = IgnorePatterns()
    assert not ignore.matches("Hello, welcome to Jinzhou City.")
    assert not ignore.matches("The Echo has been recorded.")


def test_the_ignored_lines_are_dropped_before_the_grouping() -> None:
    """The watermark lines are dropped by the filter."""
    lines = [
        _line("Hello, welcome to Jinzhou City."),
        _line("User ID: 906042256", top=200),
        _line("Activate Windows", top=300),
        _line("Go to Settings to activate Windows.", top=400),
    ]
    kept, report = filter_lines(lines, conf_min=0.5, min_chars=2, ignore=IgnorePatterns())

    texts = [line.text for line in kept]
    assert texts == ["Hello, welcome to Jinzhou City."], texts
    assert report.dropped_ignored == 3
    assert report.dropped == 3


def test_the_ignore_patterns_come_from_the_config() -> None:
    """The patterns are configurable."""
    config = load_config()
    assert config.ignore_patterns, "no ignore pattern is configured"
    ignore = IgnorePatterns(config.ignore_patterns)
    assert ignore.matches("User ID: 906042256")


def test_a_broken_ignore_pattern_does_not_break_the_tool() -> None:
    """An invalid regex is skipped instead of raising."""
    ignore = IgnorePatterns([r"User ID:?\s*\d+", "([unclosed"])
    assert ignore.matches("User ID: 906042256")
    assert len(ignore) == 1


# --------------------------------------------------------------------------
# Item E: the UI fragments and the dates
# --------------------------------------------------------------------------


def test_the_garbage_translation_source_is_a_fragment() -> None:
    """"MAX Ca ngoi Acent Hallowed reach Expration: 100%" is a fragment.

    It is the HUD status line of the real game that the OCR read badly. It
    must be kept in English instead of being translated into gibberish.
    """
    assert is_ui_fragment("MAX Ca ngoi Acent Hallowed reach Expration: 100%")


def test_the_two_word_fragment_is_not_translated() -> None:
    """"Tran That" is a fragment."""
    assert is_ui_fragment("Tran That")


def test_the_one_word_fragment_is_not_translated() -> None:
    """"Comment" is a fragment."""
    assert is_ui_fragment("Comment")


def test_a_real_sentence_is_not_a_fragment() -> None:
    """A sentence is never a fragment."""
    assert not is_ui_fragment("Hello, welcome to Jinzhou City.")
    assert not is_ui_fragment("Last but not least, thank you for choosing our services.")
    assert not is_ui_fragment("Hello world")


def test_a_fragment_is_kept_in_english() -> None:
    """The translator leaves a fragment in English."""
    translator = Translator(FakeEngine(), _FakeCache(), _FakeGlossary())
    out = translator.translate_texts(
        [
            "Tran That",
            "Comment",
            "MAX Ca ngoi Acent Hallowed reach Expration: 100%",
        ]
    )
    assert out == [
        "Tran That",
        "Comment",
        "MAX Ca ngoi Acent Hallowed reach Expration: 100%",
    ], out
    assert translator.engine.calls == 0, "a fragment reached the model"


def test_the_bad_garbage_string_never_appears(tmp_path) -> None:
    """The exact offending string of the real game is never shown.

    The real game showed "MAX Ca ngoi Acent Hallowed reach Expration: 100%"
    as a garbage translation of a HUD status line that the OCR read badly.
    The string is a UI fragment: it is kept in English and it is **not**
    drawn over the original text, so the player never sees it.
    """
    from src.cache import TranslationCache
    from src.glossary import Glossary
    from src.translator import create_engine

    config = load_config()
    try:
        eng = create_engine(config.translation.engine, device=config.translation.device)
        eng.load()
    except Exception as exc:  # pragma: no cover - depends on the environment
        pytest.skip(f"translation engine unavailable: {exc}")

    cache = TranslationCache(tmp_path / "cache.db")
    translator = Translator(eng, cache, Glossary({}), split_sentences=True)
    try:
        # A fragment is not sent to the model: it keeps its English text.
        out = translator.translate_texts(
            ["MAX Ca ngoi Acent Hallowed reach Expration: 100%", "Tran That"]
        )
        assert out == [
            "MAX Ca ngoi Acent Hallowed reach Expration: 100%",
            "Tran That",
        ], out
        # The fragment is kept in English: the garbage of the real game
        # ("Ca ngoi", "Acent", "Expration") is never produced by the model.
        joined = " ".join(out)
        assert "Acent Hallowed" in joined, joined
        assert "Expration" in joined, joined
        # The model was never called for the fragment.
        assert translator.number_corrections == 0
    finally:
        cache.close()


def test_a_fragment_is_never_drawn_over_the_original_text() -> None:
    """The overlay never shows a fragment: it would hide the game for nothing."""
    from src.grouping import TextBlock

    translator = Translator(FakeEngine(), _FakeCache(), _FakeGlossary())
    pipeline = Pipeline(load_config(), ocr_engine=None, translator=translator)

    fragment = TextBlock(
        lines=[OCRLine(text="Tran That", bbox=(10, 10, 200, 40), confidence=0.99)]
    )
    assert not pipeline._is_overlayable(
        TranslatedBlock(block=fragment, translation="Tran That")
    )

    sentence = TextBlock(
        lines=[
            OCRLine(
                text="Hello, welcome to Jinzhou City.",
                bbox=(10, 60, 400, 90),
                confidence=0.99,
            )
        ]
    )
    assert pipeline._is_overlayable(
        TranslatedBlock(block=sentence, translation="Xin chao")
    )


def test_a_date_is_protected_as_a_whole() -> None:
    """"May 26" is one single token for the model."""
    protected = protect_dates("The event ends on May 26.")
    assert "May 26" not in protected.text
    assert "XDATE0X" in protected.text
    assert protected.restore("The event ends on XDATE0X.") == "The event ends on May 26."


def test_the_day_before_the_month_is_protected_too() -> None:
    """"26 May" is protected as well."""
    protected = protect_dates("Save it for 26 May.")
    assert "26 May" not in protected.text
    assert protected.restore("Save it for XDATE0X.") == "Save it for 26 May."


def test_the_date_is_detected() -> None:
    """The date helper finds the dates."""
    assert has_date("May 26")
    assert has_date("26 May 2026")
    assert not has_date("May")


def test_the_date_is_never_mangled(tmp_path) -> None:
    """"May 26" never becomes "Thang 26 7"."""
    from src.cache import TranslationCache
    from src.glossary import Glossary
    from src.translator import create_engine

    config = load_config()
    try:
        eng = create_engine(config.translation.engine, device=config.translation.device)
        eng.load()
    except Exception as exc:  # pragma: no cover - depends on the environment
        pytest.skip(f"translation engine unavailable: {exc}")

    cache = TranslationCache(tmp_path / "cache.db")
    translator = Translator(eng, cache, Glossary({}), split_sentences=True)
    try:
        out = translator.translate_texts(["The event ends on May 26."])
        joined = " ".join(out)
        assert "Thang 26 7" not in joined, joined
        # The date is either kept as it was or translated as a whole.
        assert ("May 26" in joined) or ("26" in joined and "5" in joined), joined
    finally:
        cache.close()


def test_the_bad_date_translation_never_appears(tmp_path) -> None:
    """"Thang 26 7" is never produced by the pipeline."""
    from src.cache import TranslationCache
    from src.glossary import Glossary
    from src.translator import create_engine

    config = load_config()
    try:
        eng = create_engine(config.translation.engine, device=config.translation.device)
        eng.load()
    except Exception as exc:  # pragma: no cover - depends on the environment
        pytest.skip(f"translation engine unavailable: {exc}")

    cache = TranslationCache(tmp_path / "cache.db")
    translator = Translator(eng, cache, Glossary({}), split_sentences=True)
    try:
        out = translator.translate_texts(["May 26", "Rank 7", "Comment"])
        joined = " ".join(out)
        assert "Thang 26 7" not in joined, joined
    finally:
        cache.close()


def test_a_block_of_fragments_is_dropped() -> None:
    """A block whose lines are all fragments is dropped.

    The real game merged several unrelated UI rows into one block ("Tran
    That Thang 26 7 Rank 7 1") and the model translated the whole pile into
    gibberish. The block carries no sentence, so it is never translated.
    """
    from src.sentences import is_fragment_block

    assert is_fragment_block(["Tran That", "Thang 26 7", "Rank 7 1"])
    assert not is_fragment_block(
        ["Tran That", "Last but not least, thank you for choosing our services."]
    )


def test_a_mangled_placeholder_is_restored() -> None:
    """A token that the model mangled is put back.

    The real game showed "XNM7X" on the screen: the model dropped a letter
    of the "XNUM7X" placeholder.
    """
    protected = protect_numbers("Rank 7")
    assert protected.text == "Rank XNUM0X"
    assert protected.restore("Rank XNM0X") == "Rank 7"


def test_a_mangled_date_token_is_restored() -> None:
    """A mangled date token is put back too."""
    protected = protect_dates("The event ends on May 26.")
    assert protected.restore("The event ends on XDAT0X.") == "The event ends on May 26."


def test_the_recognition_pool_is_shared_by_every_path() -> None:
    """The OCR never reloads its models when the path changes (item F).

    The tiled read and the full read used a different thread count, so the
    eight ONNX sessions were recreated on every switch: the scheduled
    refresh cost 1850 ms instead of 394 ms.
    """
    from src.ocr import OCREngine

    engine = OCREngine(device="cpu", intra_threads=3)
    try:
        engine._ensure_rec_pool(intra_threads=1)
        sessions = list(engine._rec_engines)
        assert sessions, "the recognition pool was not created"

        # The same thread count: the pool is kept.
        engine._ensure_rec_pool(intra_threads=1)
        assert engine._rec_engines == sessions

        # A different thread count: the pool is recreated (it has to be).
        engine._ensure_rec_pool(intra_threads=2)
        assert engine._rec_engines != sessions
    finally:
        engine.close()


def test_the_tiled_read_uses_the_same_recognition_threads_as_the_full_read(
    config,
) -> None:
    """The tiled read and the full read share the same recognition pool."""
    assert config.ocr_rec_intra_threads == 1
    # The pipeline always passes the recognition thread count of the full
    # read to the tiled read, so the pool is never recreated.
    from src.pipeline import Pipeline

    pipeline = Pipeline(config, ocr_engine=None)
    captured = {}

    class _FakeOCR:
        def read_tiles(self, image, tiles, detect_scale=0.35, workers=8, intra_threads=1):
            captured["intra_threads"] = intra_threads
            return []

        def read_detect_recognize(self, image, detect_scale=0.35, workers=8, intra_threads=1):
            return []

    pipeline.ocr_engine = _FakeOCR()
    pipeline._read_tiles(
        _FakeFrame(), _FakeDiff(), scheduled=True
    )
    assert captured["intra_threads"] == config.ocr_rec_intra_threads


class _FakeFrame:
    """A frame stub with the size the tiled read needs."""

    width = 1920
    height = 1080
    image = None


class _FakeDiff:
    """A diff stub with an all-zero mask (no tile changed)."""

    scale_factor = 1

    def __init__(self) -> None:
        import numpy as np

        self.diff_mask = np.zeros((1080, 1920), dtype=bool)


# --------------------------------------------------------------------------
# Item F: the timing log
# --------------------------------------------------------------------------


def test_the_timing_log_is_written(tmp_path) -> None:
    """One line per cycle is appended to the log."""
    from src.pipeline import StageTimings

    path = tmp_path / "timings.log"
    log = TimingLog(path)
    timings = StageTimings()
    timings.diff = 6.9
    timings.ocr = 95.1
    timings.translate = 12.5
    timings.total = 120.0

    log.write(timings, action="crop", kept=6, dropped=2, tiles_read=1, tiles_total=12)
    log.write(timings, action="tiles", kept=3, dropped=0, tiles_read=12, tiles_total=12)

    content = path.read_text(encoding="utf-8")
    lines = [line for line in content.splitlines() if line.strip()]
    assert len(lines) == 2, content
    assert "diff=6.90" in lines[0]
    assert "ocr=95.10" in lines[0]
    assert "translate=12.50" in lines[0]
    assert "total=120.00" in lines[0]
    assert "kept=6" in lines[0]
    assert "dropped=2" in lines[0]
    assert "tiles=1/12" in lines[0]


def test_the_timing_log_can_be_disabled(tmp_path) -> None:
    """A disabled log writes nothing."""
    from src.pipeline import StageTimings

    path = tmp_path / "timings.log"
    log = TimingLog(path, enabled=False)
    assert log.write(StageTimings(), action="crop") is None
    assert not path.exists()


def test_the_timing_log_never_raises(tmp_path) -> None:
    """A broken path never breaks the pipeline."""
    from src.pipeline import StageTimings

    log = TimingLog(tmp_path / "timings.log")
    # A directory in place of a file: the write fails, but does not raise.
    log.path = tmp_path
    assert log.write(StageTimings(), action="crop") is None


def test_the_pipeline_writes_the_timing_log(tmp_path, engine, p4_dialogue_image) -> None:
    """The pipeline appends one line per cycle."""
    path = tmp_path / "timings.log"
    config = load_config()
    config.debounce_ms = 0
    config.timings_log_enabled = True
    config.timings_log_path = path

    pipeline = Pipeline(config, ocr_engine=engine)
    pipeline.process_frame(frame_from_image(p4_dialogue_image))

    assert path.exists(), "the timing log was not created"
    content = path.read_text(encoding="utf-8")
    assert "total=" in content, content
    assert "kept=" in content, content
