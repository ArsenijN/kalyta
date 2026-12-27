from __future__ import annotations

import pytest

from kalyta.bot.parse import ParseError, TextPart, parse_allocation, parse_comment, quote
from kalyta.money import format_money, parse_amount


@pytest.mark.parametrize(
    ("token", "kop"),
    [("156", 15_600), ("156,5", 15_650), ("156.05", 15_605), ("72грн", 7_200), ("0,99", 99)],
)
def test_parse_amount(token: str, kop: int) -> None:
    assert parse_amount(token) == kop


@pytest.mark.parametrize("token", ["11-Б", "1,234", "abc", "-5", "1.2.3", ""])
def test_parse_amount_rejects(token: str) -> None:
    assert parse_amount(token) is None


def test_format_money() -> None:
    assert format_money(-389_600) == "−3 896,00 ₴"
    assert format_money(600_000, sign=True) == "+6 000,00 ₴"
    assert format_money(5) == "0,05 ₴"


def test_people_amounts_and_notes() -> None:
    assert parse_allocation("тітка 720 лампи, я 180 лампа") == [
        TextPart("тітка", 72_000, "лампи"),
        TextPart("я", 18_000, "лампа"),
    ]


def test_funds_with_currency_and_newlines() -> None:
    assert parse_allocation("гальма 4000 грн\nтусовка 1500; тижневики 500") == [
        TextPart("гальма", 400_000, None),
        TextPart("тусовка", 150_000, None),
        TextPart("тижневики", 50_000, None),
    ]


def test_name_with_digits_and_remainder() -> None:
    assert parse_allocation("11-Б 300 зошити, особисті") == [
        TextPart("11-Б", 30_000, "зошити"),
        TextPart("особисті", None, None),
    ]


def test_amount_without_name_and_confirmation() -> None:
    assert parse_allocation("720 лампи") == [TextPart("", 72_000, "лампи")]
    assert parse_allocation("на мрію! 200") == [TextPart("на мрію", 20_000, None, True)]


@pytest.mark.parametrize(
    ("text", "message"),
    [("", "жодної"), (" , ", "жодної"), ("а, б", "лише одна"), ("я 0", "нульовою")],
)
def test_parse_errors(text: str, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse_allocation(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("мама 113,50 Хліб вафлі та рошетто", [("мама", 11_350, "Хліб вафлі та рошетто")]),
        ("мама 113.50 хліб", [("мама", 11_350, "хліб")]),
        ("тітка 7,5, я 2,50", [("тітка", 750, None), ("я", 250, None)]),
        ("тітка 720,я 180", [("тітка", 72_000, None), ("я", 18_000, None)]),
        ("тітка 720 ,я", [("тітка", 72_000, None), ("я", None, None)]),
    ],
)
def test_decimal_comma_is_not_a_separator(
    text: str, expected: list[tuple[str, int | None, str | None]]
) -> None:
    assert [(p.name, p.amount, p.note) for p in parse_allocation(text)] == expected


@pytest.mark.parametrize(
    "text", ["ілля -1000 за телефон", "ілля −1000 за телефон", "ілля +1000 за телефон"]
)
def test_sign_before_amount_is_ignored(text: str) -> None:
    assert parse_allocation(text) == [TextPart("ілля", 100_000, "за телефон")]


def test_hashtags_set_categories() -> None:
    assert parse_allocation("мама 113,50 хліб #продукти, я #кафе") == [
        TextPart("мама", 11_350, "хліб", tag="продукти"),
        TextPart("я", None, None, tag="кафе"),
    ]
    assert parse_allocation("#кава_вдома") == [TextPart("", None, None, tag="кава_вдома")]
    with pytest.raises(ParseError):
        parse_allocation("я 10 #кафе #продукти")


@pytest.mark.parametrize(
    ("text", "part"),
    [
        ("к: подарунок", TextPart("", None, "подарунок")),
        ("K: 2 кави, булочка", TextPart("", None, "2 кави, булочка")),
        ("Коментар: кава #кафе", TextPart("", None, "кава", tag="кафе")),
        ("я подарунок другу", TextPart("я", None, "подарунок другу")),
        ("мама: за квитки", TextPart("мама", None, "за квитки")),
        ("мама: 120 хліб", TextPart("мама", 12_000, "хліб")),
        ("мама 120 хліб: білий", TextPart("мама", 12_000, "хліб: білий")),
        ("я 180 к: лампа", TextPart("я", 18_000, "к: лампа")),
    ],
)
def test_a_note_without_an_amount(text: str, part: TextPart) -> None:
    assert parse_allocation(text) == [part]


def test_a_comment_takes_the_rest_next_to_other_parts() -> None:
    parts = parse_allocation("мама 113,50 хліб, к: решта, моя")
    assert set(parts) == {TextPart("мама", 11_350, "хліб"), TextPart("", None, "решта, моя")}


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("Десятина 12389,59₴ + Цдака 100₴", [("Десятина", 1_238_959), ("Цдака", 10_000)]),
        ("Десятина (12 389,59грн) + Цдака (5 грн.)", [("Десятина", 1_238_959), ("Цдака", 500)]),
        ("Десятина: 100, Цдака: 20", [("Десятина", 10_000), ("Цдака", 2_000)]),
        ("дякую!", []),
        ("Десятина + Цдака", []),
        ("", []),
    ],
)
def test_comment_that_spells_out_a_split(text: str, parts: list[tuple[str, int]]) -> None:
    assert parse_comment(text) == parts


def test_quotes_hold_plain_text() -> None:
    parts = parse_allocation('я 100 "2 кави, булочка #1"; "Відпустка 2026" 50; “Мрія, ні”: “а;б”')
    assert [(p.name, p.amount, p.note, p.tag) for p in parts] == [
        ("я", 10_000, "2 кави, булочка #1", None),
        ("Відпустка 2026", 5_000, None, None),
        ("Мрія, ні", None, "а;б", None),
    ]
    assert quote("за квитки 2") == "за квитки 2"
    assert quote("2 кави, булочка") == '"2 кави, булочка"'
    assert quote("Відпустка 2026", name=True) == '"Відпустка 2026"'
    with pytest.raises(ParseError, match="Відпустка 2026"):
        parse_allocation('"Відпустка 2026" 0')
