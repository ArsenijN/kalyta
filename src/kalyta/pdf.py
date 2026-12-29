"""A receipt sent as a PDF: its own text, and its pages as pictures for the QR code.

Poppler's programs do it (``apt install poppler-utils``), apart from the service like
Tesseract: a strange file cannot take it down. Blocking; called in a thread.
"""

from __future__ import annotations

import shutil
import subprocess

from kalyta.ocr import LONG_SIDE, OcrError

TIMEOUT = 60.0
MAX_PAGES = 3  # a receipt is one long page; the code may be on the one after


def is_pdf(data: bytes) -> bool:
    return b"%PDF-" in data[:1024]


def available() -> bool:
    return all(shutil.which(program) for program in ("pdftotext", "pdftoppm"))


def text(data: bytes) -> str:
    """What is written in it, laid out as on the page; empty when it is only a scan."""
    printed = _poppler(data, "pdftotext", "-layout", "-enc", "UTF-8", "-l", str(MAX_PAGES))
    return printed.decode("utf-8", "replace")


def pages(data: bytes) -> list[bytes]:
    """The pages drawn as PNG, of the size a photo is read at whatever the paper is."""
    drawn: list[bytes] = []
    for number in range(1, MAX_PAGES + 1):
        only = ("-f", str(number), "-l", str(number))
        try:
            page = _poppler(data, "pdftoppm", "-png", "-gray", "-scale-to", str(LONG_SIDE), *only)
        except OcrError:
            if not drawn:
                raise
            break  # there are no more pages
        if not page:
            break
        drawn.append(page)
    return drawn


def _poppler(data: bytes, program: str, *options: str) -> bytes:
    output = ("-", "-") if program == "pdftotext" else ("-",)  # pdftoppm writes there itself
    try:
        done = subprocess.run(
            [program, *options, *output],
            input=data,
            capture_output=True,
            timeout=TIMEOUT,
            check=True,
        )
    except FileNotFoundError as exc:
        raise OcrError("poppler-utils is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise OcrError(f"{program} took too long") from exc
    except subprocess.CalledProcessError as exc:
        raise OcrError(f"{program} failed with code {exc.returncode}") from exc
    return done.stdout
