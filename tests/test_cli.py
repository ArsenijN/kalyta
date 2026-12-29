from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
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
    conn.execute("INSERT INTO person (name) VALUES ('Оксана')")
    conn.close()

    snap = tmp_path / "snaps" / "copy.db"
    assert cli.main(["backup", str(snap)]) == 0
    copy = sqlite3.connect(snap)
    assert copy.execute("SELECT name FROM person").fetchall() == [("Оксана",)]
    copy.close()
    with pytest.raises(SystemExit):  # never overwrite an existing snapshot
        cli.main(["backup", str(snap)])


def test_backup_does_not_migrate(env: Path, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):  # nor create an empty database to back up
        cli.main(["backup", str(tmp_path / "none.db")])
    assert not env.exists()
    conn = db.connect(env)
    db.migrate(conn, db.bundled_migrations()[:3])
    conn.close()
    assert cli.main(["backup", str(tmp_path / "old.db")]) == 0
    for path in (env, tmp_path / "old.db"):
        copy = sqlite3.connect(path)
        assert copy.execute("PRAGMA user_version").fetchone() == (3,)
        copy.close()


def test_snapshot_before_a_deploy(env: Path, tmp_path: Path) -> None:
    config, admin = tmp_path / "kalyta.env", tmp_path / "admin"
    config.write_text(f"KALYTA_DB='{env}'\n")
    admin.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m kalyta.cli "$@"\n')
    admin.chmod(0o755)
    script = Path(__file__).parents[1] / "deploy" / "backup.sh"
    vars_ = {**os.environ, "KALYTA_ENV_FILE": str(config), "KALYTA_ADMIN": str(admin)}

    def snapshot() -> int:
        return subprocess.run(["bash", str(script), "deploy"], env=vars_, check=False).returncode

    kept = env.parent / "backups"
    assert snapshot() == 0 and not kept.exists()  # the first install
    assert cli.main(["migrate"]) == 0
    kept.mkdir()
    for n in range(12):
        for kind in ("deploy", "kalyta"):
            old = kept / f"{kind}-2020-01-{n + 1:02}.db"
            old.touch()
            os.utime(old, (n, n))
    assert snapshot() == 0
    assert len(list(kept.glob("deploy-*.db"))) == 10
    assert not (kept / "deploy-2020-01-03.db").exists()
    assert len(list(kept.glob("kalyta-*.db"))) == 12  # the nightly ones are not touched
    admin.write_text("#!/bin/sh\nexit 1\n")
    assert snapshot() != 0  # and the upgrade does not begin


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
