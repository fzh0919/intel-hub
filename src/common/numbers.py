"""Read quantities from text and compare them: Chinese and English claims, sources in more languages (L0)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from src.common.foreign_numbers import foreign_quantities, with_mainland_units
from src.common.number_words import WORD_VALUES, compound_numbers

_SCALES: dict[str, float] = {
    "万亿": 1e12, "千亿": 1e11, "百亿": 1e10, "十亿": 1e9, "亿": 1e8, "千万": 1e7, "百万": 1e6, "十万": 1e5, "万": 1e4,
    "trillion": 1e12, "trn": 1e12, "tn": 1e12, "billion": 1e9, "bn": 1e9, "million": 1e6, "mln": 1e6, "mn": 1e6,
    "thousand": 1e3, "hundred": 1e2, "k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12,
}
_PERCENT = {"%": 1.0, "％": 1.0, "percent": 1.0, "per cent": 1.0, "percentage point": 1.0, "个百分点": 1.0, "成": 10.0,
            "个基点": 0.01, "基点": 0.01, "bps": 0.01, "bp": 0.01, "basis point": 0.01, "pct": 1.0, "pc": 1.0}
_SCALE_WORDS = "万亿|千亿|百亿|十亿|亿|千万|百万|十万|万|trillion|trn|tn|billion|bn|million|mln|mn|thousand|hundred"
_SEP = r"[\s\-‑]"
# 成 is a unit only when it does not begin another word (成员, 成功, 成本 …); 三成本地企业 is still 30%.
_CHENG = r"成(?!员(?!工)|功|立|为|果|绩|人(?!员)|熟|本(?!地|土|周|月)|交(?!易)|年(?!轻)|长(?!期)|分(?!别)|就(?!业)|品(?!牌)|都(?!是))"
_SPECIAL_UNITS = {"成": _CHENG, "bps": r"bps(?![A-Za-z])", "bp": r"bp(?![A-Za-z])",
                  "pct": r"(?-i:pct)(?![A-Za-z])", "pc": r"(?-i:pc)(?![A-Za-z])"}  # "PC" is a computer
_PERCENT_WORDS = "|".join(
    _SPECIAL_UNITS.get(word) or re.escape(word).replace(r"\ ", _SEP)
    for word in sorted(_PERCENT, key=len, reverse=True))
_CURRENCY = "美元|欧元|英镑|日元|日圆|人民币|港元|韩元|瑞郎|元"
_QUANTITY_RE = re.compile(
    rf"(?<![A-Za-z0-9_.])(?<![A-Za-z][-‑])(?P<currency>[$€£¥]\s?)?"
    rf"(?P<number>\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    rf"(?:(?:[-‑]|\s*)(?P<percent>{_PERCENT_WORDS})|[\s-]*(?P<scale>{_SCALE_WORDS})(?![A-Za-z])|(?P<letter>[kmbt])(?![A-Za-z]))?"
    rf"(?:\s*(?P<unit>{_CURRENCY}))?", re.IGNORECASE)
_RANGE_RE = re.compile(r"\s*(?:-|–|—|~|～|至|到|to|and|和)\s*", re.IGNORECASE)
_NOT_A_QUANTITY_AFTER = re.compile(r"\s*(?:年(?!来|内|间)|世纪|月|日|号|时|点|:\d|：\d|/\d|-\d{1,2}(?!\d)|(?:st|nd|rd|th)\b|[A-Za-z])")
_NOT_A_QUANTITY_BEFORE = re.compile(r"(?:第\s*|\d[:：/]|\d-|#)$")
_APPROXIMATE_BEFORE = re.compile(r"(?:超|超过|逾|近|约|大约|接近|不到|将近)\s*[$€£¥]?$")
_APPROXIMATE_AFTER = re.compile(r"\s*(?:多|余|左右|以上|上下)")
_SMALLEST_CHECKED = 11

_WORDS = "|".join(sorted(WORD_VALUES, key=len, reverse=True))
_WORD_NUMBER_RE = re.compile(
    rf"\b(?P<first>{_WORDS})(?:[\s-](?P<second>{_WORDS}))?(?:[\s-](?P<scale>hundred|thousand|million|billion|trillion))?"
    rf"(?:{_SEP}(?P<percent>percent|per{_SEP}cent|percentage{_SEP}point|basis{_SEP}point))?", re.IGNORECASE)
_FRACTIONS = {"half": 50.0, "halved": 50.0, "quarter": 25.0, "one-third": 100 / 3, "a third": 100 / 3,
              "two-thirds": 200 / 3, "three-quarters": 75.0, "一半": 50.0, "三分之一": 100 / 3, "三分之二": 200 / 3,
              "四分之一": 25.0, "四分之三": 75.0, "五分之一": 20.0, "dozen": 12.0, "一打": 12.0,
              "半数": 50.0, "절반": 50.0, "hälfte": 50.0, "moitié": 50.0, "ein drittel": 100 / 3, "un tiers": 100 / 3,
              "zwei drittel": 200 / 3, "deux tiers": 200 / 3, "ein viertel": 25.0, "un quart": 25.0}
_ZH_DIGITS = {digit: value for value, digit in enumerate("零一二三四五六七八九")} | {"两": 2, "〇": 0}
_ZH_NUMBER_RE = re.compile(rf"(百分之)?([零〇一二两三四五六七八九十百千万亿点]{{1,12}})({_CHENG})?")

# English idioms are read in sources only, never in claims.
_NUMBER = rf"(?:\d+(?:\.\d+)?|(?:{_WORDS})(?:[\s-](?:{_WORDS}))?)"
_START = r"(?<![\w.,])"
_NOT_AFTER_AND = r"(?<!and[\s-])(?<!and[\s-]a[\s-])"  # "one and a half million" is not half a million
_SCALE_NAMES = "thousand|million|billion|trillion"


def _value(number: str) -> float:
    """Read "12", "twelve" or "twenty-five"."""
    if number[0].isdigit():
        return float(number)
    return sum(WORD_VALUES[word] for word in re.split(_SEP, number.lower()))


def _part_of_one(words: str) -> float:
    """Read "half a", "a quarter of a", "three-quarter" or plain "a"."""
    parts = (("three", 0.75), ("quarter", 0.25), ("half", 0.5))
    return next((value for word, value in parts if word in words.lower()), 1.0)


def _points(match: re.Match[str]) -> float | None:
    value = _value(match["number"])
    return value if value <= 100 else None


def _ratio(match: re.Match[str]) -> float | None:
    part, whole = _value(match["part"]), _value(match["whole"])
    return 100 * part / whole if whole in (2, 3, 4, 5, 10, 20, 100) and 0 < part < whole else None


def _scaled_part(match: re.Match[str]) -> float:
    second = _SCALES[match["second"].lower()] if match["second"] else 1.0
    return _part_of_one(match["part"]) * _SCALES[match["scale"].lower()] * second


# (cheap test on the lowered text that skips the full scan, pattern, reader of its value, is it a percentage)
_IDIOMS: tuple[tuple[re.Pattern[str], re.Pattern[str], Callable[[re.Match[str]], float | None], bool], ...] = tuple(
    (re.compile(hint), re.compile(pattern, re.IGNORECASE), reader, is_percent)
    for hint, pattern, reader, is_percent in (
        # "a 12-point lead": percentage points; larger numbers are index points.
        (rf"(?:\d|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|teen|ty){_SEP}*points?\b",
         rf"{_START}(?P<number>{_NUMBER}){_SEP}*points?\b(?!{_SEP}+(?:plan|program|programme|scale|checklist|agenda)\b)",
         _points, True),
        # "a quarter-point cut", "half a percentage point"
        (r"(?:half|quarter)[a-z\s\-‑]{0,20}point",
         rf"(?<!\w){_NOT_AFTER_AND}(?P<part>three{_SEP}quarters?|quarter|half)(?:{_SEP}of)?(?:{_SEP}an?)?"
         rf"(?:{_SEP}percentage)?{_SEP}point\b(?!{_SEP}+(?:of{_SEP}+sale|in{_SEP}+time))",
         lambda match: _part_of_one(match["part"]), True),
        # "seven in ten", "three out of four"
        (rf"(?:in|of){_SEP}(?:two|three|four|five|ten|twenty|(?:[2-5]|10|20|100)\b)",
         rf"{_START}(?P<part>{_NUMBER}){_SEP}(?:in|out{_SEP}of){_SEP}(?P<whole>{_NUMBER})(?!\w|[.,]\d)", _ratio, True),
        # "two-fifths", "a tenth of"; "a fifth straight month" is an ordinal.
        (r"fifth|tenth",
         rf"{_START}(?P<top>one|two|three|four|six|seven|eight|nine|a(?={_SEP}(?:fifth|tenth)"
         rf"(?:\s+(?:of|to|from|since|last|this|higher|lower|more|less)\b|\s*[.,;:!?)\"”]|\s*$)))"
         rf"{_SEP}(?P<bottom>fifth|tenth)s?\b",
         lambda match: (1 if match["top"].lower() == "a" else _value(match["top"]))
         * (20 if match["bottom"].lower() == "fifth" else 10), True),
        (r"dozen", rf"{_START}(?P<number>{_NUMBER}){_SEP}dozen\b", lambda match: 12 * _value(match["number"]), False),
        # "half a million", "a trillion-dollar company"
        (rf"(?:half|quarter|a|an){_SEP}(?:hundred|{_SCALE_NAMES})|(?:half|quarter){_SEP}(?:of{_SEP})?an?{_SEP}",
         rf"{_START}{_NOT_AFTER_AND}(?P<part>three{_SEP}quarters{_SEP}of{_SEP}an?|(?:a{_SEP})?quarter{_SEP}of{_SEP}an?"
         rf"|a{_SEP}quarter|(?:an?{_SEP})?half(?:{_SEP}an?)?|an?){_SEP}(?P<scale>hundred|{_SCALE_NAMES})"
         rf"(?:{_SEP}(?P<second>{_SCALE_NAMES}))?\b", _scaled_part, False),
    ))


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


def _percent_factor(unit: str) -> float:
    return _PERCENT[re.sub(_SEP, " ", unit.lower())]


def _matched_quantity(text: str, match: re.Match[str]) -> Quantity:
    number = match["number"].replace(",", "")
    percent, scale = match["percent"], match["scale"] or match["letter"]
    factor = _percent_factor(percent) if percent else _SCALES[scale.lower()] if scale else 1.0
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
                factor = _percent_factor(unit) if follower[0]["percent"] else _SCALES[unit.lower()]
                quantity = Quantity(
                    quantity.value * factor, is_percent=bool(follower[0]["percent"]),
                    tolerance=quantity.tolerance * factor)
        result.append(quantity)
    return result


def find_quantities(text: str) -> list[Quantity]:
    """Return the numbers written with digits, in reading order."""
    return _with_range_units(text, [(match, _matched_quantity(text, match)) for match in _QUANTITY_RE.finditer(text)])


def _idiom_quantities(text: str) -> Iterator[Quantity]:
    lowered = text.lower()
    for hint, pattern, reader, is_percent in _IDIOMS:
        for match in pattern.finditer(text) if hint.search(lowered) else ():
            value = reader(match)
            if value is not None:
                yield Quantity(value, is_percent=is_percent)


def source_quantities(texts: Iterable[str]) -> list[Quantity]:
    """Return every number a source may be read to contain, including numbers written as words."""
    known: set[Quantity] = set()
    originals = list(texts)
    for text in originals:
        known.update(Quantity(value, is_percent=is_percent) for value, is_percent in foreign_quantities(text))
    for text in dict.fromkeys([*originals, *map(with_mainland_units, originals)]):
        for match in _QUANTITY_RE.finditer(text):
            quantity = _matched_quantity(text, match)
            known.add(quantity)
            if not (match["percent"] or match["currency"]):  # "300m" may be metres, "20" may belong to "20-30%"
                known.add(Quantity(float(match["number"].replace(",", "")), is_bare=not match["scale"]))
        known.update(find_quantities(text))
        for match in _WORD_NUMBER_RE.finditer(text):
            value = WORD_VALUES[match["first"].lower()] + WORD_VALUES.get((match["second"] or "").lower(), 0)
            value *= _SCALES[match["scale"].lower()] if match["scale"] else 1
            percent = match["percent"]
            known.add(Quantity(value * (_percent_factor(percent) if percent else 1.0), is_percent=bool(percent)))
        known.update(_idiom_quantities(text))
        known.update(
            Quantity(value * _PERCENT.get(unit, 1.0), is_percent=bool(unit)) for value, unit in compound_numbers(text))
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
