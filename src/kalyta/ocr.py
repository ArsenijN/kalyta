"""A photo of a receipt to text: the QR code, if it can be read, PaddleOCR and Tesseract.

Everything runs on this machine. Blocking; the service calls it in a thread.
Either recognizer is enough; with both, Tesseract is for what the first got wrong.
Tesseract is the system's program (``apt install tesseract-ocr tesseract-ocr-ukr``):
a crash or a hang of it on a strange picture does not touch the service.
"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import subprocess
import sys
import warnings
from collections.abc import Iterator, Sequence

import pillow_heif
import zxingcpp
from PIL import Image, ImageChops, ImageFilter, ImageOps

from kalyta import paddle, pile

log = logging.getLogger(__name__)
pillow_heif.register_heif_opener()  # what iPhones take photos in

LANGUAGES = "ukr+eng"
TIMEOUT = 180.0  # an old server takes many times what a laptop does
MAX_PIXELS = 40_000_000  # more is made smaller in a process of its own
HUGE_PIXELS = 200_000_000  # A4 at 1200 dpi is 140
FORMATS = ("JPEG", "PNG", "WEBP", "AVIF", "HEIF", "QOI")
SCAN_SIDE = 5200  # kept of a scan: there may be several receipts on it
LONG_SIDE = 2600  # of one receipt; more only takes time
FIND_AT = 1500  # the long side when looking for where the text is
# Width of the receipt and Tesseract's page mode. What one way gets wrong another
# often gets right, so the next one is tried only if the sums do not add up.
WAYS = ((700, "4"), (1400, "6"), (1100, "4"), (1700, "6"))


class OcrError(RuntimeError):
    """The photo cannot be read; the message is for the log."""


class TooLargeError(OcrError):
    """There is not enough memory for a picture of this size."""


def available() -> bool:
    """PaddleOCR or Tesseract with the languages needed is installed."""
    global _found
    # One installed later is noticed without a restart.
    _found = _found or paddle.available() or _look()
    return _found


_found = False


def _look() -> bool:
    if shutil.which("tesseract") is None:
        return False
    listed = subprocess.run(
        ["tesseract", "--list-langs"], capture_output=True, text=True, timeout=30, check=False
    )
    return set(LANGUAGES.split("+")) <= set((listed.stdout + listed.stderr).split())


def open_photo(photo: bytes) -> Image.Image:
    """Upright and grey, no larger than useful."""
    try:
        # The size is checked below, before anything is decoded.
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        image = Image.open(io.BytesIO(photo), formats=FORMATS)
        image.draft("L", (SCAN_SIDE, SCAN_SIDE))  # a JPEG can be opened smaller at once
        pixels = image.width * image.height
        if pixels > HUGE_PIXELS:
            raise TooLargeError("the photo is too large")
        if pixels > MAX_PIXELS:
            try:
                image = Image.open(io.BytesIO(_program(photo, "shrink", str(SCAN_SIDE))))
            except OcrError as exc:
                raise TooLargeError(f"the photo is too large: {exc}") from exc
        grey = ImageOps.grayscale(ImageOps.exif_transpose(image))
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise OcrError(f"not a photo: {type(exc).__name__}") from exc
    return _fit(grey, SCAN_SIDE)


def _fit(image: Image.Image, side: int) -> Image.Image:
    if max(image.size) <= side:
        return image
    smaller = image.copy()
    smaller.thumbnail((side, side), Image.Resampling.LANCZOS)
    return smaller


def look(image: Image.Image) -> tuple[Image.Image, list[paddle.Box]]:
    """The picture turned upright and the lines on it; none without PaddleOCR."""
    if not paddle.available():
        return image, []
    try:
        boxes = _lines(image)
        if not boxes or not pile.sideways(boxes):
            return image, boxes
        turned = [image.transpose(way) for way in (Image.Transpose.ROTATE_90, _BACK)]
        return max(((t, _lines(t)) for t in turned), key=lambda found: _sure(found[1]))
    except OcrError as exc:
        log.warning("reading with tesseract if there is one: %s", exc)
        return image, []


_BACK = Image.Transpose.ROTATE_270


def _sure(boxes: Sequence[paddle.Box]) -> float:
    return sum(len(b.text) * (b.score - 0.5) for b in boxes)


def cut_out(image: Image.Image, part: pile.Part) -> Image.Image:
    """One receipt off the scan; its lines were found on the picture ``look`` was given."""
    scale = max(image.size) / min(max(image.size), LONG_SIDE)
    left, top, right, bottom = part.area
    edge = 30
    return image.crop(
        (
            max(0, round((left - edge) * scale)),
            max(0, round((top - edge) * scale)),
            min(image.width, round((right + edge) * scale)),
            min(image.height, round((bottom + edge) * scale)),
        )
    )


def qr_codes(image: Image.Image) -> list[str]:
    """Texts of the QR codes found, at a few sizes: a crumpled code is not read at every one."""
    found: list[str] = []
    image = _fit(image, LONG_SIDE)
    for scale in (1.0, 0.5, 1.5):
        size = (round(image.width * scale), round(image.height * scale))
        at_scale = image if scale == 1.0 else image.resize(size, Image.Resampling.LANCZOS)
        found += [code.text for code in zxingcpp.read_barcodes(at_scale) if code.text]
        if found:
            break
    return found


def texts(image: Image.Image) -> Iterator[str]:
    """The receipt's text by Tesseract, in another way each time one more is asked for."""
    if not _look():
        return
    image = _fit(image, LONG_SIDE)
    receipt = image.crop(_text_area(image))
    for width, mode in WAYS:
        scale = width / receipt.width
        size = (round(receipt.width * scale), round(receipt.height * scale))
        yield _tesseract(
            _even(receipt.resize(size, Image.Resampling.LANCZOS)),
            *("--psm", mode, "-c", "preserve_interword_spaces=1"),
        )


def _even(image: Image.Image) -> Image.Image:
    """Shadows and the background taken out: what is left is ink on white."""
    background = image.filter(ImageFilter.GaussianBlur(40))
    return ImageOps.autocontrast(ImageChops.subtract(image, background, offset=200), cutoff=1)


def _text_area(image: Image.Image) -> tuple[int, int, int, int]:
    """Where the words are: a receipt is a narrow strip somewhere in the photo."""
    whole = (0, 0, image.width, image.height)
    scale = min(FIND_AT / max(image.size), 1.0)
    small = image.resize((round(image.width * scale), round(image.height * scale)))
    boxes = []
    for line in _tesseract(_even(small), "--psm", "11", "tsv").splitlines()[1:]:
        cells = line.split("\t")
        if len(cells) != 12 or float(cells[10]) < 75 or sum(map(str.isalnum, cells[11])) < 3:
            continue
        left, top, width, height = map(int, cells[6:10])
        boxes.append((left, top, left + width, top + height))
    if len(boxes) < 5:
        return whole
    edge = 20
    lefts, tops, rights, bottoms = zip(*boxes, strict=True)
    return (
        max(0, round((min(lefts) - edge) / scale)),
        max(0, round((min(tops) - edge) / scale)),
        min(image.width, round((max(rights) + edge) / scale)),
        min(image.height, round((max(bottoms) + edge) / scale)),
    )


def _lines(image: Image.Image) -> list[paddle.Box]:
    data = io.BytesIO()
    _fit(image, LONG_SIDE).save(data, "PPM")
    return [paddle.Box(*box) for box in json.loads(_program(data.getvalue(), "read"))]


def _program(data: bytes, *arguments: str) -> bytes:
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-m", "kalyta.paddle", *arguments],
            input=data,
            capture_output=True,
            timeout=TIMEOUT,
            check=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise OcrError("paddle took too long") from exc
    except subprocess.CalledProcessError as exc:
        raise OcrError(f"paddle failed with code {exc.returncode}") from exc
    return done.stdout


def _tesseract(image: Image.Image, *options: str) -> str:
    data = io.BytesIO()
    image.save(data, "PPM")
    try:
        done = subprocess.run(
            ["tesseract", "-", "-", "-l", LANGUAGES, *options],
            input=data.getvalue(),
            capture_output=True,
            timeout=TIMEOUT,
            check=True,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},  # faster alone, and leaves a core free
        )
    except FileNotFoundError as exc:
        raise OcrError("tesseract is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise OcrError("tesseract took too long") from exc
    except subprocess.CalledProcessError as exc:
        raise OcrError(f"tesseract failed with code {exc.returncode}") from exc
    return done.stdout.decode("utf-8", "replace")
