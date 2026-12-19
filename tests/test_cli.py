from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kalyta import cli, db


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "live.db"
    monkeypatch.setenv("KALYTA_DB", str(path))
    monkeypatch.delenv("MONO_TOKEN", raising=False)
    return path


def test_migrate_and_backup(env: Path, tmp_path: Path) -> None:
    assert cli.main(["migrate"]) == 0
    conn = db.connect(env)
    conn.execute("INSERT INTO category (name) VALUES ('Транспорт')")
    conn.close()

    snap = tmp_path / "snaps" / "copy.db"
    assert cli.main(["backup", str(snap)]) == 0
    copy = sqlite3.connect(snap)
    assert copy.execute("SELECT name FROM category").fetchall() == [("Транспорт",)]
    copy.close()
    with pytest.raises(SystemExit):  # never overwrite an existing snapshot
        cli.main(["backup", str(snap)])


def test_missing_token_is_a_clean_error(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["reconcile"]) == 1
    assert "MONO_TOKEN" in capsys.readouterr().err


def test_mask_url_hides_secret() -> None:
    masked = cli._mask_url("https://kalyta.example.com/mono/abcdefghijklmnop")
    assert masked == "https://kalyta.example.com/mono/abcd…"
