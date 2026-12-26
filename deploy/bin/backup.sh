#!/usr/bin/env bash
# Card Tutor database backup. Runs on the server as root (hourly through
# cardtutor-backup.timer, and once before every deploy migration).
#
#   1. online-safe copy of the SQLite database (sqlite3 ".backup"),
#   2. PRAGMA integrity_check on the copy (anything but "ok" aborts),
#   3. restic backup of the copy to the repository in /etc/cardtutor/backup.env,
#   4. restic forget with retention (48 hourly, 30 daily, 12 weekly); the
#      expensive prune runs once a day, at the first run after 03:00 server time,
#   5. keep only the last 3 local copies,
#   6. optional dead-man ping (healthchecks.io convention).
set -euo pipefail

DB="${CARDTUTOR_DB:-/var/lib/cardtutor/app.db}"
STAGING="${CARDTUTOR_BACKUP_DIR:-/var/backups/cardtutor}"
BACKUP_ENV="${CARDTUTOR_BACKUP_ENV:-/etc/cardtutor/backup.env}"
KEEP_LOCAL=3

usage() {
  cat <<'USAGE'
Usage: backup.sh [--local-only] [--prune] [--help]

Back up /var/lib/cardtutor/app.db. Run as root on the server.

  --local-only  only make the verified local copy; do not touch restic and do
                not send the dead-man ping. Also what happens, with a warning,
                while /etc/cardtutor/backup.env does not exist.
  --prune       run "restic forget --prune" now even if it already ran today.
  --wait        wait (up to 15 minutes) for a running backup instead of skipping;
                used before a deploy migration, which needs a copy made now.
  --help        show this text.

Configuration: /etc/cardtutor/backup.env (see deploy/backup.env.example).
Overrides for tests: CARDTUTOR_DB, CARDTUTOR_BACKUP_DIR, CARDTUTOR_BACKUP_ENV.
Exit status is non-zero on any failure, so systemd and the dead-man ping notice.
USAGE
}

local_only=0
force_prune=0
wait_lock=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --local-only) local_only=1 ;;
    --prune) force_prune=1 ;;
    --wait) wait_lock=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "backup.sh: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

log() { printf '%s backup: %s\n' "$(date -u +%FT%TZ)" "$*"; }

if [ "$(id -u)" -ne 0 ]; then
  echo "backup.sh: run as root" >&2
  exit 1
fi

# --- dead-man ping ----------------------------------------------------------
HEALTHCHECK_URL=""
if [ "$local_only" -eq 0 ] && [ ! -e "$BACKUP_ENV" ]; then
  # Off-server backups are not set up yet: a local copy is better than none.
  log "WARNING: $BACKUP_ENV is missing, making a LOCAL-ONLY copy; there is no off-server backup"
  local_only=1
fi
if [ "$local_only" -eq 0 ]; then
  set -a
  # shellcheck disable=SC1090
  . "$BACKUP_ENV"
  set +a
  HEALTHCHECK_URL="${BACKUP_HEALTHCHECK_URL:-}"
fi

ping_healthcheck() {
  # $1 = "" for success, "/fail" for failure. A failed ping never fails the backup.
  [ -n "$HEALTHCHECK_URL" ] || return 0
  curl -fsS -m 10 --retry 3 -o /dev/null "${HEALTHCHECK_URL%/}$1" || log "dead-man ping failed (ignored)"
}

on_exit() {
  rc=$?
  if [ "$rc" -ne 0 ]; then
    log "FAILED (exit $rc)"
    ping_healthcheck "/fail"
  fi
}
trap on_exit EXIT

# --- one run at a time ------------------------------------------------------
install -d -m 0700 "$STAGING"
exec 9>"$STAGING/.lock"
if [ "$wait_lock" -eq 1 ]; then
  # A deploy needs a copy taken now, not the previous run's.
  flock -w 900 9 || { echo "backup.sh: another backup held the lock for 15 minutes" >&2; exit 1; }
elif ! flock -n 9; then
  log "another backup is running; skipping"
  trap - EXIT
  exit 0
fi

# --- 1. online-safe copy ----------------------------------------------------
[ -f "$DB" ] || { echo "backup.sh: database $DB not found" >&2; exit 1; }
ts="$(date -u +%Y%m%dT%H%M%SZ)"
copy="$STAGING/app-$ts.db"
rm -f "$copy"
# Read the live database as the service user: opening a WAL database may create
# its -wal/-shm files, and root-owned ones would lock the service out. The copy
# is written next to the database (writable by that user) and then copied into
# the root-only staging directory. setpriv, not runuser: no PAM inside the
# sandboxed backup unit.
tmp_copy="$(dirname "$DB")/.backup-$ts.db"
rm -f "$tmp_copy"
if ! setpriv --reuid=cardtutor --regid=cardtutor --init-groups -- \
  sqlite3 "$DB" ".timeout 5000" ".backup '$tmp_copy'"; then
  rm -f "$tmp_copy"
  echo "backup.sh: sqlite3 .backup failed" >&2
  exit 1
fi
# $tmp_copy sits in a directory the service user can write, so it is never
# followed, moved, chowned or chmodded: cp -P opens it without following a link
# and creates $copy itself, as root, in the root-only staging directory. -R makes
# cp recreate a special file instead of reading it (reading a FIFO would block);
# the check below then rejects it. The timeout bounds the run if the file is
# swapped while cp opens it.
copied=1
( umask 077; timeout 300 cp -RP -- "$tmp_copy" "$copy" ) || copied=0
rm -f -- "$tmp_copy" || true
if [ "$copied" -eq 0 ] || [ -L "$copy" ] || [ ! -f "$copy" ]; then
  # -r: nothing but plain files may stay in staging, where the pruning uses rm -f.
  rm -rf -- "$copy"
  echo "backup.sh: could not copy the temporary copy as a regular file" >&2
  exit 1
fi
chmod 0600 "$copy"
# ".backup" keeps the WAL flag in the copy's header, so every later open would
# create -wal/-shm files next to it. Make the copy one self-contained file; the
# app switches a restored database back to WAL on its first connection.
# No connection to the copy is open between the steps, so leftovers can go.
jm="$(sqlite3 "$copy" 'PRAGMA journal_mode=DELETE;')"
[ "$jm" = "delete" ] || { rm -f "$copy" "$copy-wal" "$copy-shm"; echo "backup.sh: could not make the copy self-contained (journal_mode=$jm)" >&2; exit 1; }
rm -f "$copy-wal" "$copy-shm"

# --- 2. integrity check of the copy ----------------------------------------
check="$(sqlite3 "$copy" 'PRAGMA integrity_check;' 2>&1 || true)"
if [ "$check" != "ok" ]; then
  rm -f "$copy" "$copy-wal" "$copy-shm"
  echo "backup.sh: integrity_check of the copy failed: $check" >&2
  exit 1
fi
rm -f "$copy-wal" "$copy-shm"
ln -sfn "$(basename "$copy")" "$STAGING/latest.db"
log "local copy verified: $copy ($(wc -c <"$copy") bytes)"

# --- 5. keep only the last 3 local copies ----------------------------------
prune_local() {
  # shellcheck disable=SC2012  # names are our own timestamps, ls ordering is safe
  ls -1 "$STAGING"/app-*.db 2>/dev/null | sort -r | tail -n "+$((KEEP_LOCAL + 1))" | while IFS= read -r old; do
    rm -f -- "$old" "$old-wal" "$old-shm"
  done
}

if [ "$local_only" -eq 1 ]; then
  prune_local
  log "done (local only, restic and dead-man ping skipped)"
  exit 0
fi

# --- 3. restic upload -------------------------------------------------------
: "${RESTIC_REPOSITORY:?RESTIC_REPOSITORY must be set in $BACKUP_ENV}"
if [ -z "${RESTIC_PASSWORD:-}" ] && [ -z "${RESTIC_PASSWORD_FILE:-}" ]; then
  echo "backup.sh: set RESTIC_PASSWORD_FILE or RESTIC_PASSWORD in $BACKUP_ENV" >&2
  exit 1
fi
if ! restic cat config >/dev/null 2>&1; then
  echo "backup.sh: cannot open the restic repository $RESTIC_REPOSITORY (not initialised yet? run: restic init)" >&2
  exit 1
fi
# The copy goes in through stdin under a fixed name, so every snapshot holds
# /app.db and "restic dump <snapshot> /app.db" restores it.
restic backup --quiet --host cardtutor --tag cardtutor-db \
  --stdin --stdin-filename app.db <"$copy"
log "restic snapshot written"

# --- 4. retention; prune once a day ----------------------------------------
today="$(date +%F)"
marker="$STAGING/.last-prune"
do_prune=0
if [ "$force_prune" -eq 1 ]; then
  do_prune=1
elif [ "$(date +%H)" -ge 3 ] && [ "$(cat "$marker" 2>/dev/null || true)" != "$today" ]; then
  do_prune=1
fi
if [ "$do_prune" -eq 1 ]; then
  restic forget --host cardtutor --tag cardtutor-db --group-by host,tags \
    --keep-hourly 48 --keep-daily 30 --keep-weekly 12 --prune
  restic check
  echo "$today" >"$marker"
  log "retention applied, repository pruned and checked"
else
  restic forget --host cardtutor --tag cardtutor-db --group-by host,tags \
    --keep-hourly 48 --keep-daily 30 --keep-weekly 12
fi

prune_local
log "done"
ping_healthcheck ""
