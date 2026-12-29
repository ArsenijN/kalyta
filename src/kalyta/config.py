"""Settings from environment variables (systemd EnvironmentFile or ``uv run --env-file``)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from kalyta.local_model import CONTEXT, LocalModel
from kalyta.mono import MonoClient
from kalyta.mono.client import BASE_URL, SharedRateLimiter

MIN_WEBHOOK_SECRET_LENGTH = 32


class ConfigError(ValueError):
    """A required setting is missing or invalid."""


@dataclass(frozen=True, slots=True)
class Settings:
    db_path: Path
    mono_token: str
    host: str
    port: int
    public_url: str
    webhook_secret: str
    tg_bot_token: str = ""
    tg_owner_id: int | None = None
    # monobank's API; another address only for a development stand-in (dev/fake_mono.py)
    mono_api: str = "https://api.monobank.ua"
    # LM Studio on the owner's computer; empty = no suggestions from a model
    lmstudio_url: str = ""
    lmstudio_model: str = ""
    lmstudio_api_key: str = ""
    lmstudio_context: int = CONTEXT  # 0: LM Studio loads the model its own way

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            return env.get(name, "").strip() or default

        port_text = get("KALYTA_PORT", "8480")
        try:
            port = int(port_text)
        except ValueError as exc:
            raise ConfigError(f"KALYTA_PORT must be a number, got {port_text!r}") from exc
        if not 0 < port < 65536:
            raise ConfigError(f"KALYTA_PORT out of range: {port}")

        owner_text = get("TG_OWNER_ID")
        if owner_text and not owner_text.lstrip("-").isdigit():
            raise ConfigError(f"TG_OWNER_ID must be a Telegram user id, got {owner_text!r}")

        context = get("LMSTUDIO_CONTEXT", str(CONTEXT))
        if not context.isdecimal() or 0 < int(context) < 2048:
            raise ConfigError(f"LMSTUDIO_CONTEXT must be 0 or at least 2048, got {context!r}")

        return cls(
            tg_bot_token=get("TG_BOT_TOKEN"),
            tg_owner_id=int(owner_text) if owner_text else None,
            db_path=Path(get("KALYTA_DB", "data/kalyta.db")),
            mono_token=get("MONO_TOKEN"),
            host=get("KALYTA_HOST", "127.0.0.1"),
            port=port,
            public_url=get("KALYTA_PUBLIC_URL").rstrip("/"),
            webhook_secret=get("KALYTA_WEBHOOK_SECRET"),
            mono_api=get("KALYTA_MONO_API", "https://api.monobank.ua").rstrip("/"),
            lmstudio_url=get("LMSTUDIO_URL").rstrip("/"),
            lmstudio_model=get("LMSTUDIO_MODEL"),
            lmstudio_api_key=get("LMSTUDIO_API_KEY"),
            lmstudio_context=int(context),
        )

    def local_model(self) -> LocalModel | None:
        if not self.lmstudio_url:
            return None
        return LocalModel(
            self.lmstudio_url, self.lmstudio_model, self.lmstudio_api_key, self.lmstudio_context
        )

    def mono_client(self) -> MonoClient:
        # The limit is monobank's; a stand-in for development does not need it.
        limiter = None
        if self.mono_api == BASE_URL:
            limiter = SharedRateLimiter(self.db_path.with_name("mono-rate"))
        return MonoClient(self.require_token(), base_url=self.mono_api, limiter=limiter)

    def require_token(self) -> str:
        if not self.mono_token:
            raise ConfigError("MONO_TOKEN is not set")
        return self.mono_token

    def require_webhook_secret(self) -> str:
        if len(self.webhook_secret) < MIN_WEBHOOK_SECRET_LENGTH:
            raise ConfigError(
                f"KALYTA_WEBHOOK_SECRET must be at least {MIN_WEBHOOK_SECRET_LENGTH} characters"
            )
        if not self.webhook_secret.replace("-", "").replace("_", "").isalnum():
            raise ConfigError("KALYTA_WEBHOOK_SECRET must be URL-safe (letters, digits, - and _)")
        return self.webhook_secret

    def app_url(self) -> str | None:
        """The Telegram Mini App; Telegram opens only https pages."""
        if not self.public_url.startswith("https://"):
            return None
        return f"{self.public_url}/app/"

    def webhook_url(self) -> str:
        if not self.public_url.startswith("https://"):
            raise ConfigError("KALYTA_PUBLIC_URL must be an https:// URL")
        return f"{self.public_url}/mono/{self.require_webhook_secret()}"
