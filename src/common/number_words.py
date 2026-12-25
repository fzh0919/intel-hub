"""Reads English numbers made of several words, such as "one and a half million" (L0)."""

from __future__ import annotations

import re
from collections.abc import Iterator

WORD_VALUES: dict[str, float] = {
    word: value for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen".split())
} | {word: value * 10 for value, word in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2)}

_SCALES = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12}
_PARTS = {
    ("a", "half"): 0.5, ("one", "half"): 0.5, ("a", "quarter"): 0.25, ("one", "quarter"): 0.25,
    ("three", "quarters"): 0.75, ("a", "third"): 1 / 3, ("two", "thirds"): 2 / 3}
_UNITS = (
    (("basis", "point"), "basis point"), (("basis", "points"), "basis point"), (("percentage", "point"), "percent"),
    (("percentage", "points"), "percent"), (("per", "cent"), "percent"), (("percent",), "percent"),
    (("point",), "point"), (("points",), "point"), (("pct",), "percent"), (("pc",), "percent"))
_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*|[A-Za-z]+|[^\s\-‑]")
_HINT_RE = re.compile(r"hundred|thousand|million|billion|trillion|and[\s\-‑]+(?:a|one|two|three)[\s\-‑]", re.IGNORECASE)


class _Reader:
    """Walks over the words of a text; every method returns None or 0 when its pattern does not fit."""

    def __init__(self, text: str) -> None:
        self._words = _TOKEN_RE.findall(text.lower())
        self.at = 0

    @property
    def done(self) -> bool:
        return self.at >= len(self._words)

    def _take(self, *words: str) -> bool:
        if tuple(self._words[self.at:self.at + len(words)]) != words:
            return False
        self.at += len(words)
        return True

    def _small(self) -> float | None:
        """Read "seven" or "twenty-five"."""
        value = None if self.done else WORD_VALUES.get(self._words[self.at])
        if value is None:
            return None
        self.at += 1
        if value >= 20 and not self.done and 0 < (ones := WORD_VALUES.get(self._words[self.at], 0)) < 10:
            self.at += 1
            value += ones
        return value

    def _group(self) -> float | None:
        """Read what stands before a scale: "two", "two hundred and five", "one and a half", "2 and a half"."""
        start = self.at
        if self._take("a", "hundred"):
            value: float | None = 100.0
        elif not self.done and re.fullmatch(r"\d{1,3}(?:\.\d+)?", self._words[self.at]):
            value = float(self._words[self.at])
            self.at += 1
        else:
            value = self._small()
            if value is not None and self._take("hundred"):
                value *= 100
        if value is None:
            self.at = start
            return None
        if self._words[self.at - 1] == "hundred":
            before = self.at
            self._take("and")
            rest = None if self._part_follows() else self._small()
            if rest is None:
                self.at = before
            value += rest or 0.0
        return value + self._part()

    def _part_follows(self) -> bool:
        return tuple(self._words[self.at:self.at + 2]) in _PARTS

    def _part(self) -> float:
        """Read "and a half"."""
        for words, value in _PARTS.items():
            if self._take("and", *words):
                return value
        return 0.0

    def number(self) -> float | None:
        """Read one number, from its largest scale down."""
        total = self._group()
        if total is None:
            return None
        scale = self._scale()
        total *= scale or 1.0
        while scale:
            before = self.at
            self._take(",")
            self._take("and")
            group = self._group()
            smaller = self._scale() if group is not None else 0.0
            if group is None or (smaller or 1.0) >= scale or group * (smaller or 1.0) >= scale:
                self.at = before
                break
            total += group * (smaller or 1.0)
            scale = smaller
        return total

    def _scale(self) -> float:
        value = 0.0 if self.done else _SCALES.get(self._words[self.at], 0.0)
        self.at += bool(value)
        return value

    def unit(self) -> str:
        """Read a percentage or basis-point unit."""
        return next((name for words, name in _UNITS if self._take(*words)), "")


def compound_numbers(text: str) -> Iterator[tuple[float, str]]:
    """Yield each number written in several words with its unit: ``percent``, ``basis point`` or empty."""
    if not _HINT_RE.search(text):
        return
    reader = _Reader(text)
    while not reader.done:
        start = reader.at
        value = reader.number()
        if value is None:
            reader.at += 1
        elif reader.at - start > 1:
            unit = reader.unit()
            if unit == "point":  # "two hundred points" is an index, not a percentage
                unit = "percent" if value <= 100 else ""
            yield value, unit
