"""Numbers in sources of other languages support the Chinese text, and wrong ones still do not."""

from __future__ import annotations

import time
import unittest

from src.common.numbers import source_quantities, unsupported


def _missing(claim: str, source: str) -> list[float]:
    return [quantity.value for quantity in unsupported(claim, source_quantities([source]))]


class ForeignNumberTests(unittest.TestCase):
    def test_same_number(self) -> None:
        for claim, sources in (
            ("投资 15 亿日元", ("投資額は15億円", "投資額は１５億円", "十五億円を投資", "15억 엔 투자", "投資15億日圓")),
            ("投资 1.5 万亿日元", ("1兆5000億円を投資", "1兆5,000億円", "1조5000억 엔", "1조 5000억 엔", "投資1.5兆日圓")),
            ("约 3 万人", ("約3万人が参加", "약 3만명", "約3萬人")),
            ("3.5 万人", ("3万5000人", "3만5000명", "3만 5천명 이상 3만5000명")),
            ("上涨 20%", ("2割上昇した", "20パーセント上昇", "20퍼센트 상승")),
            ("上涨 25%", ("2割5分の上昇",)),
            ("约 33% 的人", ("3分の1が反対", "3분의 1이 반대", "ein Drittel der Menschen", "un tiers des salariés")),
            ("投资 15 亿欧元", ("1,5 Milliarden Euro", "1,5 Mrd. Euro", "1,5 milliard d'euros", "1.500 millones de euros",
                            "1,5 miliardi di euro", "1\u202f500 millions d'euros")),
            ("投资 350 万欧元", ("3,5 Millionen Euro", "3,5 millions d'euros", "3,5 millones de euros")),
            ("200 万人", ("zwei Millionen Menschen", "deux millions de personnes")),
            ("1.2 万人", ("12.000 Menschen", "12\u202f000 personnes", "12 000 personnes", "12.000 personas")),
            ("增长 2.5%", ("2,5 Prozent mehr", "2,5 %", "2,5 pour cent", "un 2,5 por ciento", "2.5%上昇", "2.5% 상승")),
            ("上升 0.5 个百分点", ("0,5 Prozentpunkte", "0,5 point de pourcentage", "0.5ポイント上昇", "0.5%포인트")),
            ("降息 25 个基点", ("um 25 Basispunkte", "de 25 points de base", "на 25 базисных пунктов")),
            ("投资 15 亿卢布", ("1,5 млрд рублей", "1,5 миллиарда рублей")),
            ("投资 350 万卢布", ("3,5 млн рублей", "3,5 миллиона рублей", "3,5 миллионов")),
            ("投资 2 万亿卢布", ("2 трлн рублей", "2 триллиона рублей", "два триллиона")),
            ("1.2 万人", ("12 тыс. человек", "12 тыс.человек", "12 тысяч человек", "12 000 человек",
                        "12\u00a0000 человек", "12\u202f000 человек")),
            ("增长 2.5%", ("на 2,5%", "на 2,5 процента", "2,5 процентов")),
            ("上升 0.5 个百分点", ("на 0,5 процентного пункта", "на 0,5 п.п.")),
            ("200 万人", ("два миллиона человек",)),
            ("2000 人", ("две тысячи человек",)),
            ("100 万人", ("один миллион человек",)),
            ("1000 人", ("одна тысяча человек",)),
            ("1000 万人", ("десять миллионов человек",)),
        ):
            for source in sources:
                with self.subTest(claim=claim, source=source):
                    self.assertEqual(_missing(claim, source), [])

    def test_other_numbers_stay_unsupported(self) -> None:
        for claim, source, value in (
            ("投资 150 亿日元", "投資額は15億円", 1.5e10), ("投资 5 万亿日元", "1兆5000億円を投資", 5e12),
            ("投资 15 亿欧元", "1,5 Millionen Euro", 1.5e9), ("增长 25%", "2,5 Prozent", 25),
            ("约 5 万人", "약 3만명", 5e4), ("上涨 2%", "2割上昇", 2), ("1.5 亿人", "1,5 Milliarden", 1.5e8),
            ("投资 15 亿卢布", "1,5 миллиона рублей", 1.5e9), ("增长 25%", "2,5 процента", 25),
            ("约 5 万人", "3 тыс. человек", 5e4), ("300 万人", "два миллиона человек", 3e6),
        ):
            with self.subTest(claim=claim, source=source):
                self.assertEqual(_missing(claim, source), [value])

    def test_english_and_chinese_sources_are_read_as_before(self) -> None:
        self.assertEqual(_missing("达 25 亿美元", "worth $2.5 million, up 25 in 2025"), [2.5e9])
        self.assertEqual(_missing("共 1234 人", "groups of 1,234 and 56"), [])
        self.assertEqual(_missing("增长 15%", "between 1, 5 and 7 percent"), [15])

    def test_long_articles_are_read_quickly(self) -> None:
        for source in ("1 " * 20_000, "3万5000人が" * 6_000, "12.000.000,5 Menschen " * 2_000):
            started = time.perf_counter()
            source_quantities([source])
            self.assertLess(time.perf_counter() - started, 5)


if __name__ == "__main__":
    unittest.main()
