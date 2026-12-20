"""Print a Mini App link for a browser, signed like Telegram would sign it.

For the local stand: uses TG_BOT_TOKEN and TG_OWNER_ID of the *development*
bot from the environment (``uv run --env-file .env.dev python dev/app_link.py``).
Whoever holds a bot's token can sign such links anyway; this only saves
opening Telegram while working on the page.
"""

from __future__ import annotations

import json
import os
import sys
import time
from urllib.parse import quote, urlencode

from kalyta.webapp.auth import sign


def main() -> int:
    token, owner = os.environ.get("TG_BOT_TOKEN", ""), os.environ.get("TG_OWNER_ID", "")
    if not token or not owner:
        print("TG_BOT_TOKEN and TG_OWNER_ID of the dev bot are needed (.env.dev)", file=sys.stderr)
        return 1
    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "AAdevlink",
        "user": json.dumps({"id": int(owner), "first_name": "Dev"}),
    }
    init_data = urlencode({**fields, "hash": sign(fields, token)})
    port = os.environ.get("KALYTA_PORT", "8480")
    print(f"http://127.0.0.1:{port}/app/#tgWebAppData={quote(init_data, safe='')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
