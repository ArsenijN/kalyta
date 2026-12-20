# Розробка без справжніх даних

Усе тут працює на вигаданих даних і не торкається monobank чи робочого бота.

## Фейковий monobank

`fake_mono.py` — заміна персонального API monobank: картка, дві банки й історія за останні тижні (покупки у вигаданих магазинах, округлення на банку, перекази від вигаданих людей, зарплата). Нові операції — кнопками на `http://127.0.0.1:8481/dev`, вони доставляються на вебхук Калити, як справжні.

## Перевірка інтерфейсу застосунку

```sh
uv run --group ui playwright install chromium-headless-shell   # один раз
uv run --group ui python dev/ui_check.py
```

Скрипт сам піднімає фейковий monobank, налаштовує свіжу базу через CLI Калити, відкриває застосунок у браузері без вікна (екран телефона, світла й темна теми), проходить усі екрани й робить один розподіл. Скріншоти — у `dev/out/`; помилки браузера й невдалі запити виводяться і дають ненульовий код виходу.

## Повний стенд із ботом

1. Створити **окремого** бота в @BotFather (не робочого).
2. `cp dev/env.example .env.dev` і вписати токен цього бота та свій `TG_OWNER_ID`.
3. Фейковий monobank (доставляє операції прямо на локальний вебхук):
   ```sh
   uv run python dev/fake_mono.py --webhook http://127.0.0.1:8490/mono/dev-webhook-secret-0123456789abcdef
   ```
4. В іншому терміналі — база й сервіс:
   ```sh
   K="uv run --env-file .env.dev kalyta"
   $K migrate && $K accounts && $K setup --me "Тест"
   $K jar 2 --kind savings --emergency && $K jar 3 --kind target
   for n in 1 2 3; do $K import --account $n --since $(date -d '-40 days' +%F); done
   $K serve
   ```
5. Застосунок у звичайному браузері: `uv run --env-file .env.dev python dev/app_link.py` дає посилання. У самому Telegram кнопка застосунку потребує https-адреси, тож для dev-бота її немає.
