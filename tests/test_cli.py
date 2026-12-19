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


def test_setup_jar_and_funds_commands(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from kalyta.mono.models import MonoAccount, MonoJar
    from kalyta.sync import link_accounts
    from tests.mono_fakes import account, jar

    cli.main(["migrate"])
    conn = db.connect(env)
    link_accounts(
        conn,
        [MonoAccount.from_json(account("card")), MonoJar.from_json(jar("j1", "Чорний день"))],
    )
    conn.close()

    with pytest.raises(SystemExit, match="setup"):
        cli.main(["jar", "2", "--kind", "savings"])  # the owner must be set up first
    assert cli.main(["setup", "--me", "Я"]) == 0
    assert cli.main(["jar", "2", "--kind", "savings", "--emergency"]) == 0
    with pytest.raises(SystemExit):
        cli.main(["jar", "2", "--kind", "savings"])  # already linked
    with pytest.raises(SystemExit):
        cli.main(["jar", "1", "--kind", "savings"])  # a card, not a jar
    capsys.readouterr()
    assert cli.main(["funds"]) == 0
    out = capsys.readouterr().out
    assert "Чорний день" in out
    assert "крайній випадок" in out
    assert "Особисті" in out
