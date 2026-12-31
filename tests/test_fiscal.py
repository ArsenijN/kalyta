"""Links to the tax service's site from what is printed, and damaged QR codes.

All the numbers are made up.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest
import zxingcpp
from PIL import Image

from kalyta import fiscal, qr_check, reed_solomon
from kalyta.receipt_text import parse_qr

TEXT = """ТОВ "ВИГАДАНА КРАМНИЦЯ"
ПН 000000000000
ІД 00000000
ЧЕК 12
Лампа вигадана    63,00 А
СУМА    63,00 ГРН
ЧЕК № A1JkqBBBeeB
14.11.2026 13:34:11
ФН ПРРО 4000000001
ФІСКАЛЬНИЙ ЧЕК
"""


def test_a_link_from_what_is_printed() -> None:
    told = fiscal.printed(TEXT, 6300)
    assert told == fiscal.Printed(
        "A1JkqBBBeeB", "4000000001", datetime(2026, 11, 14, 13, 34, 11), True, 6300
    )
    found = fiscal.links(told)
    query = parse_qs(urlsplit(found[0]).query)
    assert query == {
        "id": ["A1JkqBBBeeB"],
        "date": ["20261114"],
        "time": ["13:34:11"],
        "fn": ["4000000001"],
        "sm": ["63.00"],
    }
    assert "13%3A34%3A11" in found[0]
    # A capital J is more often a misread l.
    assert len(found) == 3 and "id=A1lkqBBBeeB&" in found[1]
    receipt = parse_qr(found[0])
    assert receipt is not None and receipt.total == 6300


@pytest.mark.parametrize(
    ("line", "number"),
    [
        ("4ЕК N 1234567890", "1234567890"),
        ("ЧЕК ФН 1234567890", "1234567890"),
        ("4ek № А1Вk0сССееВ", "A1Bk0cCCeeB"),  # with Cyrillic letters
        ("ЧЕК  Аа5К bb3 СС", "Aa5K_bb3_CC"),
        ("4EKN1234", "1234"),
    ],
)
def test_numbers_of_receipts(line: str, number: str) -> None:
    told = fiscal.printed(TEXT.replace("ЧЕК № A1JkqBBBeeB", line), 6300)
    assert told is not None and told.number == number


def test_other_numbers_are_not_taken() -> None:
    assert fiscal.printed(TEXT.replace("ФН ПРРО 4000000001", "ПН 4000000001"), 6300) is None
    assert fiscal.printed(TEXT.replace("14.11.2026", ""), 6300) is None
    assert fiscal.printed("ФІСКАЛЬНИЙ ЧЕК\nЧЕК # [100:200.300]\n" + TEXT[-80:], None) is None


def code(text: str, version: int, level: str, mask: int) -> Image.Image:
    made = zxingcpp.create_barcode(
        text, zxingcpp.BarcodeFormat.QRCode, version=version, ec_level=level, data_mask=mask
    )
    picture = Image.fromarray(made.to_image(scale=4)).convert("L")
    page = Image.new("L", (900, 900), 255)
    page.paste(picture, (150, 150))
    return page


@pytest.mark.parametrize("version", range(1, qr_check.MAX_VERSION + 1))
def test_codes_are_made_as_others_make_them(version: int) -> None:
    for n, level in enumerate("LMQH"):
        shape = qr_check.Shape(version, level, (version + n) % 8)
        # Only small letters: the encoder has no shorter way to write them.
        room = sum(shape.sizes) - (3 if version > 9 else 2)
        text = ("abcdefghijklmnopqrstuvwxyz" * 20)[: room - version % 3]
        (read,) = zxingcpp.read_barcodes(code(text, version, level, shape.mask))
        taken = qr_check._modules(read)
        assert taken is not None and taken[0] == shape
        seen = qr_check._seen(shape, [taken[1]])
        blocks = qr_check.encode(text.encode(), shape)
        assert blocks == seen.data
        assert tuple(qr_check.check_bytes(b, shape.check) for b in blocks) == seen.check


def damaged(text: str, shape: qr_check.Shape, share: float) -> qr_check.Seen:
    """The code of the text with this share of its bits wrong."""
    dice = random.Random(7)

    def spoil(data: bytes) -> bytes:
        return bytes(b ^ sum((dice.random() < share) << k for k in range(8)) for b in data)

    blocks = qr_check.encode(text.encode(), shape)
    assert blocks is not None
    check = [qr_check.check_bytes(b, shape.check) for b in blocks]
    return qr_check.Seen(shape, tuple(map(spoil, blocks)), tuple(map(spoil, check)))


@pytest.mark.parametrize(
    "order",
    [
        "date=20261114&time=1334&id={}&sm=63.0&fn=4000000001",
        "id={}&date=20261114&time=13:34:11&fn=4000000001&sm=63.00",
    ],
)
def test_a_damaged_code_corrects_the_number(order: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real = fiscal.SITE + order.format("AllkqB8BeeB")
    told = fiscal.printed(TEXT.replace("A1JkqBBBeeB", "A1JkqB8BeeB"), 6300)
    assert told is not None
    picture = Image.new("L", (1, 1))
    for shape in (qr_check.Shape(7, "M", 7), qr_check.Shape(7, "L", 2)):
        monkeypatch.setattr(qr_check, "look", lambda _, s=shape: [damaged(real, s, 0.12)])
        assert fiscal.confirmed(picture, told) == real
        # Too damaged, or of another receipt: nothing is confirmed.
        monkeypatch.setattr(qr_check, "look", lambda _, s=shape: [damaged(real, s, 0.4)])
        assert fiscal.confirmed(picture, told) is None
        other = real.replace("AllkqB8BeeB", "Zx7_pQr-Tw2")
        monkeypatch.setattr(qr_check, "look", lambda _, s=shape, o=other: [damaged(o, s, 0.1)])
        assert fiscal.confirmed(picture, told) is None


def test_mistakes_are_corrected_up_to_the_limit() -> None:
    dice = random.Random(3)
    for count in (7, 10, 16, 30):
        for wrong in range(count // 2 + 2):
            data = dice.randbytes(40)
            word = data + qr_check.check_bytes(data, count)
            seen = bytearray(word)
            for place in dice.sample(range(len(word)), wrong):
                seen[place] ^= dice.randrange(1, 256)
            right = reed_solomon.corrected(bytes(seen), count)
            assert right == word if wrong <= count // 2 else right != word


def spoiled(text: str, shape: qr_check.Shape, known: int, others: int) -> qr_check.Seen:
    """In each block, this many wrong bytes of the data and of the check ones."""
    dice = random.Random(5)

    def spoil(data: bytes, wrong: int) -> bytes:
        seen = bytearray(data)
        for place in dice.sample(range(len(data)), wrong):
            seen[place] ^= dice.randrange(1, 256)
        return bytes(seen)

    blocks = qr_check.encode(text.encode(), shape)
    assert blocks is not None
    check = [spoil(qr_check.check_bytes(b, shape.check), others) for b in blocks]
    return qr_check.Seen(shape, tuple(spoil(b, known) for b in blocks), tuple(check))


@pytest.mark.parametrize("number", ["T1kxe6WdhK4", "T1kx06", "T1kxe6WdhK"])
def test_a_number_read_all_wrong_is_taken_from_the_code(
    number: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = "date=20261114&time=1334&id=T7xkeWbdnRa&sm=63.0&fn=4000000001"
    real, shape = fiscal.SITE + order, qr_check.Shape(6, "M", 7)
    told = fiscal.printed(TEXT.replace("A1JkqBBBeeB", number), 6300)
    assert told is not None and told.number == number
    picture = Image.new("L", (1, 1))
    monkeypatch.setattr(qr_check, "look", lambda _: [spoiled(real, shape, 9, 3)])
    assert fiscal.confirmed(picture, told) == real
    # The till's number was misread, too.
    monkeypatch.setattr(qr_check, "look", lambda _: [spoiled(real, shape, 3, 2)])
    assert fiscal.confirmed(picture, replace(told, till="4000000007")) == real
    # Another sum: it is not the code of this receipt.
    assert fiscal.confirmed(picture, replace(told, total=6400)) is None
    monkeypatch.setattr(qr_check, "look", lambda _: [spoiled(real, shape, 9, 9)])
    assert fiscal.confirmed(picture, told) is None


def test_no_code_on_the_picture() -> None:
    assert qr_check.look(Image.new("L", (300, 300), 255)) == []
