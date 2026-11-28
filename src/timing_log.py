"""The persistent timing log (P4, item F).

The user reported that "the speed is not good" but sent no numbers, so the
tool now **writes its own numbers**: one line per cycle is appended to
``data/timings.log`` with the stage timings and the number of kept and
dropped OCR lines.

The file is a plain text file, one cycle per line, so it can be read with
any tool. The format is::

    2026-11-28 21:33:04.123 action=roi diff=6.90 ocr=95.10 filter=0.10
    group=0.20 translate=0.10 total=102.30 kept=6 dropped=2 tiles=1/12

The log is **append-only** and it never blocks the pipeline: the line is
written from the worker thread and a failure to write is silently ignored
(the tool must never die because of a log file).
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class TimingLog:
    """Appends one line per cycle to the timing log."""

    def __init__(self, path: str | Path, enabled: bool = True) -> None:
        self.path = Path(path)
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        self.cycles = 0

    def write(
        self,
        timings,
        action: str = "",
        kept: int = 0,
        dropped: int = 0,
        tiles_read: int = 0,
        tiles_total: int = 0,
    ) -> Optional[str]:
        """Append one line with the timings of a cycle.

        Returns the written line, or None when the log is disabled or the
        write failed. A failure never propagates: the tool must keep running.
        """
        if not self.enabled:
            return None

        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        line = (
            f"{stamp} action={action or '-'} "
            f"diff={timings.diff:.2f} ocr={timings.ocr:.2f} "
            f"filter={timings.filter:.2f} group={timings.group:.2f} "
            f"translate={timings.translate:.2f} total={timings.total:.2f} "
            f"kept={kept} dropped={dropped} tiles={tiles_read}/{tiles_total}"
        )

        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                self.cycles += 1
        except OSError as exc:  # pragma: no cover - depends on the disk
            logger.warning("cannot write the timing log: %s", exc)
            return None
        return line

    def clear(self) -> None:
        """Delete the log file."""
        try:
            with self._lock:
                if self.path.exists():
                    self.path.unlink()
                self.cycles = 0
        except OSError as exc:  # pragma: no cover - depends on the disk
            logger.warning("cannot clear the timing log: %s", exc)
