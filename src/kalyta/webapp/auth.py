"""Who is calling the Mini App API: Telegram's signed launch data (initData).

Telegram signs the launch parameters it hands to a Mini App with a key derived
from the bot token (https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app):

    secret = HMAC_SHA256(key="WebAppData", msg=bot_token)
    hash   = hex(HMAC_SHA256(key=secret, msg=data_check_string))

where data_check_string is every field except ``hash``, as ``key=value``,
sorted by key and joined with newlines. Only someone holding the bot token
can produce a valid hash, so a valid one for the owner's user id proves the
request comes from the owner's Telegram client.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from urllib.parse import parse_qsl

# Launch data older than this is refused: a leaked copy stops working, and the
# app simply has to be reopened once a day.
MAX_AGE = 24 * 3600


class AuthError(Exception):
    """The launch data is missing, forged, stale or not the owner's."""


def _secret(bot_token: str) -> bytes:
    return hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()


def sign(fields: dict[str, str], bot_token: str) -> str:
    """The hash Telegram would put next to ``fields`` (used by tests)."""
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    return hmac.new(_secret(bot_token), check.encode(), hashlib.sha256).hexdigest()


def verify_init_data(init_data: str, bot_token: str, owner_id: int, *, now: int) -> int:
    """Check the signed launch data; returns the user id, which is the owner's."""
    if not init_data or not bot_token:
        raise AuthError("no launch data")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise AuthError("malformed launch data") from None
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise AuthError("duplicate fields")
    given = fields.pop("hash", "")
    if not hmac.compare_digest(given, sign(fields, bot_token)):
        raise AuthError("bad signature")
    try:
        auth_date = int(fields["auth_date"])
        user_id = int(json.loads(fields["user"])["id"])
    except (KeyError, ValueError, TypeError):
        raise AuthError("incomplete launch data") from None
    if not -60 <= now - auth_date <= MAX_AGE:
        raise AuthError("launch data expired")
    if user_id != owner_id:
        raise AuthError("not the owner")
    return user_id
