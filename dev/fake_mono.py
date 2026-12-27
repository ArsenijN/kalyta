"""A stand-in for monobank's personal API, with made-up data, for development.

Serves the endpoints Kalyta uses (client-info, statement, webhook) over
generated history: a card, two jars, purchases at invented shops, round-ups
into a jar, transfers from and to invented people, a monthly salary. Nothing
here is or resembles real account data.

    uv run python dev/fake_mono.py --port 8481

and point Kalyta at it with ``KALYTA_MONO_API=http://127.0.0.1:8481`` and
``MONO_TOKEN=dev-token`` (see dev/README.md). New operations arrive like real
ones: open http://127.0.0.1:8481/dev for buttons, or POST /dev/op. They are
delivered to the registered webhook; monobank only registers https URLs, so
the stand-in takes ``--webhook`` (http://127.0.0.1:...) instead.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from aiohttp import web

log = logging.getLogger("fake_mono")

TOKEN = "dev-token"
UAH = 980

SHOPS = [
    ("Продуктовий «Колосок»", 5411, (4_000, 60_000)),
    ("Супермаркет «Нива»", 5411, (10_000, 150_000)),
    ("Кав'ярня «Зерно»", 5814, (4_500, 12_000)),
    ("Піцерія «Скибка»", 5812, (18_000, 60_000)),
    ("Аптека «Ромашка»", 5912, (5_000, 80_000)),
    ("АЗС «Вітрило»", 5541, (50_000, 150_000)),
    ("Міський транспорт", 4111, (800, 1_600)),
    ("Книгарня «Сторінка»", 5942, (15_000, 50_000)),
    ("Електроніка «Вольт»", 5732, (40_000, 400_000)),
    ("Мобільний зв'язок", 4814, (15_000, 30_000)),
    ("Стрімінг «Кадр»", 4899, (9_900, 19_900)),
]
PEOPLE = ["Олена Коваль", "Тарас Мельник", "Ірина Бондар"]
EMPLOYER = "ТОВ «Приклад»"

Made = list[tuple["Account", dict[str, Any]]]


@dataclass
class Account:
    id: str
    jar: bool
    title: str
    balance: int
    items: list[dict[str, Any]] = field(default_factory=list)


class FakeMono:
    def __init__(
        self, *, seed: int | None = None, days: int = 45, token: str = TOKEN,
        webhook: str | None = None,
    ) -> None:  # fmt: skip
        self.rng = random.Random(seed)
        self.token = token
        self.webhook_override = webhook
        self.webhook_url: str | None = None
        self.next_id = 1
        self.card = Account("dev-card-1", False, "", 500_000)
        self.save = Account("dev-jar-save", True, "Відкладаю", 0)
        self.trip = Account("dev-jar-trip", True, "На подорож", 0)
        self.accounts = {a.id: a for a in (self.card, self.save, self.trip)}
        self._history(days)

    # --- data ---------------------------------------------------------------

    def _add(
        self, account: Account, at: int, amount: int, description: str, mcc: int, **extra: Any
    ) -> dict[str, Any]:
        account.balance += amount
        item = {
            "id": f"dev-op-{self.next_id}",
            "time": at,
            "description": description,
            "mcc": mcc,
            "originalMcc": mcc,
            "hold": False,
            "amount": amount,
            "operationAmount": amount,
            "currencyCode": UAH,
            "commissionRate": 0,
            "cashbackAmount": 0,
            "balance": account.balance,
            **extra,
        }
        self.next_id += 1
        account.items.append(item)
        return item

    def purchase(self, at: int, *, hold: bool = False) -> Made:
        name, mcc, (low, high) = self.rng.choice(SHOPS)
        amount = self.rng.randint(low, high) // 10 * 10 + self.rng.choice([0, 50, 99])
        made = [(self.card, self._add(self.card, at, -amount, name, mcc, hold=hold))]
        if not hold and self.rng.random() < 0.4:  # round up to 10 ₴ into a jar
            rest = -amount % 1_000 or 1_000
            made.append((self.card, self._add(self.card, at + 1, -rest, "Відкладаю", 4829)))
            made.append((self.save, self._add(self.save, at + 2, rest, "До 10₴", 4829)))
            part = round(amount / 100)  # and 1 % into the other one
            if part:
                made.append((self.card, self._add(self.card, at + 1, -part, "На подорож", 4829)))
                made.append((self.trip, self._add(self.trip, at + 2, part, "1%", 4829)))
        return made

    def transfer_in(self, at: int) -> Made:
        person = self.rng.choice(PEOPLE)
        amount = self.rng.choice([5_000, 12_000, 30_000, 50_000])
        comment = self.rng.choice([None, "на продукти", "борг", "дякую!"])
        extra = {"comment": comment} if comment else {}
        return [(self.card, self._add(self.card, at, amount, f"Від: {person}", 4829, **extra))]

    def transfer_out(self, at: int) -> Made:
        person = self.rng.choice(PEOPLE)
        amount = self.rng.choice([10_000, 20_000, 35_000])
        return [(self.card, self._add(self.card, at, -amount, person, 4829))]

    def to_jar(self, at: int) -> Made:
        amount = self.rng.choice([20_000, 50_000, 100_000])
        return [
            (self.card, self._add(self.card, at, -amount, "На подорож", 4829)),
            (self.trip, self._add(self.trip, at + 1, amount, "Поповнення", 4829)),
        ]

    def salary(self, at: int) -> Made:
        return [(self.card, self._add(self.card, at, 2_500_000, EMPLOYER, 4829))]

    def _history(self, days: int) -> None:
        start = int(time.time()) - days * 86_400
        for day in range(days):
            base = start + day * 86_400
            if day % 30 == 3:
                self.salary(base + 10 * 3600)
            for _ in range(self.rng.randint(1, 4)):
                self.purchase(base + self.rng.randint(8 * 3600, 22 * 3600))
            roll = self.rng.random()
            if roll < 0.12:
                self.transfer_in(base + self.rng.randint(9 * 3600, 21 * 3600))
            elif roll < 0.2:
                self.transfer_out(base + self.rng.randint(9 * 3600, 21 * 3600))
            elif roll < 0.25:
                self.to_jar(base + 20 * 3600)
        # Operations were made out of order: put each account's in time order and
        # recount the balances after each, as the bank reports them.
        for account in self.accounts.values():
            account.items.sort(key=lambda i: (i["time"], i["id"]))
            running = account.balance - sum(i["amount"] for i in account.items)
            for i in account.items:
                running += i["amount"]
                i["balance"] = running

    # --- monobank's API -----------------------------------------------------

    def _check(self, request: web.Request) -> None:
        if request.headers.get("X-Token") != self.token:
            raise web.HTTPForbidden(
                text=json.dumps({"errorDescription": "Unknown 'X-Token'"}),
                content_type="application/json",
            )

    async def client_info(self, request: web.Request) -> web.Response:
        self._check(request)
        card = {
            "id": self.card.id,
            "sendId": "dev-send",
            "balance": self.card.balance,
            "creditLimit": 0,
            "type": "black",
            "currencyCode": UAH,
            "cashbackType": "UAH",
            "maskedPan": ["000000******0000"],
            "iban": "UA" + "0" * 27,
        }
        jars = [
            {
                "id": jar.id,
                "sendId": f"jar-{jar.id}",
                "title": jar.title,
                "description": "",
                "currencyCode": UAH,
                "balance": jar.balance,
                "goal": 2_000_000,
            }
            for jar in (self.save, self.trip)
        ]
        return web.json_response(
            {
                "clientId": "devClient",
                "name": "Тестовий Користувач",
                "webHookUrl": self.webhook_url or "",
                "permissions": "psfj",
                "accounts": [card],
                "jars": jars,
            }
        )

    async def statement(self, request: web.Request) -> web.Response:
        self._check(request)
        account = self.accounts.get(request.match_info["account"])
        if account is None:
            raise web.HTTPBadRequest(text=json.dumps({"errorDescription": "Unknown account"}))
        start, end = int(request.match_info["from"]), int(request.match_info["to"])
        items = [i for i in account.items if start <= i["time"] <= end]
        return web.json_response(sorted(items, key=lambda i: -i["time"])[:500])

    async def set_webhook(self, request: web.Request) -> web.Response:
        self._check(request)
        url = (await request.json()).get("webHookUrl", "")
        target = self.webhook_override or url
        async with httpx.AsyncClient(timeout=5) as http:
            if (await http.get(target)).status_code != 200:  # monobank checks it first
                raise web.HTTPBadRequest(text=json.dumps({"errorDescription": "bad webhook"}))
        self.webhook_url = url
        return web.json_response({"status": "ok"})

    # --- for development ------------------------------------------------------

    async def new_operation(self, request: web.Request) -> web.Response:
        """POST /dev/op?kind=purchase|hold|in|out|jar|salary: one more operation, now."""
        now = int(time.time())
        makers: dict[str, Callable[[], Made]] = {
            "purchase": lambda: self.purchase(now),
            "hold": lambda: self.purchase(now, hold=True),
            "in": lambda: self.transfer_in(now),
            "out": lambda: self.transfer_out(now),
            "jar": lambda: self.to_jar(now),
            "salary": lambda: self.salary(now),
        }
        kind = request.query.get("kind", "purchase")
        if kind not in makers:
            raise web.HTTPBadRequest(text=f"kind: one of {', '.join(makers)}")
        made = makers[kind]()
        delivered = [await self._deliver(account, item) for account, item in made]
        return web.json_response({"made": [i for _, i in made], "delivered": delivered})

    async def cancel_hold(self, _: web.Request) -> web.Response:
        """POST /dev/cancel: the newest hold disappears, as when a shop cancels it."""
        holds = [i for i in self.card.items if i["hold"]]
        if not holds:
            raise web.HTTPBadRequest(text="no holds")
        self.card.items.remove(holds[-1])
        self.card.balance -= holds[-1]["amount"]
        return web.json_response({"cancelled": holds[-1]["id"]})

    async def _deliver(self, account: Account, item: dict[str, Any]) -> bool:
        target = self.webhook_override or self.webhook_url
        if not target:
            return False
        event = {"type": "StatementItem", "data": {"account": account.id, "statementItem": item}}
        try:
            async with httpx.AsyncClient(timeout=5) as http:
                return (await http.post(target, json=event)).status_code == 200
        except httpx.HTTPError as exc:
            log.warning("webhook delivery failed: %s", exc)
            return False

    async def page(self, _: web.Request) -> web.Response:
        kinds = [
            ("purchase", "Покупка"),
            ("hold", "Покупка (hold)"),
            ("in", "Переказ від людини"),
            ("out", "Переказ людині"),
            ("jar", "На банку"),
            ("salary", "Зарплата"),
        ]
        buttons = "".join(f"<button data-kind='{k}'>{label}</button>" for k, label in kinds)
        return web.Response(content_type="text/html", text=PAGE.replace("{buttons}", buttons))

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/personal/client-info", self.client_info)
        app.router.add_get("/personal/statement/{account}/{from}/{to}", self.statement)
        app.router.add_post("/personal/webhook", self.set_webhook)
        app.router.add_get("/dev", self.page)
        app.router.add_post("/dev/op", self.new_operation)
        app.router.add_post("/dev/cancel", self.cancel_hold)
        return app


PAGE = """<!doctype html><meta charset="utf-8"><title>Фейковий monobank</title>
<style>body{font:16px sans-serif;margin:24px}button{margin:4px;padding:10px 14px}</style>
<h1>Фейковий monobank</h1>
<p>Нова операція — зараз, з доставкою на вебхук Калити.</p>
{buttons}<button data-cancel>Скасувати останній hold</button>
<pre id="out"></pre>
<script>
document.addEventListener('click', async (e) => {
  const b = e.target.closest('button');
  if (!b) return;
  const url = b.dataset.cancel !== undefined ? '/dev/cancel' : '/dev/op?kind=' + b.dataset.kind;
  const r = await fetch(url, {method: 'POST'});
  document.getElementById('out').textContent = await r.text();
});
</script>"""


def main() -> None:
    parser = argparse.ArgumentParser(description="A stand-in for monobank's personal API")
    parser.add_argument("--port", type=int, default=8481)
    parser.add_argument("--days", type=int, default=45, help="how much history to generate")
    parser.add_argument("--seed", type=int, help="the same seed gives the same history")
    parser.add_argument("--token", default=TOKEN)
    parser.add_argument("--webhook", help="deliver here instead of the registered URL")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    fake = FakeMono(seed=args.seed, days=args.days, token=args.token, webhook=args.webhook)
    print(f"fake monobank on http://127.0.0.1:{args.port}  (buttons: /dev)", flush=True)
    web.run_app(fake.app(), host="127.0.0.1", port=args.port, print=None)


if __name__ == "__main__":
    main()
