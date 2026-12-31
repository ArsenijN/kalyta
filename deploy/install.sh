#!/usr/bin/env bash
# install.sh - install or upgrade Kalyta on the server. Runs as root, from the synced release:
#
#   sudo bash ~/kalyta-src/deploy/install.sh        (deploy.sh does this for you)
#
# Idempotent: re-run it for every upgrade. It never overwrites /etc/kalyta.env or anything in
# /srv/kalyta/data once they exist; the database is snapshotted before every upgrade.
#
# Layout:
#   /srv/kalyta/app     release files (root-owned, read-only for the service)
#   /srv/kalyta/venv    Python virtualenv
#   /srv/kalyta/data    database and local snapshots (owned by user "kalyta", 750)
#   /etc/kalyta.env     configuration and secrets (root:kalyta 640)
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX=/srv/kalyta
APP="$PREFIX/app"
VENV="$PREFIX/venv"
DATA="$PREFIX/data"
ENV_FILE=/etc/kalyta.env

[ "$(id -u)" -eq 0 ] || { echo "install.sh must run as root (sudo)"; exit 1; }
command -v rsync >/dev/null || { echo "rsync is required: apt install rsync"; exit 1; }
ls "$SRC"/dist/kalyta-*.whl >/dev/null 2>&1 || { echo "no wheel in $SRC/dist: run deploy.sh"; exit 1; }

# Before anything changes, by the version installed now. No snapshot, no upgrade.
if [ -f "$ENV_FILE" ] && [ -x /usr/local/sbin/kalyta-admin ] && [ -x "$VENV/bin/kalyta" ]; then
    echo "== database snapshot"
    bash "$SRC/deploy/backup.sh" deploy
fi

echo "== user and directories"
id kalyta &>/dev/null || useradd --system --home-dir "$PREFIX" --shell /usr/sbin/nologin kalyta
install -d -o root -g root -m 755 "$PREFIX" "$APP"
install -d -o kalyta -g kalyta -m 750 "$DATA"

echo "== release"
rsync -a --delete "$SRC/" "$APP/"

echo "== python environment"
if [ ! -x "$VENV/bin/python" ]; then
    python3 -m venv "$VENV" || { echo "python3 -m venv failed: apt install python3-venv"; exit 1; }
fi
"$VENV/bin/pip" install --quiet --upgrade pip
# dependencies exactly as locked (hash-checked), then the app itself without resolving anything
"$VENV/bin/pip" install --quiet --require-hashes -r "$APP/requirements.lock"
"$VENV/bin/pip" install --quiet --no-deps --force-reinstall "$APP"/dist/kalyta-*.whl
install -d -m 755 "$VENV/share"
if [ -f "$APP/BUILD" ]; then
    install -m 644 "$APP/BUILD" "$VENV/share/kalyta-build"
else
    rm -f "$VENV/share/kalyta-build"
fi
"$VENV/bin/kalyta" --version
"$VENV/bin/python" -m kalyta.paddle fetch \
    || echo "WARNING: no models to read receipts from photos; the next deploy will try again"

echo "== configuration"
if [ ! -f "$ENV_FILE" ]; then
    secret="$("$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')"
    sed "s|^KALYTA_WEBHOOK_SECRET=.*|KALYTA_WEBHOOK_SECRET=$secret|" \
        "$APP/deploy/kalyta.env.example" > "$ENV_FILE.new"
    chown root:kalyta "$ENV_FILE.new"
    chmod 640 "$ENV_FILE.new"
    mv "$ENV_FILE.new" "$ENV_FILE"
    echo "   created $ENV_FILE with a fresh webhook secret"
else
    echo "   keeping existing $ENV_FILE"
fi
install -m 755 "$APP/deploy/kalyta-admin" /usr/local/sbin/kalyta-admin
install -m 755 "$APP/deploy/backup.sh" /usr/local/sbin/kalyta-backup

echo "== database"
/usr/local/sbin/kalyta-admin migrate

echo "== systemd"
for unit in kalyta.service kalyta-reconcile.service kalyta-reconcile.timer \
            kalyta-backup.service kalyta-backup.timer; do
    install -m 644 "$APP/deploy/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable --quiet kalyta
systemctl enable --quiet --now kalyta-reconcile.timer kalyta-backup.timer
systemctl restart kalyta

echo "== health check"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
port="${KALYTA_PORT:-8480}"
for _ in $(seq 1 30); do
    if "$VENV/bin/python" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$port/healthz', timeout=2)" 2>/dev/null; then
        echo "   up on 127.0.0.1:$port"
        [ -n "${MONO_TOKEN:-}" ] || echo "NEXT: put MONO_TOKEN into $ENV_FILE, then: sudo kalyta-admin accounts"
        command -v tesseract >/dev/null && tesseract --list-langs 2>&1 | grep -qx ukr \
            || echo "OPTIONAL: a second try at photos of receipts: sudo apt install tesseract-ocr tesseract-ocr-ukr"
        command -v pdftotext >/dev/null && command -v pdftoppm >/dev/null \
            || echo "OPTIONAL: to read receipts sent as PDF: sudo apt install poppler-utils"
        [ -n "${KALYTA_PUBLIC_URL:-}" ] || echo "NEXT: route a hostname to 127.0.0.1:$port, set KALYTA_PUBLIC_URL, then: sudo kalyta-admin webhook set"
        exit 0
    fi
    sleep 1
done
echo "Kalyta did not answer on 127.0.0.1:$port. Recent log:"
journalctl -u kalyta -n 40 --no-pager
exit 1
