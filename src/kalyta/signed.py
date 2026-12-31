"""What was signed, out of a file with an electronic signature (CMS SignedData).

The tax service's site gives one next to the XML of some receipts, with the same XML inside.
The signature itself is not verified here: see docs/not-implemented.md.
"""

from __future__ import annotations

_SEQUENCE, _OID, _OCTETS, _INSIDE = 0x30, 0x06, 0x04, 0xA0
_SIGNED_DATA = bytes.fromhex("2a864886f70d010702")
_MAX_DEPTH = 3  # a seal over a signature is signed twice


def is_signed(data: bytes) -> bool:
    return data[:1] == b"\x30" and _SIGNED_DATA in data[:32]


def content(data: bytes) -> bytes | None:
    """What is under the signature; None when it is not there or the file is damaged."""
    try:
        for _ in range(_MAX_DEPTH):
            if not is_signed(data):
                return data
            data = _inside(data)
    except (ValueError, IndexError):
        pass
    return None


def _inside(data: bytes) -> bytes:
    kind, wrapped = _elements(_only(data, _SEQUENCE))[:2]
    if kind != (_OID, _SIGNED_DATA):
        raise ValueError("not signed data")
    # version, digest algorithms, what is signed, certificates, signatures
    what = _elements(_only(_expect(wrapped, _INSIDE), _SEQUENCE))[2]
    parts = _elements(_expect(what, _SEQUENCE))
    if len(parts) < 2:
        raise ValueError("only a signature")
    return _only(_expect(parts[1], _INSIDE), _OCTETS)


def _only(data: bytes, tag: int) -> bytes:
    return _expect(_elements(data)[0], tag)


def _expect(element: tuple[int, bytes], tag: int) -> bytes:
    if element[0] != tag:
        raise ValueError("an unexpected element")
    return element[1]


def _elements(data: bytes) -> list[tuple[int, bytes]]:
    """(tag, value) of the DER elements that follow one another."""
    found = []
    at = 0
    while at < len(data):
        tag, size = data[at], data[at + 1]
        at += 2
        if size >= 0x80:
            digits = size - 0x80
            if not 1 <= digits <= 4:
                raise ValueError("an unsupported length")
            size = int.from_bytes(data[at : at + digits])
            at += digits
        if at + size > len(data):
            raise ValueError("cut short")
        found.append((tag, data[at : at + size]))
        at += size
    return found
