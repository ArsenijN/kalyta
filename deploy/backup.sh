#!/usr/bin/env bash
# kalyta-backup - nightly backup of the Kalyta database to cold storage (e.g. an SMB share).
# Installed to /usr/local/sbin by install.sh, run by kalyta-backup.timer. Settings in /etc/kalyta.env:
#
#   KALYTA_BACKUP_DIR=/mnt/cold-kalyta    where backups go (unset = backups off)
#   KALYTA_BACKUP_KEEP=30                 snapshots to keep
#
# 1. consistent snapshot (SQLite online backup, safe while the service runs) into data/backups/;
# 2. keep the newest KALYTA_BACKUP_KEEP; 3. mirror data/backups/ to KALYTA_BACKUP_DIR.
# Never put the live database itself on SMB: SQLite locking over network shares corrupts data.
set -euo pipefail

ENV_FILE="${KALYTA_ENV_FILE:-/etc/kalyta.env}"            # overridable for testing
ADMIN="${KALYTA_ADMIN:-/usr/local/sbin/kalyta-admin}"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
DATA="$(dirname "${KALYTA_DB:-/srv/kalyta/data/kalyta.db}")"
DEST="${KALYTA_BACKUP_DIR:-}"
KEEP="${KALYTA_BACKUP_KEEP:-30}"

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
mapfile -t old < <(ls -1t "$DATA"/backups/kalyta-*.db 2>/dev/null | tail -n +"$((KEEP + 1))")
for f in "${old[@]}"; do rm -f -- "$f"; done

mkdir -p "$DEST/db"
rsync -rt --delete "$DATA/backups/" "$DEST/db/"
echo "backup ok: $(ls -1 "$DEST/db" | wc -l) snapshots in $DEST"
