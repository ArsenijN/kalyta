# Розгортання на власному сервері

Схема: Debian/Ubuntu з systemd, Python ≥ 3.12, наявний HTTPS reverse proxy (nginx, Caddy або власний), який може переспрямувати піддомен на локальний порт.

## Що де лежить

| Шлях | Що | Власник |
|---|---|---|
| `/srv/kalyta/app` | реліз: wheel, залежності, скрипти | root, лише читання |
| `/srv/kalyta/venv` | Python virtualenv | root |
| `/srv/kalyta/data` | база SQLite і локальні знімки | `kalyta`, 750 |
| `/etc/kalyta.env` | налаштування й секрети | root:kalyta, 640 |

Сервіс працює від системного користувача `kalyta` з обмеженнями systemd (`ProtectSystem=strict`, `ProtectHome`, писати можна лише в `data/`).

- `kalyta.service` слухає `127.0.0.1:8480` і приймає вебхук monobank.
- `kalyta-reconcile.timer` раз на добу звіряє виписку за останні 3 дні (і довше, якщо сервер був вимкнений), щоб не губити операції, якщо вебхук не дійшов.
- `kalyta-backup.timer` щоночі робить знімок бази на «холодне» сховище, якщо задано `KALYTA_BACKUP_DIR`.

## Перше встановлення

На локальній машині (потрібні `uv`, `rsync`, `ssh`):

```sh
cp deploy/deploy.env.sample deploy/deploy.env   # SSH-доступ до сервера; файл не комітиться
./deploy/deploy.sh                              # тести → збірка → копіювання → sudo install.sh
```

Сервер нічого не збирає і не підбирає версій: він отримує wheel та список залежностей із хешами з `uv.lock`.

Далі на сервері:

1. Вписати `MONO_TOKEN` у `/etc/kalyta.env` (`sudo -e /etc/kalyta.env`). Секрет вебхука `install.sh` згенерував сам.
2. Зв'язати рахунки та імпортувати історію:
   ```sh
   sudo kalyta-admin accounts
   sudo kalyta-admin import --account 1 --since 2025-01-01
   ```
3. Налаштувати reverse proxy: піддомен (наприклад, `kalyta.example.com`) → `http://127.0.0.1:8480`. Для nginx:
   ```nginx
   location / { proxy_pass http://127.0.0.1:8480; client_max_body_size 64k; }
   ```
   Для сервера з таблицею host-proxy у JSON — запис на кшталт:
   ```json
   "kalyta.example.com": { "target": "http://127.0.0.1:8480", "enabled": true, "timeout": 30 }
   ```
4. Вписати `KALYTA_PUBLIC_URL=https://kalyta.example.com`, перезапустити й зареєструвати вебхук:
   ```sh
   sudo systemctl restart kalyta
   sudo kalyta-admin webhook set
   sudo kalyta-admin webhook status
   ```

URL вебхука має вигляд `https://<хост>/mono/<секрет>`. Персональний API monobank не підписує запити, тож секрет у шляху — єдиний захист. Тому сервіс не пише access log, а CLI показує лише перші символи секрету.

## Telegram-бот

1. Створити бота в @BotFather і вписати токен у `/etc/kalyta.env`: `TG_BOT_TOKEN=…`.
2. `TG_OWNER_ID` залишити порожнім, перезапустити (`sudo systemctl restart kalyta`), написати боту будь-що й узяти свій id з `journalctl -u kalyta -n 20`. Вписати `TG_OWNER_ID=…` і перезапустити ще раз.
3. Налаштувати власника й фонди:
   ```sh
   sudo kalyta-admin setup --me "Ім'я"
   sudo kalyta-admin jar <id банки> --kind savings      # див. sudo kalyta-admin jar --help
   ```

Бот відповідає лише власнику. Повідомлення від інших ігноруються (у журнал пишеться тільки їхній id). Якщо Telegram недоступний, бот чекає й пробує знову; якщо токен відхилено, вимикається лише бот, а вебхук monobank працює далі.

Історія, яка вже була в базі на момент увімкнення бота, не оголошується: нерозподілене видно в `/todo`.

`/todo` і застосунок нагадують лише про нерозподілене за останні 31 день. Старішу історію можна імпортувати будь-коли: бот не надсилає про неї повідомлень, а нерозподілене з неї рахується в балансі домашнього фонду рахунку («Особисті» для картки). Вибірково розподілити старе — у застосунку: «Операції» → «Нерозподілені» → місяць. Змінити: `sudo kalyta-admin todo-days 90` (0 — без обмеження).

Завантажити старішу історію можна й без сервера: «Огляд» → «Імпортувати старіші платежі» в застосунку або `/import 2026-01-01` у боті (`/import stop` — зупинити). Сервіс робить це у фоні, від новіших місяців до старіших, по одному запиту на хвилину; після перезапуску продовжує з того ж місця, а наприкінці бот пише підсумок. Нічна звірка й команди `kalyta-admin` стають у ту саму чергу запитів (файл `mono-rate` поруч із базою).

Команди: `/app` — міні-застосунок, `/todo` — нерозподілене, `/funds` — баланси фондів, `/month` — витрати й доходи за категоріями, `/find` — пошук, `/debts [ім'я]` — розрахунки з людьми, `/owe` і `/owed` — борг без руху грошей (наприклад, річ у розстрочку), `/categories` — категорії, `/tithe` — відрахування, `/help` — синтаксис розподілу.

Щоденне нагадування про нерозподілене вмикається в боті: `/remind 20:30` (`/remind off` — вимкнути).

### Підказки від локальної моделі

Необов'язково. Якщо в `/etc/kalyta.env` задати `LMSTUDIO_URL` (LM Studio на вашому комп'ютері, сервер увімкнено й доступний у локальній мережі) та `LMSTUDIO_MODEL` (назва моделі зі списку LM Studio, тоді вона завантажиться сама), в нерозподіленому платежі з'явиться кнопка «🤖 Підказати». Модель бачить опис, коментар і ваші попередні рішення та вибирає лише з наявних фондів і категорій. Вона тільки пропонує: без вашого підтвердження нічого не записується. Дані йдуть на вказану адресу звичайним HTTP, тож це має бути ваш комп'ютер у вашій мережі.

### Міні-застосунок

Якщо задано `KALYTA_PUBLIC_URL` (https), бот сам ставить власнику кнопку меню «Калита» і команду `/app`: застосунок відкривається всередині Telegram за адресою `KALYTA_PUBLIC_URL/app/`. У BotFather нічого налаштовувати не треба. Reverse proxy має пропускати шляхи `/app/` і `/api/` разом із заголовком `Authorization` (звичайне проксування всього домену це робить).

У застосунку — розподіл нерозподіленого (по одній, одразу до наступної), баланси фондів, розрахунки з людьми та їхня історія, пошук і звіт за місяць. Розподіл там той самий, що й у боті, і повідомлення бота про операцію оновлюються.

Безпека: кожен запит до `/api/` несе підписані Telegram дані запуску (initData); сервер перевіряє підпис токеном бота, що це `TG_OWNER_ID` і що даним не більше доби. Сторінка не завантажує нічого стороннього (навіть SDK Telegram), CSP це забороняє.

Категорії ставляться самі (за MCC магазину та вашими попередніми рішеннями); змінити — хештегом у відповіді. Список і перейменування на сервері: `sudo kalyta-admin categories`.

Відрахування з доходу (десятина, благодійність тощо) за замовчуванням вимкнене:

```sh
sudo kalyta-admin deduction on --name Десятина --percent 10 --period week --since 2026-12-01
sudo kalyta-admin categories Кешбек --counted   # які доходи враховуються
sudo systemctl restart kalyta                    # щоб /tithe з'явилась у меню
```

Або в застосунку: «Огляд» → «Відрахування з доходу»; там само вибирають, які категорії доходів враховуються, і видно, скільки набігло після останньої сплати, за поточний і за попередній період. Період (день, тиждень, місяць, квартал, рік) — те, як часто ви сплачуєте; типово місяць.

## Бекап на холодне сховище (SMB)

Жива база ніколи не лежить на мережевій шарі: блокування SQLite через SMB псує дані. На шару йдуть лише щонічні знімки.

1. Створити шару на NAS або ПК (наприклад, `KalytaCold`).
2. Файл із логіном і паролем, доступний лише root:
   ```sh
   sudo install -m 600 /dev/null /etc/kalyta-cifs-credentials
   sudo -e /etc/kalyta-cifs-credentials     # username=...  password=...  (по рядку)
   ```
   Якщо для інших шар уже є такий файл із тим самим обліковим записом SMB, його можна скопіювати: `sudo install -m 600 /etc/<інша>-cifs-credentials /etc/kalyta-cifs-credentials`.
3. Рядок у `/etc/fstab`: шара монтується автоматично при першому зверненні і не блокує завантаження, якщо NAS вимкнений:
   ```
   //192.0.2.10/KalytaCold  /mnt/kalyta-cold  cifs  credentials=/etc/kalyta-cifs-credentials,uid=0,gid=0,file_mode=0600,dir_mode=0700,vers=3.0,_netdev,x-systemd.automount,nofail  0  0
   ```
   ```sh
   sudo mkdir -p /mnt/kalyta-cold && sudo systemctl daemon-reload
   # daemon-reload only generates the automount unit; start it now (after a reboot it starts by itself)
   sudo systemctl start "$(systemd-escape --path /mnt/kalyta-cold).automount"
   sudo ls /mnt/kalyta-cold && findmnt /mnt/kalyta-cold   # має показати cifs
   ```
4. У `/etc/kalyta.env`: `KALYTA_BACKUP_DIR=/mnt/kalyta-cold`. Перевірити вручну: `sudo systemctl start kalyta-backup && journalctl -u kalyta-backup -n 5`.

Якщо шара не змонтована, бекап відмовиться писати в порожню точку монтування на локальному диску й завершиться з помилкою (видно в `systemctl list-timers` / журналі).

## Оновлення

```sh
./deploy/deploy.sh
```

`install.sh` ідемпотентний: оновлює код і залежності, застосовує міграції БД, перезапускає сервіс. `/etc/kalyta.env` і `data/` не чіпає.

## Діагностика

```sh
systemctl status kalyta
journalctl -u kalyta -n 50
systemctl list-timers 'kalyta-*'
journalctl -u kalyta-reconcile -n 20
sudo kalyta-admin webhook status
```

Якщо monobank тричі поспіль не отримав відповіді 200, він мовчки вимикає вебхук. Нічна звірка підбирає пропущені операції й реєструє вебхук знову (у журналі `kalyta-reconcile` — попередження). Не чекаючи ночі: `sudo kalyta-admin webhook set`, потім `sudo kalyta-admin reconcile`.
