#!/usr/bin/env bash
# kalyta-backup - nightly backup of the Kalyta database to cold storage (e.g. an SMB share).
# Installed to /usr/local/sbin by install.sh, run by kalyta-backup.timer. Settings in /etc/kalyta.env:
#
#   KALYTA_BACKUP_DIR=/mnt/cold-kalyta    where backups go (unset = backups off)
#   KALYTA_BACKUP_KEEP=30                 snapshots to keep
#
# 1. consistent snapshot (SQLite online backup, safe while the service runs) into data/backups/;
# 2. keep the newest KALYTA_BACKUP_KEEP; 3. mirror data/backups/ to KALYTA_BACKUP_DIR,
#    and data/receipts/ (the files of receipts, when the owner keeps them) next to it.
#
# "kalyta-backup deploy" (install.sh runs it before an upgrade) only takes a local snapshot,
# data/backups/deploy-<time>.db, whether or not cold storage is set up; the newest 10 are kept.
#
# Never put the live database itself on SMB: SQLite locking over network shares corrupts data.
set -euo pipefail

ENV_FILE="${KALYTA_ENV_FILE:-/etc/kalyta.env}"            # overridable for testing
ADMIN="${KALYTA_ADMIN:-/usr/local/sbin/kalyta-admin}"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
DB="${KALYTA_DB:-/srv/kalyta/data/kalyta.db}"
DATA="$(dirname "$DB")"
DEST="${KALYTA_BACKUP_DIR:-}"
KEEP="${KALYTA_BACKUP_KEEP:-30}"

# prune PREFIX COUNT - keep the newest COUNT snapshots of this kind
prune() {
    local old
    mapfile -t old < <(ls -1t "$DATA/backups/$1"-*.db 2>/dev/null | tail -n +"$(($2 + 1))")
    for f in "${old[@]}"; do rm -f -- "$f"; done
}

if [ "${1:-}" = deploy ]; then
    if [ ! -f "$DB" ]; then
        echo "   no database yet"
        exit 0
    fi
    "$ADMIN" backup "$DATA/backups/deploy-$(date +%Y-%m-%d-%H%M%S).db"
    prune deploy 10
    exit 0
fi

if [ -z "$DEST" ]; then
    echo "KALYTA_BACKUP_DIR is not set in $ENV_FILE: backups are off"
    exit 0
fi
if [ ! -d "$DEST" ]; then
    echo "ERROR: $DEST does not exist (cold storage not mounted?)"
    exit 1
fi
# An unmounted share leaves an empty mount point on the local disk: refuse to back up onto it.
if [ "$(stat -c %d "$DEST")" = "$(stat -c %d "$DATA")" ]; then
    echo "ERROR: $DEST is on the same filesystem as $DATA (cold storage not mounted?)"
    exit 1
fi

snap="$DATA/backups/kalyta-$(date +%Y-%m-%d).db"
if [ ! -f "$snap" ]; then
    "$ADMIN" backup "$snap"
fi
prune kalyta "$KEEP"

mkdir -p "$DEST/db"
rsync -rt --delete "$DATA/backups/" "$DEST/db/"
# Files of receipts, if they are kept: each is copied once. With none here nothing is
# touched there: after a lost disk that copy is the only one.
if [ -n "$(find "$DATA/receipts" -type f ! -name '.*' -print -quit 2>/dev/null)" ]; then
    mkdir -p "$DEST/receipts"
    rsync -rt --delete --exclude '.*' "$DATA/receipts/" "$DEST/receipts/"
fi
echo "backup ok: $(ls -1 "$DEST/db" | wc -l) snapshots in $DEST"
