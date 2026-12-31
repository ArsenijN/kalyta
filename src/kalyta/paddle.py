"""PaddleOCR's East Slavic model: reads crumpled receipts far better than Tesseract.

Optional: the ``ocr`` extra and two models, 13 MB together, which the installation
fetches (``python -m kalyta.paddle fetch``). It is run as a program of its own
(``python -m kalyta.paddle read < picture``): its memory is given back after each receipt,
and neither a crash nor the lack of memory takes the service down.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import astuple, dataclass
from pathlib import Path

from PIL import Image, ImageOps

MODELS = Path(sys.prefix) / "share" / "kalyta-ocr"
_SOURCE = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv5"
_DETECT = "ch_PP-OCRv5_det_mobile.onnx"  # finds text of any language
_READ = "eslav_PP-OCRv5_rec_mobile.onnx"
_FILES = {
    _DETECT: ("det", "4d97c44a20d30a81aad087d6a396b08f786c4635742afc391f6621f5c6ae78ae"),
    _READ: ("rec", "08705d6721849b1347d26187f15a5e362c431963a2a62bfff4feac578c489aab"),
}
FIND_AT = 1280  # the long side when looking for lines: less loses them, more takes memory
SURE = 0.6

_PRICE = re.compile(r"[-−]?\d[\d ]*[.,;]{1,2}\s?\d\d\s?\S{0,3}")
# Digits it takes for the letters they look like.
_SIX = re.compile(r"(?<=[а-яіїєґ]{2})6(?=[^\W\d_])|\b6(?=[а-яіїєґ]{3})", re.I)
# A receipt's number: capitals and the alphabet matter there.
_OWN_NUMBER = re.compile(r"^(\W*[ч4][еe][кk]\b\W*(?:(?:N[oо]?|№|ФН)\b)?)(.*\d.*)$", re.I)
_FOUR = re.compile(r"\b4(?=[ЕеEe][КкKk]\b)")
_WORD = re.compile(r"[^\W\d_]+")
_LATIN, _CYRILLIC = "ABCEHIKMOPTXYaceikopxy", "АВСЕНІКМОРТХУасеікорху"
_TO_CYRILLIC = str.maketrans(_LATIN, _CYRILLIC)
_TO_LATIN = str.maketrans(_CYRILLIC, _LATIN)


@dataclass(frozen=True, slots=True)
class Box:
    """A piece of a line; the paper may be tilted, so its ends are at their own heights."""

    left: float
    right: float
    left_y: float  # of the top edge
    right_y: float
    height: float
    text: str
    score: float = 1.0

    @property
    def top(self) -> float:
        return min(self.left_y, self.right_y)

    @property
    def bottom(self) -> float:
        return max(self.left_y, self.right_y) + self.height

    @property
    def tall(self) -> bool:
        return self.height > 1.5 * (self.right - self.left)


def available() -> bool:
    installed = all(importlib.util.find_spec(name) for name in ("rapidocr", "onnxruntime"))
    return installed and all((MODELS / name).is_file() for name in _FILES)


def lines(boxes: Iterable[Box]) -> str:
    """The text line by line, the prices at the end of the lines they are printed on."""
    found = sorted(boxes, key=lambda b: b.left_y)
    names = [b for b in found if not _PRICE.fullmatch(b.text)]
    rows = {id(b): (b.left_y, b.text) for b in names}
    for price in found:
        if id(price) in rows:
            continue
        near = min(
            (b for b in names if b.right <= price.left + price.height / 2),
            key=lambda b: _apart(b, price),
            default=None,
        )
        if near is not None and _apart(near, price) < 0.7 * price.height:
            y, text = rows[id(near)]
            rows[id(near)] = (y, f"{text}    {price.text}")
        else:
            rows[id(price)] = (price.left_y, price.text)
    ordered = sorted(rows.values(), key=lambda row: row[0])
    return "\n".join(_letters(text) for _, text in ordered)


def _letters(line: str) -> str:
    if (number := _OWN_NUMBER.match(line)) is not None:
        return _letters(number[1]) + number[2]
    line = _WORD.sub(_one_alphabet, _FOUR.sub("Ч", line))
    return _SIX.sub(
        lambda m: "Б" if line[m.end()].isupper() and line[: m.start()][-1:].isupper() else "б", line
    )


def unmixed(text: str) -> str:
    """Shops write Cyrillic words with some Latin letters in them; no search finds those."""

    def one(match: re.Match[str]) -> str:
        word = match[0]
        mixed = re.search("[A-Za-z]", word) and re.search("[А-ЯІЇЄҐа-яіїєґ]", word)
        return _one_alphabet(match) if mixed else word

    return _WORD.sub(one, text)


def _apart(name: Box, price: Box) -> float:
    """How far the price is from the line, continued straight or with the same tilt."""
    tilt = (name.right_y - name.left_y) / max(name.right - name.left, 1)
    ahead = name.right_y + tilt * (price.left - name.right)
    return min(abs(ahead - price.left_y), abs(name.right_y - price.left_y))


def _one_alphabet(match: re.Match[str]) -> str:
    """The model takes look-alike letters from both alphabets, and capitals at random."""
    word = match[0]
    cyrillic, latin = word.translate(_TO_CYRILLIC), word.translate(_TO_LATIN)
    if not re.search("[A-Za-z]", cyrillic):
        ragged = not cyrillic.isupper() and not cyrillic[1:].islower() and len(cyrillic) > 3
        if ragged:
            return cyrillic[0] + cyrillic[1:].lower()
        return cyrillic
    return latin if latin.isascii() else word


def fetch() -> None:
    """Download the models that are not here yet; each must be exactly the known file."""
    import httpx

    MODELS.mkdir(parents=True, exist_ok=True)
    for name, (kind, digest) in _FILES.items():
        path = MODELS / name
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            continue
        got = httpx.get(f"{_SOURCE}/{kind}/{name}", follow_redirects=True, timeout=60)
        got.raise_for_status()
        if hashlib.sha256(got.content).hexdigest() != digest:
            raise SystemExit(f"{name} is not the file expected")
        part = path.with_suffix(".part")
        part.write_bytes(got.content)
        part.chmod(0o644)
        part.replace(path)


def shrink(photo: bytes, side: int) -> bytes:
    """A huge scan as a grey picture of a useful size; takes over a gigabyte for some."""
    import pillow_heif

    pillow_heif.register_heif_opener()
    Image.MAX_IMAGE_PIXELS = None  # the caller has checked
    image = Image.open(io.BytesIO(photo))
    turned = image.getexif().get(0x0112, 1)
    grey = image.convert("L")
    del image
    grey = grey.reduce(max(1, max(grey.size) // side))
    grey.thumbnail((side, side), Image.Resampling.LANCZOS)
    grey.getexif()[0x0112] = turned
    out = io.BytesIO()
    ImageOps.exif_transpose(grey).save(out, "PPM")
    return out.getvalue()


def _read(picture: bytes) -> list[Box]:
    from rapidocr import RapidOCR  # heavy; only in the process that reads

    threads = max(1, (os.cpu_count() or 2) // 2)
    engine = RapidOCR(
        params={
            "Global.use_cls": False,
            "Global.log_level": "error",
            "Global.max_side_len": 2600,
            "Det.model_path": str(MODELS / _DETECT),
            "Det.limit_type": "max",
            "Det.limit_side_len": FIND_AT,
            "Rec.model_path": str(MODELS / _READ),
            "Rec.rec_batch_num": 1,  # lines of different length together: slower, more memory
            "EngineConfig.onnxruntime.intra_op_num_threads": threads,
        }
    )
    said = engine(Image.open(io.BytesIO(picture)).convert("RGB"))
    if said.boxes is None:
        return []
    boxes = []
    for (a, b, _, d), text, score in zip(said.boxes, said.txts, said.scores, strict=True):
        if score >= SURE:
            boxes.append(
                Box(*map(float, (a[0], b[0], a[1], b[1], d[1] - a[1])), text.strip(), float(score))
            )
    return boxes


def step_back() -> None:
    """The service matters more: it goes first, and this is what to stop if memory runs out."""
    os.setpriority(os.PRIO_PROCESS, 0, max(10, os.getpriority(os.PRIO_PROCESS, 0)))
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")


def main() -> None:
    if sys.argv[1:] == ["fetch"]:
        fetch()
        return
    step_back()
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    given = sys.stdin.buffer.read()
    if sys.argv[1] == "shrink":
        sys.stdout.buffer.write(shrink(given, int(sys.argv[2])))
        return
    print(json.dumps([astuple(box) for box in _read(given)]))


if __name__ == "__main__":
    main()
