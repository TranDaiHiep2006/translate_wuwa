"""Ignore patterns: the text that must never be translated.

Some text is **permanently** on the screen and is not part of the game:

* the **game watermark** ("User ID: 906042256") in the bottom-right corner,
* the **Windows activation watermark** ("Activate Windows", "Go to Settings
  to activate Windows") in the bottom-right corner.

Translating them is useless and covering them with an overlay looks broken
(the overlay ends up in the middle of the screen). The lines that match an
ignore pattern are therefore **dropped before the grouping**: they are never
translated, never overlaid and never written to the history file.

The patterns are regular expressions and they live in the ``ignore_patterns``
key of ``config/config.yaml``, so the user can add their own.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional, Pattern, Sequence

# The patterns that are used when the config does not define any.
DEFAULT_IGNORE_PATTERNS: List[str] = [
    # The watermark of the game: it is always on the screen. The number is
    # the usual value ("User ID: 906042256"), but the game also shows a
    # team name in the same box ("User ID: Team Resonator Bank"), so every
    # line that starts with "User ID" is dropped.
    r"User ID:?\s*\d+",
    r"^User ID\b.*",
    # The Windows activation watermark.
    r"^Activate Windows$",
    r"^Go to Settings to activate Windows\.?$",
]


class IgnorePatterns:
    """The regular expressions of the text that must never be translated.

    A missing or empty configuration falls back to
    :data:`DEFAULT_IGNORE_PATTERNS`, so the watermark is always dropped.
    """

    def __init__(self, patterns: Optional[Iterable[str]] = None) -> None:
        source = list(patterns) if patterns else list(DEFAULT_IGNORE_PATTERNS)
        self.patterns: List[Pattern[str]] = []
        self.sources: List[str] = []
        for raw in source:
            text = str(raw).strip()
            if not text:
                continue
            try:
                self.patterns.append(re.compile(text, re.IGNORECASE))
            except re.error:
                # A broken pattern must not break the tool.
                continue
            self.sources.append(text)

    def matches(self, text: str) -> bool:
        """Return True when ``text`` matches one of the ignore patterns."""
        if not text:
            return False
        stripped = text.strip()
        if not stripped:
            return False
        for pattern in self.patterns:
            if pattern.search(stripped):
                return True
        return False

    def is_ignored(self, text: str) -> bool:
        """Return True when ``text`` must not be translated (alias)."""
        return self.matches(text)

    def filter_lines(self, lines: Sequence) -> List:
        """Return the lines that do **not** match an ignore pattern.

        The lines keep their order, so the reading order of the screen is
        preserved.
        """
        return [line for line in lines if not self.matches(getattr(line, "text", ""))]

    def __len__(self) -> int:
        return len(self.patterns)

    def describe(self) -> str:
        """Return a one-line description of the patterns."""
        return ", ".join(self.sources) if self.sources else "(none)"
