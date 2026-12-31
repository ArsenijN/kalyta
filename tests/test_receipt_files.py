"""Files of receipts: kept, shown, thrown into the trash and taken back."""

from __future__ import annotations

import asyncio
import io
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from kalyta import reading, receipt_files, receipts
from kalyta.bot.app import BotContext, build_dispatcher, file_sender, receipt_read
from kalyta.ledger import LedgerError
from kalyta.receipt_files import KEEP, TIDY
from kalyta.webapp.api import WebApp, add_routes
from tests.bot_helpers import OWNER, T0, op
from tests.test_receipts import (
    CLASSIC,
    NOW,
    ChatBot,
    FileBot,
    file_update,
    needs_poppler,
    read_all,
    reader,
    signature,
    stored,
    text_pdf,
)
from tests.test_webapp import AUTH, TOKEN, get, post

__all__ = ["reader"]


def photo(colour: str = "white") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 60), colour).save(out, "JPEG")
    return out.getvalue()


@pytest.fixture
def kept(conn: sqlite3.Connection, w: dict[str, int], reader: list[str]) -> Path:
    receipt_files.choose(conn, KEEP, True)
    return receipt_files.folder(conn)


def add(conn: sqlite3.Connection, data: bytes, **where: Any) -> int:
    receipt = receipts.add_photo(conn, data, **where)
    read_all(conn)
    return receipt


def on_disk(folder: Path) -> list[str]:
    return sorted(p.suffix for p in folder.iterdir()) if folder.exists() else []


def save(conn: sqlite3.Connection, receipt: int, paid: int) -> None:
    receipts.save(conn, receipt, stored(conn, receipt).items, txn_id=paid)


def test_nothing_is_kept_unless_asked(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    receipt = add(conn, photo())
    assert receipt_files.of_receipt(conn, receipt) == []
    assert not receipt_files.folder(conn).exists()


def test_a_file_is_kept_once(conn: sqlite3.Connection, kept: Path) -> None:
    add(conn, photo())
    receipt = add(conn, photo())  # read anew: the first record is replaced
    (file,) = receipt_files.of_receipt(conn, receipt)
    assert file.kind == "jpg" and receipt_files.path(conn, file).read_bytes() == photo()
    assert on_disk(kept) == [".jpg"] and receipt_files.trash(conn) == []
    assert receipt_files.path(conn, file).stat().st_mode & 0o007 == 0


def test_a_file_joins_the_receipt_saved_before(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt = add(conn, photo())
    save(conn, receipt, paid)
    receipt_files.choose(conn, KEEP, True)
    add(conn, photo(), message_id=7)  # sent once more, now that files are kept
    assert len(receipt_files.of_receipt(conn, receipt)) == 1
    assert receipts.unsaved(conn) == []


def test_a_deleted_receipt_comes_back_whole(conn: sqlite3.Connection, kept: Path, w: Any) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt = add(conn, photo())
    save(conn, receipt, paid)
    items = stored(conn, receipt).items
    receipts.delete(conn, receipt)
    (file,) = receipt_files.trash(conn)
    assert file.was["total"] == 15050 and on_disk(kept) == [".jpg"]
    again, queued = receipts.restore(conn, file)
    found = stored(conn, again)
    assert not queued and (found.txn_id, found.status, found.items) == (paid, "saved", items)
    assert receipt_files.trash(conn) == [] and len(receipt_files.of_receipt(conn, again)) == 1


def test_the_payment_got_another_receipt_meanwhile(
    conn: sqlite3.Connection, kept: Path, w: Any
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050)
    receipt = add(conn, photo())
    save(conn, receipt, paid)
    receipts.delete(conn, receipt)
    save(conn, add(conn, photo("black")), paid)
    again, _ = receipts.restore(conn, receipt_files.trash(conn)[0])
    assert (stored(conn, again).txn_id, stored(conn, again).status) == (None, "read")


def test_the_file_alone_is_thrown_away(conn: sqlite3.Connection, kept: Path) -> None:
    receipt = add(conn, photo())
    receipts.throw_file(conn, receipt_files.of_receipt(conn, receipt)[0].id)
    assert stored(conn, receipt).items and receipt_files.of_receipt(conn, receipt) == []
    assert receipts.restore(conn, receipt_files.trash(conn)[0]) == (receipt, False)
    assert len(receipt_files.of_receipt(conn, receipt)) == 1


def test_a_scan_stays_while_any_receipt_needs_it(conn: sqlite3.Connection, kept: Path) -> None:
    first, second = add(conn, photo()), receipts.add_photo(conn, b"x")
    written = receipt_files.write(kept, photo())
    receipt_files.link(conn, written, [second])
    receipts.delete(conn, first)
    assert receipt_files.trash(conn) == []
    receipts.delete(conn, second)
    assert len(receipt_files.trash(conn)) == 1


def test_the_trash_is_emptied_in_time(conn: sqlite3.Connection, kept: Path) -> None:
    receipts.delete(conn, add(conn, photo()))
    (kept / "unknown.jpg").write_bytes(b"of another backup")
    thrown = receipt_files.trash(conn)[0].deleted_at
    assert thrown is not None
    receipt_files.sweep(conn, now=thrown + receipt_files.TRASH - 1)
    assert len(on_disk(kept)) == 2
    receipt_files.sweep(conn, now=thrown + receipt_files.TRASH)
    assert [p.name for p in kept.iterdir()] == ["unknown.jpg"]
    assert receipt_files.usage(conn) == (0, 0)


def test_a_file_nobody_needs_goes_to_the_trash_and_can_be_read(
    conn: sqlite3.Connection, kept: Path
) -> None:
    receipt = add(conn, photo())
    # As when the payment is deleted together with its receipt.
    conn.execute("DELETE FROM receipt WHERE id = ?", (receipt,))
    receipt_files.sweep(conn, now=NOW)
    again, queued = receipts.restore(conn, receipt_files.trash(conn)[0])
    assert queued and stored(conn, again).status == "queued"
    read_all(conn)
    assert stored(conn, again).items and len(receipt_files.of_receipt(conn, again)) == 1


def sent_ones(conn: sqlite3.Connection, sent_id: int) -> list[int]:
    """What disappears from the chat after this message is read."""
    bot = ChatBot()
    receipts.add_photo(conn, photo(), message_id=sent_id + 1, sent_id=sent_id)
    conn.execute("UPDATE receipt SET created_at = ?", (NOW,))
    read = asyncio.run(receipts.read_next(conn))
    assert read is not None
    asyncio.run(receipt_read(bot, BotContext(conn, OWNER), read))
    return bot.deleted


def test_the_chat_is_tidied_only_when_the_file_is_safe(
    conn: sqlite3.Connection, kept: Path, reader: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sent_ones(conn, 50) == []  # not asked for
    receipt_files.choose(conn, TIDY, True)
    assert sent_ones(conn, 60) == [51, 60]  # the bot's old message, the owner's new one

    def full(*_: Any) -> Any:
        raise OSError("no space left")

    with monkeypatch.context() as broken:
        broken.setattr(receipt_files, "write", full)
        assert 70 not in sent_ones(conn, 70)
    reader[:] = ["нічого"]
    assert 80 not in sent_ones(conn, 80)  # could not be read
    receipt_files.choose(conn, KEEP, False)
    assert not receipt_files.tidying(conn)


def test_a_signed_file_is_kept_as_it_came(conn: sqlite3.Connection, kept: Path) -> None:
    bot = FileBot()
    bot.file = signature(CLASSIC.encode("cp1251"))
    asyncio.run(build_dispatcher(BotContext(conn, OWNER)).feed_update(bot, file_update()))
    (receipt,) = receipts.unsaved(conn)
    (file,) = receipt_files.of_receipt(conn, receipt.id)
    assert file.kind == "p7s" and receipt_files.path(conn, file).read_bytes() == bot.file
    with pytest.raises(LedgerError):  # nothing to recognize
        receipts.read_again(conn, file, receipt.id)
    receipt_files.throw(conn, file.id, {})
    trashed = receipt_files.load(conn, file.id)
    assert trashed is not None
    _, queued = receipts.restore(conn, trashed)
    assert not queued


@pytest.mark.parametrize("tidy", [False, True])
def test_an_xml_is_kept_too(conn: sqlite3.Connection, kept: Path, tidy: bool) -> None:
    receipt_files.choose(conn, TIDY, tidy)
    bot = FileBot()
    bot.file = CLASSIC
    sent = file_update()
    assert sent.message is not None
    asyncio.run(build_dispatcher(BotContext(conn, OWNER)).feed_update(bot, sent))
    (receipt,) = receipts.unsaved(conn)
    (file,) = receipt_files.of_receipt(conn, receipt.id)
    assert file.kind == "xml" and on_disk(kept) == [".xml"]
    assert bot.deleted == ([sent.message.message_id] if tidy else [])


# --- in the app --------------------------------------------------------------


def with_app(conn: sqlite3.Connection, scenario: Any, **extra: Any) -> None:
    async def go() -> None:
        app = web.Application()
        # The launch data in AUTH is signed for the clock of these tests.
        add_routes(app, WebApp(conn, TOKEN, OWNER, clock=lambda: NOW, **extra))
        async with TestClient(TestServer(app)) as client:
            await scenario(client)

    asyncio.run(go())


def month_of_the_payment(conn: sqlite3.Connection) -> str:
    return str(conn.execute("SELECT strftime('%Y-%m', ?, 'unixepoch')", (T0,)).fetchone()[0])


def test_the_whole_way_in_the_app(
    conn: sqlite3.Connection, w: dict[str, int], reader: list[str]
) -> None:
    paid = op(conn, w["card"], "p", T0, -15050, description="Крамниця/7")
    sent: list[tuple[bytes, str]] = []

    async def send(path: Path, name: str) -> None:
        sent.append((path.read_bytes(), name))

    async def scenario(client: TestClient) -> None:
        assert (await get(client, "/api/receipts"))["files"]["keep"] is False
        await post(client, "/api/receipts/files", {"keep": "yes"}, 400)
        chosen = await post(client, "/api/receipts/files", {"keep": True})
        assert chosen["files"] == {"keep": True, "tidy": False, "count": 0, "size": 0, "trash": 0}

        receipts.add_photo(conn, photo())
        conn.execute("UPDATE receipt SET created_at = ?", (NOW,))
        await receipts.read_next(conn)
        receipt = receipts.unsaved(conn)[0].id
        save(conn, receipt, paid)
        (file,) = (await get(client, f"/api/receipts/{receipt}"))["receipt"]["files"]
        path = f"/api/files/{file['id']}"

        listed = await get(client, "/api/receipts/all?q=ліхтар&month=" + month_of_the_payment(conn))
        assert [(r["txn_id"], r["files"]) for r in listed["items"]] == [(paid, 1)]
        assert (await get(client, "/api/receipts/all?q=немає"))["items"] == []

        assert (await client.get(f"{path}/picture")).status == 401
        picture = await client.get(f"{path}/picture", headers=AUTH)
        assert (picture.content_type, await picture.read()) == ("image/jpeg", photo())
        await post(client, path, {"do": "send"})
        assert sent[0][0] == photo() and sent[0][1].endswith("Крамниця 7.jpg")
        await post(client, path, {"do": "read", "receipt": receipt + 1}, 400)
        await post(client, path, {"do": "purge"}, 400)  # not from the trash

        await post(client, f"/api/receipts/{receipt}", {"delete": True})
        (thrown,) = (await get(client, "/api/receipts/trash"))["items"]
        assert thrown["name"] == "Крамниця/7" and thrown["whole"] is True
        back = (await post(client, path, {"do": "restore"}))["receipt"]
        assert (await get(client, f"/api/txns/{paid}"))["receipt"]["id"] == back
        await post(client, path, {"do": "read", "receipt": back})
        assert stored(conn, back).status == "queued"

        await post(client, path, {"do": "delete"})
        assert (await post(client, "/api/receipts/trash", {"empty": True}))["items"] == []
        assert on_disk(receipt_files.folder(conn)) == []
        await get(client, path, 404)

    with_app(conn, scenario, send_file=send)


@needs_poppler
def test_pages_of_a_pdf_are_shown_as_a_picture() -> None:
    data, kind = reading.preview(text_pdf("Чек"), "pdf")
    assert kind == "image/jpeg" and Image.open(io.BytesIO(data)).height > 1000


def test_a_file_sent_to_the_chat(conn: sqlite3.Connection, tmp_path: Path) -> None:
    (tmp_path / "x.pdf").write_bytes(b"%PDF-")
    bot = ChatBot()
    asyncio.run(file_sender(bot, BotContext(conn, OWNER))(tmp_path / "x.pdf", "Чек.pdf"))
    assert bot.calls[0][0] == "SendDocument"


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (b"\x89PNG\r\n\x1a\n..", "png"),
        (b"RIFF....WEBP", "webp"),
        (b"\0\0\0 ftypavif", "avif"),
        (b"\0\0\0 ftypheic", "heic"),
        (b"%PDF-1.4", "pdf"),
        (b"\xef\xbb\xbf <?xml", "xml"),
        (signature(b"<RQ/>"), "p7s"),
        (signature(None), "p7s"),
        (b"..", "bin"),
    ],
)
def test_kinds_of_files(data: bytes, kind: str) -> None:
    assert receipt_files.kind_of(data) == kind


# --- the backup --------------------------------------------------------------


def test_files_are_mirrored_but_never_emptied(tmp_path: Path) -> None:
    """The part of the backup script about receipts, on two folders."""
    script = (Path(__file__).parents[1] / "deploy" / "backup.sh").read_text(encoding="utf-8")
    part = script[script.index("# Files of receipts") : script.index('echo "backup ok')]
    data, dest = tmp_path / "data", tmp_path / "cold"
    (data / "receipts").mkdir(parents=True)
    dest.mkdir()

    def mirror() -> list[str]:
        env = {**os.environ, "DATA": str(data), "DEST": str(dest)}
        subprocess.run(["bash", "-euo", "pipefail", "-c", part], env=env, check=True)
        there = dest / "receipts"
        return sorted(p.name for p in there.iterdir()) if there.exists() else []

    assert mirror() == []
    for name in ("a.jpg", "b.pdf", ".new-x"):
        (data / "receipts" / name).write_bytes(b"x")
    assert mirror() == ["a.jpg", "b.pdf"]
    (data / "receipts" / "a.jpg").unlink()
    assert mirror() == ["b.pdf"]
    (data / "receipts" / "b.pdf").unlink()
    assert mirror() == ["b.pdf"]  # a lost disk must not empty the copy
