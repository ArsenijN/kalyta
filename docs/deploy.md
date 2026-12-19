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

Якщо monobank тричі поспіль не отримав відповіді 200, він вимикає вебхук. Звірка за таймером підбере пропущені операції, а `webhook status` покаже, що вебхук треба зареєструвати знову.
