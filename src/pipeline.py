"""The pipeline: connect capture -> diff -> OCR -> filter -> group -> debounce
-> cache -> glossary -> translate -> overlay.

The pipeline measures the time spent in every stage so ``scripts/bench.py`` can
print real numbers.

P3 changes:

* **Item A** - the changed area is split into several disjoint regions that
  are read in parallel, and the scheduled refresh reads the frame as a grid of
  tiles (only the changed tiles are read).
* **Item B** - the frame differencing runs on a downscaled frame.
* **Item C** - the translation runs in a background thread, so the OCR of the
  next frame overlaps the translation of the current one.
* **Item D** - the grouping gaps are derived from the measured font height.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .cache import TranslationCache, normalize
from .capture import Frame
from .change import DiffResult, frame_diff, refine_mask, scale_box
from .config import Config
from .filter import FilterReport, filter_lines
from .glossary import Glossary
from .grouping import TextBlock, adaptive_gaps, build_blocks
from .ignore import IgnorePatterns
from .ocr import OCREngine, OCRLine
from .roi import (
    ROI_CROP,
    ROI_FULL,
    ROI_SKIP,
    ROI_TILES,
    ROIResult,
    TileResult,
    bbox_area,
    bbox_union,
    changed_area,
    compute_roi,
    compute_tiles,
    connected_regions,
    dedupe_lines,
    merge_small_regions,
    offset_lines,
)
from .sentences import (
    ProtectedText,
    Sentence,
    is_fragment_block,
    is_ui_fragment,
    join_sentences,
    protect_dates,
    protect_numbers,
    restore_numbers,
    split_sentences,
)
from .speakers import DEFAULT_VOCABULARY, SpeakerVocabulary
from .timing_log import TimingLog
from .translator import BaseEngine

logger = logging.getLogger(__name__)


@dataclass
class StageTimings:
    """Time spent in every stage of one pipeline iteration (milliseconds).

    The HUD and the bench script read the very same object, so the numbers
    on the screen are the numbers of the benchmark.
    """

    capture: float = 0.0
    diff: float = 0.0
    ocr: float = 0.0
    filter: float = 0.0
    group: float = 0.0
    translate: float = 0.0
    render: float = 0.0
    total: float = 0.0

    def as_dict(self) -> Dict[str, float]:
        return {
            "capture": round(self.capture, 2),
            "diff": round(self.diff, 2),
            "ocr": round(self.ocr, 2),
            "filter": round(self.filter, 2),
            "group": round(self.group, 2),
            "translate": round(self.translate, 2),
            "render": round(self.render, 2),
            "total": round(self.total, 2),
        }

    def add(self, other: "StageTimings") -> None:
        """Add the timings of another iteration to this one."""
        self.capture += other.capture
        self.diff += other.diff
        self.ocr += other.ocr
        self.filter += other.filter
        self.group += other.group
        self.translate += other.translate
        self.render += other.render
        self.total += other.total


@dataclass
class TranslatedBlock:
    """A block with its Vietnamese translation."""

    block: TextBlock
    translation: str
    speaker: Optional[str] = None
    from_cache: bool = False

    @property
    def display_text(self) -> str:
        if self.speaker:
            return f"{self.speaker}: {self.translation}"
        return self.translation


@dataclass
class PipelineResult:
    """The result of one pipeline iteration."""

    blocks: List[TranslatedBlock] = field(default_factory=list)
    timings: StageTimings = field(default_factory=StageTimings)
    frame_changed: bool = True
    filter_report: FilterReport = field(default_factory=FilterReport)
    cache_hits: int = 0
    cache_misses: int = 0
    newly_translated: List[TranslatedBlock] = field(default_factory=list)
    roi_action: str = ROI_FULL
    roi_rect: Optional[Tuple[int, int, int, int]] = None
    roi_regions: List[Tuple[int, int, int, int]] = field(default_factory=list)
    tiles_read: int = 0
    tiles_total: int = 0
    # The blocks whose translation was handed over to the background
    # translator (item C of P3). They are not translated yet.
    pending_blocks: List[TextBlock] = field(default_factory=list)


class Translator:
    """Wraps a translation engine with glossary protection and caching.

    A block is translated sentence by sentence (when enabled), and every
    number of a sentence is protected by a placeholder, so the model can never
    lose a digit. The cache is used per sentence *and* per block.
    """

    def __init__(
        self,
        engine: BaseEngine,
        cache: TranslationCache,
        glossary: Glossary,
        split_sentences: bool = True,
        vocabulary: Optional[SpeakerVocabulary] = None,
        skip_ui_labels: bool = True,
    ) -> None:
        self.engine = engine
        self.cache = cache
        self.glossary = glossary
        self.split_sentences = split_sentences
        self.vocabulary = vocabulary or DEFAULT_VOCABULARY
        self.skip_ui_labels = skip_ui_labels
        self.number_corrections = 0
        # The translations of the sentences of the current batch.
        self._sentence_cache: Dict[Tuple[int, int], str] = {}

    # -- helpers -----------------------------------------------------------
    def _protect(self, text: str) -> Tuple[str, ProtectedText, Dict[str, str]]:
        """Protect the text before it reaches the model.

        The order matters: the **dates** are protected first (a date is a
        whole thing: "May 26" must never become "Thang 26 7"), then the
        glossary, then the numbers. The restore map holds the glossary
        tokens **and** the date tokens, so one restore puts everything back.
        """
        dates = protect_dates(text)
        protected_text, glossary_map = self.glossary.protect(dates.text)
        numbers = protect_numbers(protected_text)
        restore_map = dict(glossary_map)
        restore_map.update(dates.restore_map)
        # The index map holds the date and the number of every placeholder,
        # so a token that the model mangled ("XNM7X") can be restored too.
        numbers.index_map.update(dates.index_map)
        return numbers.text, numbers, restore_map

    def _restore(
        self,
        translated: str,
        original: str,
        numbers: ProtectedText,
        restore_map: Dict[str, str],
    ) -> Tuple[str, bool]:
        """Restore the glossary and the numbers, with the digit safety net."""
        restored = self.glossary.restore(translated, restore_map)
        fixed, corrected = restore_numbers(restored, original, numbers)
        if corrected:
            self.number_corrections += 1
            logger.warning(
                "the model mangled the digits of %r, they were restored", original
            )
        return fixed, corrected

    def _split(self, text: str) -> List[Sentence]:
        """Split a block into the sentences that are translated separately."""
        if not self.split_sentences:
            return [Sentence(text=text, separator="")]
        sentences = split_sentences(text)
        return sentences or [Sentence(text=text, separator="")]

    def _is_ui_label(self, text: str) -> bool:
        """Return True when the whole text is a UI label.

        A menu header ("Quest", "Inventory", ...) is not translated: it keeps
        its English name, because the player looks for the original label in
        the menu.
        """
        if not self.skip_ui_labels:
            return False
        stripped = text.strip()
        if not stripped or len(stripped.split()) > 2:
            return False
        return self.vocabulary.is_ui_label(stripped)

    def _is_ui_fragment(self, text: str) -> bool:
        """Return True when the whole text is a short UI fragment.

        P4 (item E): a block of 1-2 words with no sentence structure is a
        fragment of the game UI, not something that should be translated.
        The real game test of 2026-11-28 produced the garbage translations
        "MAX Ca ngoi Acent Hallowed reach Expration: 100%", "Tran That"
        and "Comment" from exactly such fragments.

        This is an **additional** rule: the known UI labels
        (:meth:`_is_ui_label`) still work, they are just one of the ways a
        fragment is recognised.
        """
        if not self.skip_ui_labels:
            return False
        stripped = text.strip()
        if not stripped:
            return False
        if self.vocabulary.is_ui_label(stripped):
            return True
        return is_ui_fragment(stripped)

    def is_fragment(self, text: str) -> bool:
        """Return True when the whole text is a short UI fragment.

        The public form of :meth:`_is_ui_fragment`, so the pipeline can
        leave a fragment out of the overlay (P4, item E).
        """
        return self._is_ui_fragment(text)

    def is_known_label(self, text: str) -> bool:
        """Return True when the text is one of the known UI labels.

        A known label ("Quest", "Skill", "Inventory", ...) is a menu header:
        it is kept in English, but it is still shown, because the player
        looks for the original name in the menu. An **unknown** fragment
        ("Tran That", "Comment") is garbage that the OCR read badly: it is
        not shown at all.
        """
        if not self.skip_ui_labels:
            return False
        stripped = (text or "").strip()
        if not stripped:
            return False
        return self.vocabulary.is_ui_label(stripped)

    def clear_sentence_cache(self) -> None:
        """Forget the sentence translations of the current batch."""
        self._sentence_cache = {}

    # -- API ---------------------------------------------------------------
    def translate_texts(self, texts: Sequence[str]) -> List[str]:
        """Translate a batch of blocks, using the cache when possible.

        Every block is split into sentences; each sentence is cached on its
        own, so a repeated sentence is a cache hit even when the surrounding
        block changed. Returns the translations in the same order as
        ``texts``.
        """
        if not texts:
            return []

        # -- level 1: the whole block ------------------------------------
        block_keys = [normalize(t) for t in texts]
        cached_blocks = self.cache.get_many(block_keys)
        results: List[Optional[str]] = [None] * len(texts)

        pending: List[Tuple[int, str]] = []
        for index, key in enumerate(block_keys):
            hit = cached_blocks.get(key)
            if hit is not None:
                results[index] = hit
            else:
                pending.append((index, texts[index]))

        # A block that is only a UI label or a short UI fragment is not
        # translated at all (P4, item E).
        for index, text in list(pending):
            if self._is_ui_fragment(text):
                results[index] = text
                pending.remove((index, text))
                self.cache.set(normalize(text), text)

        # -- level 2: every sentence of the block -------------------------
        split_blocks: List[Tuple[int, List[Sentence]]] = []
        sentence_jobs: List[Tuple[int, int, Sentence]] = []
        for block_index, text in pending:
            sentences = self._split(text)
            split_blocks.append((block_index, sentences))
            for sentence_index, sentence in enumerate(sentences):
                sentence_jobs.append((block_index, sentence_index, sentence))

        sentence_keys = [normalize(job[2].text) for job in sentence_jobs]
        cached_sentences = self.cache.get_many(sentence_keys)

        to_translate: List[Tuple[int, int, Sentence]] = []
        for position, job in enumerate(sentence_jobs):
            hit = cached_sentences.get(sentence_keys[position])
            if hit is None:
                to_translate.append(job)
            else:
                self._sentence_cache[(job[0], job[1])] = hit

        if to_translate:
            protected: List[str] = []
            numbers: List[ProtectedText] = []
            restore_maps: List[Dict[str, str]] = []
            originals: List[str] = []
            for _, _, sentence in to_translate:
                text, num, restore_map = self._protect(sentence.text)
                protected.append(text)
                numbers.append(num)
                restore_maps.append(restore_map)
                originals.append(sentence.text)

            raw = self.engine.translate(protected)
            new_items: List[Tuple[str, str]] = []
            for position, (block_index, sentence_index, sentence) in enumerate(
                to_translate
            ):
                restored, _ = self._restore(
                    raw[position],
                    originals[position],
                    numbers[position],
                    restore_maps[position],
                )
                self._sentence_cache[(block_index, sentence_index)] = restored
                new_items.append((normalize(originals[position]), restored))
            self.cache.set_many(new_items)

        # -- rebuild the blocks ------------------------------------------
        for block_index, sentences in split_blocks:
            pieces = []
            for sentence_index, sentence in enumerate(sentences):
                piece = self._sentence_cache.get((block_index, sentence_index))
                if piece is None:  # pragma: no cover - defensive
                    piece = sentence.text
                pieces.append(piece)
            translation = join_sentences(
                [
                    Sentence(text=piece, separator=sentence.separator)
                    for piece, sentence in zip(pieces, sentences)
                ]
            )
            results[block_index] = translation
            self.cache.set(normalize(texts[block_index]), translation)

        return [r if r is not None else "" for r in results]


class Pipeline:
    """The full translation pipeline."""

    def __init__(
        self,
        config: Config,
        ocr_engine: Optional[OCREngine] = None,
        translator: Optional[Translator] = None,
        vocabulary: Optional[SpeakerVocabulary] = None,
    ) -> None:
        self.config = config
        self.ocr_engine = ocr_engine or OCREngine(
            device=config.translation.device,
            intra_threads=config.ocr_intra_threads,
            pool_size=max(config.roi_workers, config.tile_workers),
        )
        self.translator = translator
        if vocabulary is None and config.speaker.enabled:
            vocabulary = SpeakerVocabulary.from_files(
                config.speaker.ui_labels_path, config.speaker.roster_path
            )
        self.vocabulary = vocabulary
        # The text that must never be translated (P4, item D): the game
        # watermark, the Windows activation watermark, ...
        self.ignore = IgnorePatterns(config.ignore_patterns)
        self._previous_frame: Optional[np.ndarray] = None
        # block key -> first time we saw this block (debounce bookkeeping)
        self._pending: Dict[str, float] = {}
        # The blocks that are still settling (their debounce has not expired
        # yet). They are remembered so they can be translated as soon as the
        # debounce expires, even when the OCR does not read them again
        # (P4, item B).
        self._settling: Dict[str, TextBlock] = {}
        # The blocks that are currently on the screen.
        self._known: List[TranslatedBlock] = []
        # The number of consecutive full frame refreshes that did not confirm
        # a block (only used for the blocks outside the ROI).
        self._missing: Dict[str, int] = {}
        # The full frame is re-read every X ms / X frames.
        self._last_full_ocr: float = 0.0
        self._frames_since_full: int = 0
        # The background translator (item C of P3). When it is set, the
        # translation of a frame happens in that thread and overlaps the OCR
        # of the next frame.
        self._async_translator = None
        # The timestamp of the frame that is being processed.
        self._frame_captured_at: float = 0.0
        # The last time every known block was confirmed on the screen
        # (P4, item A). A block that has not been confirmed for
        # ``stale_timeout_ms`` is removed, so an overlay can never stay on
        # the screen forever.
        self._last_seen: Dict[str, float] = {}
        # The number of blocks that were removed because they were stale.
        self.stale_removed: int = 0
        # The timing log (P4, item F).
        self._timing_log = TimingLog(config.timings_log_path, enabled=config.timings_log_enabled)

    # -- async translation --------------------------------------------------
    def set_async_translator(self, async_translator) -> None:
        """Use a background translator instead of the blocking one."""
        self._async_translator = async_translator

    def _submit_async(self, blocks: List[TextBlock]) -> None:
        """Hand the blocks over to the background translator."""
        if self._async_translator is None:
            return
        self._async_translator.submit(blocks, captured_at=self._frame_captured_at)

    def collect_translations(self) -> List[TranslatedBlock]:
        """Return the translations that the background worker has finished.

        Never blocks: the results that are not ready stay in the worker and
        are collected by the next call.
        """
        if self._async_translator is None:
            return []
        return [outcome.item for outcome in self._async_translator.collect()]

    # -- helpers -----------------------------------------------------------
    def _scale(self, screen_height: int) -> float:
        """Scale factor relative to the 1080p reference height."""
        return screen_height / 1080.0

    def _debounce_ready(self, key: str, now: float) -> bool:
        """Return True when the block has been stable long enough.

        The key is the **normalized source text**, not the bounding box.

        P4 (item B): the key used to be the bbox, and the bbox of a line
        that the game is still typing changes on every frame (the line grows
        to the right). The debounce timer was therefore restarted at every
        keystroke and it never expired, so the dialogue was **never**
        translated. The real game test of 2026-11-28 showed exactly that:
        the OCR found "Hello, welcome to Jinzhou City." with a confidence of
        0.998, and no overlay was ever drawn for it.
        """
        debounce_s = self.config.debounce_ms / 1000.0
        seen_at = self._pending.setdefault(key, now)
        return (now - seen_at) >= debounce_s

    def reset(self) -> None:
        """Forget the previous frame, the debounce state and the shown blocks."""
        self._previous_frame = None
        self._pending.clear()
        self._settling.clear()
        self._known.clear()
        self._missing.clear()
        self._last_seen.clear()
        self._last_full_ocr = 0.0
        self._frames_since_full = 0

    def _expired_settling(self) -> List[TextBlock]:
        """Return the blocks whose debounce expired.

        A block that was read but whose debounce had not expired yet is
        remembered (see :attr:`_settling`). When its debounce expires it is
        translated, even when the screen did not change and the OCR did not
        read it again.

        P4 (item B): before this, a settling block was simply dropped, so it
        never reached the translator and the dialogue was never translated.
        """
        if not self._settling:
            return []
        now = time.perf_counter()
        debounce_s = self.config.debounce_ms / 1000.0
        expired: List[TextBlock] = []
        for key, block in list(self._settling.items()):
            seen_at = self._pending.get(key)
            if seen_at is not None and (now - seen_at) >= debounce_s:
                expired.append(block)
                self._settling.pop(key, None)
        return expired

    def _refresh_due(self) -> bool:
        """Return True when the scheduled refresh has to run.

        The scheduled refresh reads the whole screen (every tile), so it can
        confirm that the text which is gone is really gone. It runs every
        ``roi_full_refresh_ms`` or every ``roi_full_refresh_frames``,
        whichever comes first.
        """
        config = self.config
        if not config.roi_enabled:
            return True
        now = time.perf_counter()
        if self._last_full_ocr == 0.0:
            return True
        if (now - self._last_full_ocr) * 1000.0 >= config.roi_full_refresh_ms:
            return True
        return self._frames_since_full >= config.roi_full_refresh_frames

    # -- main --------------------------------------------------------------
    def process_frame(self, frame: Frame, capture_ms: float = 0.0) -> PipelineResult:
        """Run the pipeline on a captured frame."""
        timings = StageTimings()
        timings.capture = capture_ms
        total_start = time.perf_counter()
        # The timestamp of the capture: it is the start of the "visible on
        # screen" measurement of item C.
        self._frame_captured_at = frame.timestamp or total_start

        scale = self._scale(frame.height)

        # -- change detection ------------------------------------------------
        t0 = time.perf_counter()
        diff = frame_diff(
            frame.image,
            self._previous_frame,
            threshold=self.config.diff_threshold,
            downscale=self.config.diff_downscale,
        )
        timings.diff = (time.perf_counter() - t0) * 1000.0

        if not diff.changed:
            # P4 (item A): the scheduled refresh has to run even when the
            # screen did not change. The stale overlays of the real game
            # (2026-11-28) stayed on the screen forever because the early
            # return below skipped the refresh on a static screen - and a
            # static screen is exactly what follows a menu that closes.
            #
            # P4 (item B): the blocks whose debounce expired are translated
            # too, even when the screen did not change, so the flow
            # continues instead of returning here.
            if not self._refresh_due() and not self._settling:
                self._previous_frame = frame.image.copy()
                timings.total = (time.perf_counter() - total_start) * 1000.0
                result = PipelineResult(frame_changed=False)
                result.timings = timings
                return result
            if self._refresh_due():
                # The scheduled refresh runs below: it reads every tile of
                # the screen, so it can confirm that the stale text is gone.
                diff = DiffResult(
                    changed=True,
                    ratio=diff.ratio,
                    diff_mask=diff.diff_mask,
                    scale_factor=diff.scale_factor,
                )

        # -- ROI -------------------------------------------------------------
        roi = self._decide_roi(diff, frame)
        # The blocks whose debounce expired (P4, item B). They are
        # translated even when the screen did not change.
        expired: List[TextBlock] = []

        if roi.action == ROI_SKIP:
            # Nothing changed on the screen, but a block whose debounce
            # expired may still be waiting for its translation (P4, item B).
            expired = self._expired_settling()
            if not expired:
                self._previous_frame = frame.image.copy()
                timings.total = (time.perf_counter() - total_start) * 1000.0
                result = PipelineResult(frame_changed=False)
                result.timings = timings
                result.roi_action = roi.action
                return result
            # The expired blocks are translated below, without any OCR.
            lines = []
            tiles_read = 0
            tiles_total = 0
            timings.ocr = 0.0
        else:
            # -- OCR ---------------------------------------------------------
            t0 = time.perf_counter()
            lines, tiles_read, tiles_total = self._read_text(frame, diff, roi)
            timings.ocr = (time.perf_counter() - t0) * 1000.0
            expired = self._expired_settling()

        if roi.action == ROI_FULL or (roi.action == ROI_TILES and roi.scheduled):
            # The scheduled refresh has covered the whole screen: the timer
            # is reset, whatever the way it was read (P4, item A).
            self._last_full_ocr = time.perf_counter()
            self._frames_since_full = 0

        # -- filter ----------------------------------------------------------
        t0 = time.perf_counter()
        kept, report = filter_lines(
            lines,
            conf_min=self.config.ocr_conf_min,
            min_chars=self.config.min_line_chars,
            ignore=self.ignore,
        )
        timings.filter = (time.perf_counter() - t0) * 1000.0

        # -- grouping --------------------------------------------------------
        t0 = time.perf_counter()
        group_gap, speaker_gap = self._grouping_gaps(kept, scale)
        blocks = build_blocks(
            kept,
            gap_px=group_gap,
            speaker_gap_px=speaker_gap,
            scale=1.0,
            max_words=self.config.speaker_max_words,
            vocabulary=self.vocabulary,
        )
        # A block whose lines are **all** UI fragments is dropped (P4, item
        # E). The real game test of 2026-11-28 merged several unrelated UI
        # rows into one block ("Tran That Thang 26 7 Rank 7 1") and the
        # model translated the whole pile into gibberish.
        #
        # A **known** UI label ("Quest", "Inventory", ...) is kept: the
        # player looks for it in the menu.
        if self.translator is not None:
            blocks = [
                block
                for block in blocks
                if self._is_known_label_block(block)
                or not is_fragment_block([ln.text for ln in block.lines])
            ]
        timings.group = (time.perf_counter() - t0) * 1000.0

        # The blocks whose debounce expired are added to the blocks of this
        # frame: they are translated even when the OCR did not read them
        # again (the screen did not change - P4, item B).
        for block in expired:
            if all(normalize(block.text) != normalize(b.text) for b in blocks):
                blocks.append(block)

        # -- debounce --------------------------------------------------------
        now = time.perf_counter()
        ready_blocks: List[TextBlock] = []
        waiting: List[TextBlock] = []
        for block in blocks:
            # The debounce is keyed by the source text, not by the bbox: the
            # bbox of a line that is being typed changes on every frame
            # (P4, item B).
            if self._debounce_ready(normalize(block.text), now):
                ready_blocks.append(block)
            else:
                waiting.append(block)

        # A block that is still settling is **remembered**, so it can be
        # translated as soon as the debounce expires - even when the screen
        # did not change and the OCR did not read it again.
        #
        # P4 (item B): before this, a settling block was simply dropped. It
        # never entered ``results`` and it never entered ``self._known``, so
        # the next frame could not find it either and the dialogue was
        # **never** translated. That is exactly what the real game test of
        # 2026-11-28 showed: "Hello, welcome to Jinzhou City." was read
        # with a confidence of 0.998 and no overlay was ever drawn.
        for block in waiting:
            self._settling[normalize(block.text)] = block
        # The blocks that are ready are not settling any more.
        for block in ready_blocks:
            self._settling.pop(normalize(block.text), None)

        # -- cache + translate ------------------------------------------------
        t0 = time.perf_counter()
        results: List[TranslatedBlock] = []
        newly: List[TranslatedBlock] = []
        hits = 0
        misses = 0

        to_translate: List[Tuple[int, TextBlock]] = []
        for block in ready_blocks:
            previous = self._find_known(block.text)
            if previous is not None:
                # Nothing changed: reuse the translation, no model call.
                results.append(
                    TranslatedBlock(
                        block=block,
                        translation=previous.translation,
                        speaker=previous.speaker,
                        from_cache=True,
                    )
                )
                hits += 1
                continue
            cached = (
                self.translator.cache.get(normalize(block.text))
                if self.translator is not None
                else None
            )
            if cached is not None:
                hits += 1
                item = TranslatedBlock(
                    block=block, translation=cached, speaker=block.speaker, from_cache=True
                )
                results.append(item)
            else:
                misses += 1
                to_translate.append((len(results), block))
                results.append(
                    TranslatedBlock(block=block, translation="", speaker=block.speaker)
                )

        if to_translate and self.translator is not None:
            if self._async_translator is not None:
                # Item C of P3: the translation happens in the background
                # thread, so the OCR of the next frame overlaps it.
                pending = [block for _, block in to_translate]
                for index, block in to_translate:
                    results[index] = TranslatedBlock(
                        block=block, translation="", speaker=block.speaker
                    )
                self._submit_async(pending)
            else:
                self.translator.clear_sentence_cache()
                translated = self.translator.translate_texts(
                    [b.text for _, b in to_translate]
                )
                for position, (index, block) in enumerate(to_translate):
                    item = TranslatedBlock(
                        block=block,
                        translation=translated[position],
                        speaker=block.speaker,
                        from_cache=False,
                    )
                    results[index] = item
                    newly.append(item)
        timings.translate = (time.perf_counter() - t0) * 1000.0

        # Blocks that are still settling keep their previous translation.
        for block in waiting:
            previous = self._find_known(block.text)
            if previous is not None:
                results.append(
                    TranslatedBlock(
                        block=block,
                        translation=previous.translation,
                        speaker=previous.speaker,
                        from_cache=True,
                    )
                )

        # A fragment of the game UI is kept in English (P4, item E). Such a
        # block is **not** drawn over the original text: the overlay would
        # hide the game and show exactly the same English word. This is
        # what keeps the garbage of the real game test ("Tran That",
        # "Comment", "MAX Ca ngoi Acent Hallowed reach Expration: 100%")
        # off the screen.
        results = [item for item in results if self._is_overlayable(item)]
        newly = [item for item in newly if self._is_overlayable(item)]

        # -- merge with the blocks outside the ROI ---------------------------
        # A refresh that read the whole screen (the scheduled tiled refresh
        # or the full-frame read) can confirm that a text is gone; a refresh
        # that read only the changed tiles knows nothing about the rest of
        # the screen (P4, item A).
        confirms_screen = roi.action == ROI_FULL or (
            roi.action == ROI_TILES and roi.scheduled
        )
        results = self._merge_with_known_blocks(
            results, blocks, roi.action, confirms_screen=confirms_screen
        )

        self._previous_frame = frame.image.copy()

        timings.total = (time.perf_counter() - total_start) * 1000.0
        result = PipelineResult(
            blocks=results,
            timings=timings,
            frame_changed=True,
            filter_report=report,
            cache_hits=hits,
            cache_misses=misses,
            newly_translated=newly,
            roi_action=roi.action,
            roi_rect=roi.roi,
            roi_regions=list(roi.regions),
            tiles_read=tiles_read,
            tiles_total=tiles_total,
        )

        # -- the timing log (P4, item F) ------------------------------------
        self._timing_log.write(
            timings,
            action=roi.action,
            kept=report.kept,
            dropped=report.dropped,
            tiles_read=tiles_read,
            tiles_total=tiles_total,
        )
        return result

    # -- OCR helpers -------------------------------------------------------
    def _grouping_gaps(self, lines: List[OCRLine], scale: float) -> Tuple[int, int]:
        """Return the grouping gaps to use for this frame.

        With the adaptive grouping on (the default), the gaps are derived
        from the measured font height of the frame. Otherwise the reference
        1080p values are used, scaled to the real resolution.
        """
        config = self.config
        if not config.adaptive_grouping:
            return (
                max(1, int(round(config.group_gap_px * scale))),
                max(1, int(round(config.speaker_gap_px * scale))),
            )
        return adaptive_gaps(
            lines,
            reference_group_gap=config.group_gap_px,
            reference_speaker_gap=config.speaker_gap_px,
            group_ratio=config.group_gap_ratio,
            speaker_ratio=config.speaker_gap_ratio,
            scale=scale,
            min_lines=config.adaptive_min_lines,
        )

    def _read_text(
        self, frame: Frame, diff: DiffResult, roi: ROIResult
    ) -> Tuple[List[OCRLine], int, int]:
        """Read the text of the frame and return the lines.

        Three modes:

        * the whole frame (first frame, or a change that covers most of the
          screen);
        * the **tiles** of the scheduled refresh: only the changed tiles are
          read;
        * the **regions** of the changed area: the disjoint rectangles are
          read in parallel and merged with the full-screen coordinates.
        """
        config = self.config
        image = frame.image

        # -- the whole frame ------------------------------------------------
        if roi.action == ROI_FULL:
            return self._read_whole_frame(frame), 0, 0

        # -- the tiled refresh ----------------------------------------------
        if roi.action == ROI_TILES:
            return self._read_tiles(frame, diff, scheduled=roi.scheduled)

        # -- the per-region ROI ---------------------------------------------
        regions = roi.read_rects
        if not regions:
            return [], 0, 0

        crops = [image[y1:y2, x1:x2] for (x1, y1, x2, y2) in regions]
        if len(crops) == 1:
            x1, y1, _x2, _y2 = regions[0]
            lines = offset_lines(self.ocr_engine.read_roi(crops[0]), x1, y1)
            return lines, 0, 0

        results = self.ocr_engine.read_parallel(
            crops, intra_threads=self.config.ocr_intra_threads
        )
        merged: List[OCRLine] = []
        for (x1, y1, _x2, _y2), crop_lines in zip(regions, results):
            merged.extend(offset_lines(crop_lines, x1, y1))
        merged.sort(key=lambda ln: (ln.top, ln.left))
        return dedupe_lines(merged), 0, 0

    def _read_tiles(
        self, frame: Frame, diff: DiffResult, scheduled: bool = False
    ) -> Tuple[List[OCRLine], int, int]:
        """Read the tiles of the frame.

        The **detection** runs once on a downscaled copy of the whole frame
        and the **recognition** runs only on the text lines that fall into a
        changed tile, in parallel. The detection is done on the whole frame
        and not inside each tile, because a detection inside a tile cuts
        the text lines that cross the tile border (measured on the fixture
        (j): "Cost 25 Astrite" became "Cost 25 As").

        When more than half of the tiles changed, the whole frame is read
        instead (reading the whole frame is then cheaper than reading more
        than half of the tiles).

        P4 (item A): the **scheduled** refresh reads **every** tile, not
        only the changed ones. A tile that holds no text is what confirms
        that the text that was in it is gone, so the scheduled refresh has
        to look at the whole screen. Reading only the changed tiles can
        never confirm an absence, which is why the stale overlays of the
        real game (2026-11-28) stayed on the screen forever.
        """
        config = self.config
        tile_result: TileResult = compute_tiles(
            diff.diff_mask,
            frame.width,
            frame.height,
            config.tile_cols,
            config.tile_rows,
            changed_threshold=config.tile_changed_threshold,
            scale_factor=diff.scale_factor,
        )

        if tile_result.changed_ratio > config.tile_full_frame_ratio:
            # More than half of the tiles changed: read the whole frame.
            lines = self._read_whole_frame(frame)
            return lines, len(tile_result.tiles), len(tile_result.tiles)

        rects = tile_result.changed_tiles
        if scheduled:
            # The scheduled refresh confirms the whole screen: every tile is
            # read, so a tile without text confirms the absence of the text
            # that was in it.
            rects = list(tile_result.tiles)
        if not rects:
            return [], 0, len(tile_result.tiles)

        lines = self.ocr_engine.read_tiles(
            frame.image,
            rects,
            detect_scale=config.ocr_detect_scale,
            workers=config.tile_workers,
            # The **same** recognition pool as the full-frame read (P4,
            # item F): a different thread count would recreate the eight
            # ONNX sessions on every path switch, which cost 1270 ms per
            # scheduled refresh.
            intra_threads=config.ocr_rec_intra_threads,
        )
        return lines, len(rects), len(tile_result.tiles)

    def _read_whole_frame(self, frame: Frame) -> List[OCRLine]:
        """Read the whole frame with the two-step strategy.

        The detection runs on a downscaled copy of the frame and the
        recognition on the crops of the original frame, in parallel. This is
        faster than the plain call (measured on the fixture (j): 972 ms ->
        437 ms) and it finds the same text.
        """
        config = self.config
        if not config.ocr_two_step:
            return self.ocr_engine.read(frame.image)
        return self.ocr_engine.read_detect_recognize(
            frame.image,
            detect_scale=config.ocr_detect_scale,
            workers=config.ocr_rec_workers,
            intra_threads=config.ocr_rec_intra_threads,
        )

    # -- known blocks ------------------------------------------------------
    def _find_known(self, text: str) -> Optional[TranslatedBlock]:
        """Return the known block with the same source text."""
        key = normalize(text)
        for item in self._known:
            if normalize(item.block.text) == key:
                return item
        return None

    # -- ROI helpers -------------------------------------------------------
    def _regions_from_mask(
        self,
        mask: Optional[np.ndarray],
        diff: DiffResult,
        frame: Frame,
    ) -> ROIResult:
        """Find the changed regions of the frame.

        The connected components of the diff mask are computed and the ones
        that are too small are merged into their nearest neighbour. When the
        mask is the downscaled one, the rectangles are scaled back to the
        full resolution, so the coordinates are always the screen
        coordinates.
        """
        config = self.config
        screen_area = frame.width * frame.height
        factor = max(1, diff.scale_factor)

        if mask is None:
            return ROIResult(
                action=ROI_FULL,
                changed_area=screen_area,
                screen_area=screen_area,
                reason="no diff mask (first frame or resolution change)",
            )

        area = changed_area(mask)
        # The mask may be downscaled: the ratio is always computed against
        # the screen, never against the size of the mask.
        ratio = area / float(mask.size) if mask.size else 0.0
        if area <= 0:
            return ROIResult(
                action=ROI_SKIP,
                changed_area=0,
                screen_area=screen_area,
                reason="no changed pixels",
            )

        if ratio > float(config.roi_full_frame_threshold):
            return ROIResult(
                action=ROI_FULL,
                changed_area=area,
                screen_area=screen_area,
                reason=f"changed area {ratio:.1%} > {float(config.roi_full_frame_threshold):.0%}",
            )

        components = connected_regions(mask)
        if not components:
            return ROIResult(
                action=ROI_SKIP,
                changed_area=area,
                screen_area=screen_area,
                reason="no connected region",
            )

        scale = self._scale(frame.height)
        # The minimum area of a region is expressed in full resolution
        # pixels, so it is divided by the factor of the downscaled mask.
        region_min_area = int(
            round(config.roi_region_min_area * scale * scale) / (factor * factor)
        )
        # The merge gap is a full resolution distance too, so it is divided
        # by the factor of the downscaled mask as well.
        merge_gap = int(
            round(config.scale(config.roi_region_merge_gap, frame.height)) / factor
        )
        regions = merge_small_regions(
            components,
            region_min_area,
            frame.width,
            frame.height,
            merge_gap=merge_gap,
        )

        # The rectangles are scaled back to the full resolution and padded.
        padding = int(round(config.scale(config.roi_padding_px, frame.height)))
        scaled = [
            scale_box(box, factor, frame.width, frame.height) for box in regions
        ]
        # A changed line only covers the glyphs that really changed, so the
        # region is widened: the OCR has to be able to read the whole line.
        min_width = int(round(config.scale(config.roi_region_min_width, frame.height)))
        widened = []
        for box in scaled:
            if (box[2] - box[0]) < min_width:
                extra = (min_width - (box[2] - box[0])) // 2
                x1 = max(0, box[0] - extra)
                x2 = min(frame.width, box[2] + extra)
                box = (x1, box[1], x2, box[3])
            widened.append(box)
        padded = [
            (
                max(0, box[0] - padding),
                max(0, box[1] - padding),
                min(frame.width, box[2] + padding),
                min(frame.height, box[3] + padding),
            )
            for box in widened
        ]
        min_area = int(round(config.roi_min_area * scale * scale))
        padded = [box for box in padded if bbox_area(box) >= min_area]

        if not padded:
            return ROIResult(
                action=ROI_SKIP,
                changed_area=area,
                screen_area=screen_area,
                reason=f"every region is smaller than {min_area} px",
            )

        if len(padded) > int(config.roi_max_regions):
            padded = sorted(padded, key=bbox_area, reverse=True)[
                : int(config.roi_max_regions)
            ]
            padded.sort(key=lambda b: (b[1], b[0]))

        return ROIResult(
            action=ROI_CROP,
            roi=bbox_union(padded),
            # The changed area is expressed in full resolution pixels.
            changed_area=area * factor * factor,
            screen_area=screen_area,
            reason=f"{len(padded)} changed region(s), {ratio:.2%} of the screen",
            regions=padded,
        )

    def _decide_roi(self, diff: DiffResult, frame: Frame) -> ROIResult:
        """Decide what the OCR has to read for this frame."""
        config = self.config
        screen_area = frame.width * frame.height
        if not config.roi_enabled:
            return ROIResult(
                action=ROI_FULL,
                changed_area=screen_area,
                screen_area=screen_area,
                reason="ROI disabled",
            )

        now = time.perf_counter()
        need_full = (
            self._last_full_ocr == 0.0
            or (now - self._last_full_ocr) * 1000.0 >= config.roi_full_refresh_ms
            or self._frames_since_full >= config.roi_full_refresh_frames
        )
        self._frames_since_full += 1

        if config.roi_regions_enabled:
            roi = self._regions_from_mask(diff.diff_mask, diff, frame)
        else:
            scale = self._scale(frame.height)
            roi = compute_roi(
                diff.diff_mask,
                padding=int(round(config.scale(config.roi_padding_px, frame.height))),
                width=frame.width,
                height=frame.height,
                min_area=int(round(config.roi_min_area * scale * scale)),
                full_frame_threshold=config.roi_full_frame_threshold,
            )

        if need_full and roi.action == ROI_CROP:
            # The scheduled refresh catches the text the ROI missed.
            if config.tiles_enabled:
                roi.action = ROI_TILES
                roi.roi = None
                roi.regions = []
                roi.scheduled = True
                roi.reason = "scheduled tiled refresh"
            else:
                roi.action = ROI_FULL
                roi.roi = None
                roi.regions = []
                roi.scheduled = True
                roi.reason = roi.reason + " (scheduled full refresh)"
        elif need_full and roi.action == ROI_SKIP and config.tiles_enabled:
            # Nothing changed in the regions, but the scheduled refresh
            # still has to run: the tiled refresh reads the changed tiles
            # of the whole screen, not only the changed regions.
            roi.action = ROI_TILES
            roi.roi = None
            roi.regions = []
            roi.scheduled = True
            roi.reason = "scheduled tiled refresh"
        elif roi.action == ROI_CROP and config.tiles_enabled:
            # A big change (a menu that opens, for example) is read as a
            # grid of tiles in parallel: that is much faster than reading
            # one huge rectangle.
            ratio = roi.changed_ratio
            if ratio >= float(config.roi_tiles_threshold):
                roi.action = ROI_TILES
                roi.roi = None
                roi.regions = []
                roi.reason = f"tiled refresh ({ratio:.1%} of the screen changed)"
        return roi

    # -- block merging -----------------------------------------------------
    @staticmethod
    def _overlap_ratio(
        a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]
    ) -> float:
        """Return the fraction of ``a`` that overlaps ``b`` (0..1)."""
        ax1, ay1, ax2, ay2 = a
        bx1, by1, bx2, by2 = b
        inter_w = max(0, min(ax2, bx2) - max(ax1, bx1))
        inter_h = max(0, min(ay2, by2) - max(ay1, by1))
        inter = inter_w * inter_h
        area_a = max(0, ax2 - ax1) * max(0, ay2 - ay1)
        if area_a <= 0:
            return 0.0
        return inter / float(area_a)

    def _is_known_label_block(self, block: TextBlock) -> bool:
        """Return True when the block is one of the known UI labels.

        A menu header ("Quest", "Skill", "Inventory", ...) is a fragment
        too, but it is **kept**: the player looks for the original name in
        the menu, so it is shown (in English) instead of being dropped.
        """
        if self.translator is None:
            return False
        checker = getattr(self.translator, "is_known_label", None)
        if checker is None:
            return False
        return checker(block.text)

    def _is_overlayable(self, item: TranslatedBlock) -> bool:
        """Return True when the block may be drawn over the original text.

        A block whose whole text is an **unknown** UI fragment is not drawn
        (P4, item E): the overlay would cover the game to show the very same
        English word that is already there, and the fragment itself is
        garbage that the OCR read badly ("Tran That", "Comment",
        "MAX Ca ngoi Acent Hallowed reach Expration: 100%").

        A **known** UI label ("Quest", "Skill", ...) is still drawn: the
        player looks for it in the menu.
        """
        if self.translator is None:
            return True
        checker = getattr(self.translator, "is_fragment", None)
        if checker is None:
            return True
        if not checker(item.block.text):
            return True
        known = getattr(self.translator, "is_known_label", None)
        if known is not None and known(item.block.text):
            return True
        return False

    def _merge_with_known_blocks(
        self,
        results: List[TranslatedBlock],
        blocks: List[TextBlock],
        action: str,
        confirms_screen: bool = False,
        now: Optional[float] = None,
    ) -> List[TranslatedBlock]:
        """Keep the translations of the text that did not change.

        The ROI only contains the part of the screen that changed, so the
        blocks outside the ROI are still valid. They are kept until a refresh
        that **knows the whole screen** confirms that their text is gone.

        P4 (item A):

        * ``confirms_screen`` is True for a refresh that read the whole
          screen (the scheduled tiled refresh and the full-frame read). Only
          such a refresh can confirm that a text is gone, so only such a
          refresh may remove a block. A refresh that read only the changed
          tiles (a big menu that opens) knows nothing about the rest of the
          screen and must keep the other blocks.
        * a block that has not been confirmed for ``stale_timeout_ms`` is
          removed anyway, so an overlay can never stay on the screen
          forever. The removal is logged.
        """
        new_texts = {normalize(b.text) for b in blocks}
        new_boxes = [b.bbox for b in blocks]
        moment = now if now is not None else time.perf_counter()

        kept: List[TranslatedBlock] = []
        for old in self._known:
            old_key = normalize(old.block.text)
            same_text = old_key in new_texts
            overlapped = any(
                self._overlap_ratio(old.block.bbox, box) > 0.5 for box in new_boxes
            )

            if same_text or overlapped:
                # The block was read again: the new result replaces it.
                self._missing.pop(old_key, None)
                self._last_seen[old_key] = moment
                continue

            if not confirms_screen:
                # The refresh only read a part of the screen: the old block
                # is still valid.
                kept.append(old)
                continue

            # A refresh that knows the whole screen: the text is gone.
            # The block is removed after two confirmations.
            count = self._missing.get(old_key, 0) + 1
            self._missing[old_key] = count
            if count >= 2:
                self._missing.pop(old_key, None)
                self._last_seen.pop(old_key, None)
                logger.info(
                    "the block %r is gone, its overlay is removed", old.block.text
                )
                self.stale_removed += 1
                continue
            kept.append(old)

        # The blocks that were read again are not missing any more.
        for block in blocks:
            key = normalize(block.text)
            self._missing.pop(key, None)
            self._last_seen[key] = moment

        merged = kept + list(results)
        # The order of the overlay items must follow the reading order.
        merged.sort(key=lambda item: (item.block.bbox[1], item.block.bbox[0]))
        # A copy is stored: the caller receives ``merged`` and must not see
        # it change when the pipeline is reset.
        self._known = list(merged)
        self._remove_stale_blocks(moment)
        return merged

    def _remove_stale_blocks(self, now: float) -> None:
        """Remove the blocks that have not been confirmed for too long.

        This is the safety net of item A: whatever happens in the refresh
        logic, an overlay can never stay on the screen forever. A block is
        removed when it has not been confirmed on the screen for
        ``stale_timeout_ms`` (3 seconds by default).
        """
        timeout = self.config.stale_timeout_ms / 1000.0
        if timeout <= 0:
            return

        survivors: List[TranslatedBlock] = []
        for item in self._known:
            key = normalize(item.block.text)
            last = self._last_seen.get(key)
            if last is not None and (now - last) >= timeout:
                logger.info(
                    "the block %r was not confirmed for %.1f s, its overlay "
                    "is removed",
                    item.block.text,
                    timeout,
                )
                self.stale_removed += 1
                self._missing.pop(key, None)
                self._last_seen.pop(key, None)
                continue
            survivors.append(item)

        if len(survivors) != len(self._known):
            self._known = survivors


def bbox_area(box: Tuple[int, int, int, int]) -> int:
    """Return the area of a bounding box in pixels."""
    x1, y1, x2, y2 = box
    return max(0, int(x2) - int(x1)) * max(0, int(y2) - int(y1))
