from __future__ import annotations

from pathlib import Path

import pytest

from kalyta.config import ConfigError, Settings

SECRET = "s" * 40


def test_defaults_ignore_blank_values() -> None:
    s = Settings.from_env({"KALYTA_DB": "  ", "KALYTA_PORT": ""})
    assert s.db_path == Path("data/kalyta.db")
    assert (s.host, s.port) == ("127.0.0.1", 8480)
    with pytest.raises(ConfigError, match="MONO_TOKEN"):
        s.require_token()


@pytest.mark.parametrize("port", ["abc", "0", "70000"])
def test_bad_port(port: str) -> None:
    with pytest.raises(ConfigError, match="KALYTA_PORT"):
        Settings.from_env({"KALYTA_PORT": port})


def test_webhook_url() -> None:
    s = Settings.from_env(
        {"KALYTA_PUBLIC_URL": "https://kalyta.example.com/", "KALYTA_WEBHOOK_SECRET": SECRET}
    )
    assert s.webhook_url() == f"https://kalyta.example.com/mono/{SECRET}"


@pytest.mark.parametrize(
    ("url", "secret", "message"),
    [
        ("http://kalyta.example.com", SECRET, "https"),
        ("https://kalyta.example.com", "short", "at least"),
        ("https://kalyta.example.com", "a/b" + "c" * 40, "URL-safe"),
    ],
)
def test_webhook_url_validation(url: str, secret: str, message: str) -> None:
    s = Settings.from_env({"KALYTA_PUBLIC_URL": url, "KALYTA_WEBHOOK_SECRET": secret})
    with pytest.raises(ConfigError, match=message):
        s.webhook_url()
