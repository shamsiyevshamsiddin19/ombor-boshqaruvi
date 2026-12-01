#!/usr/bin/env bash
# Daily PostgreSQL backup, 7-day rotation. Installed into cron by server-setup.sh
# (runs as the app user; sudo -u postgres needs no password, matching the rest of
# this deploy's commands). A crashed service is no longer the scary failure mode —
# losing data because there was no backup is, so this exists independently of
# whether wms/postgresql ever actually go down.
set -euo pipefail

APP_ROOT=/var/www/wms
BACKUP_DIR=$APP_ROOT/backups
DB_NAME=wms_db
KEEP_DAYS=7

mkdir -p "$BACKUP_DIR"
stamp=$(date -u +%Y%m%d_%H%M%S)
dest="$BACKUP_DIR/wms_db_$stamp.sql.gz"

sudo -u postgres pg_dump "$DB_NAME" | gzip > "$dest.tmp"
mv "$dest.tmp" "$dest"  # atomic: a reader never sees a half-written dump

find "$BACKUP_DIR" -name 'wms_db_*.sql.gz' -mtime +"$KEEP_DAYS" -delete

echo "Backed up $DB_NAME to $dest ($(du -h "$dest" | cut -f1))"
