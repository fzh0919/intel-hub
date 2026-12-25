"""Read quantities from Chinese and English text and compare them (L0, stdlib only)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

_SCALES: dict[str, float] = {
    "万亿": 1e12, "千亿": 1e11, "百亿": 1e10, "十亿": 1e9, "亿": 1e8, "千万": 1e7, "百万": 1e6, "十万": 1e5, "万": 1e4,
    "trillion": 1e12, "trn": 1e12, "tn": 1e12, "billion": 1e9, "bn": 1e9, "million": 1e6, "mln": 1e6, "mn": 1e6,
    "thousand": 1e3, "hundred": 1e2, "k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12,
}
_PERCENT = {"%": 1.0, "％": 1.0, "percent": 1.0, "per cent": 1.0, "percentage point": 1.0, "个百分点": 1.0, "成": 10.0,
            "个基点": 0.01, "基点": 0.01, "bps": 0.01, "bp": 0.01, "basis point": 0.01}
_SCALE_WORDS = "万亿|千亿|百亿|十亿|亿|千万|百万|十万|万|trillion|trn|tn|billion|bn|million|mln|mn|thousand|hundred"
_PERCENT_WORDS = "|".join(sorted(map(re.escape, _PERCENT), key=len, reverse=True))
_CURRENCY = "美元|欧元|英镑|日元|日圆|人民币|港元|韩元|瑞郎|元"
_QUANTITY_RE = re.compile(
    rf"(?<![A-Za-z0-9_.])(?<![A-Za-z][-‑])(?P<currency>[$€£¥]\s?)?"
    rf"(?P<number>\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    rf"(?:\s*(?P<percent>{_PERCENT_WORDS})|[\s-]*(?P<scale>{_SCALE_WORDS})(?![A-Za-z])|(?P<letter>[kmbt])(?![A-Za-z]))?"
    rf"(?:\s*(?P<unit>{_CURRENCY}))?", re.IGNORECASE)
_RANGE_RE = re.compile(r"\s*(?:-|–|—|~|～|至|到|to|and|和)\s*", re.IGNORECASE)
_NOT_A_QUANTITY_AFTER = re.compile(r"\s*(?:年(?!来|内|间)|月|日|号|时|点|:\d|：\d|/\d|-\d{1,2}(?!\d)|(?:st|nd|rd|th)\b|[A-Za-z])")
_NOT_A_QUANTITY_BEFORE = re.compile(r"(?:第\s*|\d[:：/]|\d-|#)$")
_APPROXIMATE_BEFORE = re.compile(r"(?:超|超过|逾|近|约|大约|接近|不到|将近)\s*[$€£¥]?$")
_APPROXIMATE_AFTER = re.compile(r"\s*(?:多|余|左右|以上|上下)")
_SMALLEST_CHECKED = 11

_WORD_VALUES: dict[str, float] = {
    word: value for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen".split())
} | {word: value * 10 for value, word in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2)}
_WORDS = "|".join(sorted(_WORD_VALUES, key=len, reverse=True))
_WORD_NUMBER_RE = re.compile(
    rf"\b(?P<first>{_WORDS})(?:[\s-](?P<second>{_WORDS}))?(?:[\s-](?P<scale>hundred|thousand|million|billion|trillion))?"
    rf"(?:\s(?P<percent>percent|per cent|percentage point|basis point))?", re.IGNORECASE)
_FRACTIONS = {"half": 50.0, "halved": 50.0, "quarter": 25.0, "one-third": 100 / 3, "a third": 100 / 3,
              "two-thirds": 200 / 3, "three-quarters": 75.0, "一半": 50.0, "三分之一": 100 / 3, "三分之二": 200 / 3,
              "四分之一": 25.0, "四分之三": 75.0, "五分之一": 20.0, "dozen": 12.0, "一打": 12.0}
_ZH_DIGITS = {digit: value for value, digit in enumerate("零一二三四五六七八九")} | {"两": 2, "〇": 0}
_ZH_NUMBER_RE = re.compile(r"(百分之)?([零〇一二两三四五六七八九十百千万亿点]{1,12})(成)?")


@dataclass(frozen=True, slots=True)
class Quantity:
    """A number together with its unit scale; percentages and other quantities never match each other."""

    value: float
    is_percent: bool = False
    is_bare: bool = False
    tolerance: float = 0.0
    checkable: bool = True


def _chinese_value(text: str) -> float | None:
    """Convert 二十五, 三百万 or 一点五亿; None for words that merely contain such characters."""
    total, section, digit = 0.0, 0.0, 0.0
    if "点" in text:
        head, _, tail = text.partition("点")
        decimals = "".join(str(_ZH_DIGITS[char]) for char in tail if char in _ZH_DIGITS)
        whole = _chinese_value(head) if head else None
        if whole is None or not decimals:
            return None
        multiplier = 1.0
        for char in tail:
            multiplier *= {"万": 1e4, "亿": 1e8}.get(char, 1.0)
        return (whole + float(f"0.{decimals}")) * multiplier
    for char in text:
        if char in _ZH_DIGITS:
            digit = float(_ZH_DIGITS[char])
        elif char in "十百千":
            section += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[char]
            digit = 0
        else:
            total = (total + section + digit or 1) * (1e4 if char == "万" else 1e8)
            section = digit = 0
    return total + section + digit


def _matched_quantity(text: str, match: re.Match[str]) -> Quantity:
    number = match["number"].replace(",", "")
    percent, scale = match["percent"], match["scale"] or match["letter"]
    factor = _PERCENT[percent.lower()] if percent else _SCALES[scale.lower()] if scale else 1.0
    value = float(number) * factor
    decimals = len(number.partition(".")[2])
    rounding = min(0.5 * 10 ** -decimals * factor, 0.05 * value) if decimals or scale else 0.0
    before, after = text[max(0, match.start() - 12):match.start()], match.end()
    if _APPROXIMATE_BEFORE.search(before) or _APPROXIMATE_AFTER.match(text, after):
        rounding = max(rounding, 0.1 * value)
    has_unit = bool(percent or scale or match["currency"] or match["unit"])
    is_date = _NOT_A_QUANTITY_BEFORE.search(before) is not None or (
        not has_unit and _NOT_A_QUANTITY_AFTER.match(text, after) is not None)
    is_year = not has_unit and "," not in match["number"] and 1900 <= value <= 2100
    return Quantity(
        value, is_percent=bool(percent), is_bare=not has_unit, tolerance=max(rounding, 0.01 * value),
        checkable=not is_date and not is_year and (has_unit or value >= _SMALLEST_CHECKED))


def _with_range_units(text: str, found: list[tuple[re.Match[str], Quantity]]) -> list[Quantity]:
    """In "20-30%" and "3 至 5 亿" the first number has the unit of the second."""
    result: list[Quantity] = []
    for position, (match, quantity) in enumerate(found):
        follower = found[position + 1] if position + 1 < len(found) else None
        if follower and not (match["percent"] or match["scale"] or match["letter"]):
            gap = _RANGE_RE.fullmatch(text, match.end(), follower[0].start())
            unit = follower[0]["percent"] or follower[0]["scale"] or follower[0]["letter"]
            if gap and unit:
                factor = (_PERCENT if follower[0]["percent"] else _SCALES)[unit.lower()]
                quantity = Quantity(
                    quantity.value * factor, is_percent=bool(follower[0]["percent"]),
                    tolerance=quantity.tolerance * factor)
        result.append(quantity)
    return result


def find_quantities(text: str) -> list[Quantity]:
    """Return the numbers written with digits, in reading order."""
    return _with_range_units(text, [(match, _matched_quantity(text, match)) for match in _QUANTITY_RE.finditer(text)])


def source_quantities(texts: Iterable[str]) -> list[Quantity]:
    """Return every number a source may be read to contain, including numbers written as words."""
    known: set[Quantity] = set()
    for text in texts:
        for match in _QUANTITY_RE.finditer(text):
            quantity = _matched_quantity(text, match)
            known.add(quantity)
            if not (match["percent"] or match["currency"]):  # "300m" may be metres, "20" may belong to "20-30%"
                known.add(Quantity(float(match["number"].replace(",", "")), is_bare=not match["scale"]))
        known.update(find_quantities(text))
        for match in _WORD_NUMBER_RE.finditer(text):
            value = _WORD_VALUES[match["first"].lower()] + _WORD_VALUES.get((match["second"] or "").lower(), 0)
            value *= _SCALES[match["scale"].lower()] if match["scale"] else 1
            percent = (match["percent"] or "").lower()
            known.add(Quantity(value * _PERCENT.get(percent, 1.0), is_percent=bool(percent)))
        lowered = text.lower()
        for word, value in _FRACTIONS.items():
            if word in lowered:
                known.add(Quantity(value, is_percent=value != 12.0))
        for match in _ZH_NUMBER_RE.finditer(text):
            chinese = _chinese_value(match[2])
            if chinese is not None:
                is_percent = bool(match[1] or match[3])
                known.add(Quantity(chinese * (10 if match[3] else 1), is_percent=is_percent))
    return list(known)


def is_supported(claim: Quantity, known: Iterable[Quantity]) -> bool:
    """True when a source states the number, allowing for rounding and for another unit."""
    for quantity in known:
        same_kind = claim.is_percent == quantity.is_percent or (
            # Tables give percentages without a sign; a whole number there could be anything.
            claim.is_percent and quantity.is_bare and claim.value % 1 != 0)
        if same_kind and abs(claim.value - quantity.value) <= claim.tolerance + 1e-9:
            return True
    return False


def unsupported(text: str, known: Iterable[Quantity]) -> list[Quantity]:
    """Return the checkable numbers of a text that no source states."""
    pool = list(known)
    return [claim for claim in find_quantities(text) if claim.checkable and not is_supported(claim, pool)]
