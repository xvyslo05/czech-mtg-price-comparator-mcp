#!/usr/bin/env bash
# Restore the Card Tutor database from a restic snapshot (or a local copy).
# Runs on the server as root.
#
# Without --apply it only restores to a scratch path and checks it: that is the
# restore drill (do it before launch and then monthly). With --apply it also
# replaces the live database.
set -euo pipefail

DB="${CARDTUTOR_DB:-/var/lib/cardtutor/app.db}"
STAGING="${CARDTUTOR_BACKUP_DIR:-/var/backups/cardtutor}"
BACKUP_ENV="${CARDTUTOR_BACKUP_ENV:-/etc/cardtutor/backup.env}"
SERVICE="cardtutor"
HEALTH_URL="http://127.0.0.1:8080/v1/health"

usage() {
  cat <<'USAGE'
Usage: restore.sh [--snapshot ID] [--file PATH] [--to PATH] [--apply] [--list] [--help]

Restore the Card Tutor SQLite database. Run as root on the server.

  --snapshot ID  restic snapshot to restore (default: latest). See --list.
  --file PATH    use a local database copy (for example one from
                 /var/backups/cardtutor/) instead of the restic repository.
  --to PATH      scratch file to restore to (default:
                 /var/backups/cardtutor/restore-<timestamp>/app.db).
  --list         list the snapshots in the repository and exit.
  --apply        after the integrity check: stop the service, move the current
                 database (+ -wal/-shm) aside with a timestamp, install the
                 restored file (owner cardtutor, mode 0640), start the service
                 and check /v1/health. WITHOUT this flag the live database is
                 never touched (restore drill).
  --help         show this text.

The old database stays next to the new one as app.db.pre-restore-<timestamp>
(+ -wal/-shm). Delete it yourself once you are sure.
Overrides for tests: CARDTUTOR_DB, CARDTUTOR_BACKUP_DIR, CARDTUTOR_BACKUP_ENV.
USAGE
}

snapshot="latest"
src_file=""
target=""
apply=0
list_only=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --snapshot) [ "$#" -ge 2 ] || { echo "restore.sh: --snapshot needs a value" >&2; exit 2; }; snapshot="$2"; shift ;;
    --file) [ "$#" -ge 2 ] || { echo "restore.sh: --file needs a value" >&2; exit 2; }; src_file="$2"; shift ;;
    --to) [ "$#" -ge 2 ] || { echo "restore.sh: --to needs a value" >&2; exit 2; }; target="$2"; shift ;;
    --apply) apply=1 ;;
    --list) list_only=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "restore.sh: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

log() { printf '%s restore: %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { echo "restore.sh: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root"

load_restic_env() {
  [ -r "$BACKUP_ENV" ] || die "$BACKUP_ENV is missing (needed for restic; or use --file)"
  set -a
  # shellcheck disable=SC1090
  . "$BACKUP_ENV"
  set +a
}

if [ "$list_only" -eq 1 ]; then
  load_restic_env
  exec restic snapshots --host cardtutor --tag cardtutor-db
fi

ts="$(date -u +%Y%m%dT%H%M%SZ)"
if [ -z "$target" ]; then
  target="$STAGING/restore-$ts/app.db"
fi
[ ! -e "$target" ] || die "$target already exists; choose another --to"
install -d -m 0700 "$(dirname "$target")"

# --- fetch ------------------------------------------------------------------
if [ -n "$src_file" ]; then
  [ -f "$src_file" ] || die "$src_file not found"
  log "copying local file $src_file"
  cp -- "$src_file" "$target"
else
  load_restic_env
  log "restoring restic snapshot '$snapshot'"
  # Snapshots written by backup.sh contain one file, /app.db.
  restic dump "$snapshot" /app.db >"$target"
fi
chmod 0600 "$target"
[ -s "$target" ] || die "restored file is empty"

# --- verify -----------------------------------------------------------------
check="$(sqlite3 "$target" 'PRAGMA integrity_check;' 2>&1 || true)"
[ "$check" = "ok" ] || die "integrity_check of $target failed: $check"
tables="$(sqlite3 "$target" "SELECT count(*) FROM sqlite_master WHERE type='table';")"
rev="$(sqlite3 "$target" 'SELECT version_num FROM alembic_version;' 2>/dev/null || echo unknown)"
log "restored file OK: $target ($(wc -c <"$target") bytes, $tables tables, alembic revision $rev)"

if [ "$apply" -eq 0 ]; then
  log "drill only: the live database was not touched. Remove the scratch copy with: rm -rf $(dirname "$target")"
  exit 0
fi

# --- apply ------------------------------------------------------------------
# No backup may run while the database files are swapped: pause the timer and
# take the backup lock (wait for a running backup to finish).
timer_was_active=0
if systemctl is-active --quiet cardtutor-backup.timer; then
  timer_was_active=1
  systemctl stop cardtutor-backup.timer
fi
resume_timer() {
  if [ "$timer_was_active" -eq 1 ]; then systemctl start cardtutor-backup.timer || true; fi
}
trap resume_timer EXIT
install -d -m 0700 "$STAGING"
exec 9>"$STAGING/.lock"
flock -w 900 9 || die "a backup held the lock for 15 minutes; try again"
log "stopping $SERVICE"
systemctl stop "$SERVICE"
aside="$DB.pre-restore-$ts"
for ext in "" "-wal" "-shm"; do
  if [ -e "$DB$ext" ]; then
    mv -- "$DB$ext" "$aside$ext"
  fi
done
install -o cardtutor -g cardtutor -m 0640 "$target" "$DB"
log "installed $DB; the previous database is at $aside"
log "starting $SERVICE"
systemctl start "$SERVICE"

ok=0
for _ in $(seq 1 30); do
  if curl -fsS -m 5 -o /dev/null "$HEALTH_URL"; then ok=1; break; fi
  sleep 2
done
if [ "$ok" -ne 1 ]; then
  journalctl -u "$SERVICE" -n 40 --no-pager || true
  die "service did not become healthy after the restore. The previous database is at $aside"
fi
log "service healthy again"
