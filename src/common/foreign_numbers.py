"""Reads numbers as German, French, Spanish, Italian, Russian, Japanese, Korean and
Taiwanese sources write them (L0).

Everything here is read in addition to the plain notation and only in sources, never in claims.
# ponytail: "12.000" counts as 12 and as 12000, because the language is not detected; add detection if
# wrong numbers get through.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator

# 兆 and 조 are 10^12; mainland Chinese writes 万亿.
_EAST_ASIAN_UNITS = {
    "億": "亿", "억": "亿", "萬": "万", "만": "万", "兆": "万亿", "조": "万亿", "천만": "千万", "천억": "千亿", "백만": "百万",
    "パーセント": "%", "퍼센트": "%", "ポイント": "个百分点", "포인트": "个百分点"}
_UNIT_RE = re.compile(
    rf"(?<=[\d〇一二三四五六七八九十百千数])\s*({'|'.join(sorted(_EAST_ASIAN_UNITS, key=len, reverse=True))})")
_WARI_RE = re.compile(r"(\d+(?:\.\d+)?)割(?:(\d)分)?")
_FRACTION_RE = re.compile(r"(\d{1,2}|[二三四五])\s*(?:分の|분의)\s*(\d{1,2}|[一二三四])")
_KANJI_DIGITS = {digit: value for value, digit in enumerate("一二三四五", start=1)}

_DIGITS = r"\d[\d,]*(?:\.\d+)?"
_COMPOUND_RE = re.compile(
    rf"(?:(?P<t>{_DIGITS})万亿\s*)?(?:(?P<e>{_DIGITS})亿\s*)?(?:(?P<w>{_DIGITS})万\s*)?(?P<rest>\d[\d,]*)?(?![\d.]|万|亿|%)")
_COMPOUND_VALUES = {"t": 1e12, "e": 1e8, "w": 1e4, "rest": 1.0}

_WORDS = {
    word: float(value) for words in (
        "ein zwei drei vier fünf sechs sieben acht neun zehn elf zwölf", "eine deux trois quatre cinq six sept huit neuf dix onze douze",
        "un dos tres cuatro cinco seis siete ocho nueve diez once doce", "uno due tre quattro cinque sei sette otto nove dieci undici dodici",
        "один два три четыре пять шесть семь восемь девять десять")
    for value, word in enumerate(words.split(), start=1)} | {"une": 1.0, "einer": 1.0, "una": 1.0, "одна": 1.0, "две": 2.0}
_SCALES = {
    r"mil\s+millones|milliarden?|milliards?|miliard[oi]|mrd\.?|миллиард(?:а|ов)?|млрд\.?": 1e9,
    r"billionen|триллион(?:а|ов)?|трлн\.?": 1e12,
    r"millionen?|millions?|mill[oó]n(?:es)?|milion[ei]|mio\.?|миллион(?:а|ов)?|млн\.?": 1e6,
    r"tausend|mille|mila|mil|тысяч[аиу]?|тыс\.?": 1e3}
_PERCENT = (
    r"%|prozentpunkten?|prozent|points?\s+de\s+pourcentage|pour\s?cent|por\s+ciento|per\s+cento"
    r"|процентн(?:ый|ых|ого)\s+пункт(?:а|ов)?|п\.\s?п\.|процент(?:а|ов)?(?!\w)")
_EUROPEAN_RE = re.compile(
    rf"(?<![\w.,])(?:(?P<whole>\d{{1,3}}(?:[. ]\d{{3}})+|\d+)(?:,(?P<decimals>\d+))?|(?P<word>{'|'.join(_WORDS)}))"
    rf"(?![\d,]|\.\d)(?:[\s\-]*(?:(?P<percent>{_PERCENT})|(?P<basis>basispunkte?n?|points?\s+de\s+base|базисн(?:ый|ых|ого)\s+пункт(?:а|ов)?)"
    rf"|(?P<scale>{'|'.join(_SCALES)})(?!\w)))?", re.IGNORECASE)


def with_mainland_units(text: str) -> str:
    """Write East Asian units the mainland way, e.g. ``15億円`` as ``15亿円``."""
    plain = unicodedata.normalize("NFKC", text)
    plain = _WARI_RE.sub(lambda match: f"{float(match[1]) * 10 + float(match[2] or 0):g}%", plain)
    return _UNIT_RE.sub(lambda match: _EAST_ASIAN_UNITS[match[1]], plain)


def _scale(word: str) -> float:
    return next(value for pattern, value in _SCALES.items() if re.fullmatch(pattern, word, re.IGNORECASE))


def _european(match: re.Match[str]) -> tuple[float, bool] | None:
    unit = match["percent"] or match["basis"] or match["scale"]
    if match["word"]:
        value = _WORDS[match["word"].lower()]
    else:
        value = float(f"{re.sub(r'[. ]', '', match['whole'])}.{match['decimals'] or 0}")
    if not unit and (match["word"] or match["whole"].isdigit()):
        return None  # a plain number is read elsewhere, and "1,5" alone may be a list
    if match["scale"]:
        value *= _scale(match["scale"])
    return value * (0.01 if match["basis"] else 1.0), bool(match["percent"] or match["basis"])


def foreign_quantities(text: str) -> Iterator[tuple[float, bool]]:
    """Yield (value, is a percentage) for each number in a foreign notation."""
    plain = with_mainland_units(text)
    for match in _EUROPEAN_RE.finditer(plain):
        if (found := _european(match)) is not None:
            yield found
    for match in _COMPOUND_RE.finditer(plain):  # 1兆5000億, 3万5000
        parts = [float(match[name].replace(",", "")) * value for name, value in _COMPOUND_VALUES.items() if match[name]]
        if len(parts) > 1:
            yield sum(parts), False
    for match in _FRACTION_RE.finditer(plain):  # 3分の1: the whole comes first
        whole, part = (float(_KANJI_DIGITS.get(digits, 0) or digits) for digits in match.groups())
        if 0 < part < whole:
            yield 100 * part / whole, True
