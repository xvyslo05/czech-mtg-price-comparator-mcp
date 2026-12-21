#!/usr/bin/env bash
# Server side of a backend deploy. Runs as root on the VPS; deploy.sh streams
# the copy of this file that belongs to the deployed commit into
# "sudo bash -s -- <release-id> <staging-dir>", so the script that installs a
# release is always the one shipped with that release.
#
#   1. move the uploaded tree to /opt/cardtutor/releases/<release-id>/
#   2. create its own .venv and install requirements.lock (hashes checked) + the project
#   3. pre-migration backup of the database (restic, or a local copy when
#      /etc/cardtutor/backup.env does not exist yet); a failed backup aborts
#   4. refresh the systemd units when they changed
#   5. switch /opt/cardtutor/current atomically, restart the service (its
#      ExecStartPre runs "alembic upgrade head")
#   6. health check; on failure switch back to the previous release and, when
#      the failed release changed the schema, restore the pre-migration copy
#   7. keep the last 5 releases
set -euo pipefail
umask 022

RELEASES="/opt/cardtutor/releases"
CURRENT="/opt/cardtutor/current"
ENV_FILE="/etc/cardtutor/cardtutor.env"
BACKUP_ENV="/etc/cardtutor/backup.env"
DB="/var/lib/cardtutor/app.db"
BACKUP_DIR="/var/backups/cardtutor"
PRE_DEPLOY_DIR="/var/backups/cardtutor/pre-deploy"
HEALTH_URL="http://127.0.0.1:8080/v1/health"
KEEP_RELEASES=5
KEEP_PRE_DEPLOY=5

usage() {
  cat <<'USAGE'
Usage: remote-install.sh <release-id> <staging-dir>
       remote-install.sh --help

Installs the release unpacked in <staging-dir> as /opt/cardtutor/releases/<release-id>.
Run as root on the server. Normally started by deploy/bin/deploy.sh from the
developer's machine, not by hand.
USAGE
}

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
esac
[ "$#" -eq 2 ] || { usage >&2; exit 2; }
release_id="$1"
staging="$2"

die() { echo "remote-install: $*" >&2; exit 1; }
say() { printf 'remote-install: %s\n' "$*"; }

# Alembic revision stored in a database file, empty when unknown.
# copy_revision reads a root-owned backup copy (self-contained, no WAL).
# live_revision reads the live WAL database as the service user, so opening it
# never leaves root-owned -wal/-shm files behind (setpriv, not runuser: no PAM).
copy_revision() {
  sqlite3 -readonly "$1" 'SELECT version_num FROM alembic_version;' 2>/dev/null || true
}
live_revision() {
  setpriv --reuid=cardtutor --regid=cardtutor --init-groups -- \
    sqlite3 "$DB" 'SELECT version_num FROM alembic_version;' 2>/dev/null || true
}
# The schema itself (tables, indexes, their SQL). SQLite DDL is not
# transactional under alembic, so a migration that fails halfway can change the
# schema without changing the revision. (PRAGMA schema_version is no use: the
# ".backup" copy bumps it.)
SCHEMA_SQL="SELECT type || '|' || name || '|' || coalesce(sql, '') FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name;"
copy_schema() {
  sqlite3 -readonly "$1" "$SCHEMA_SQL" 2>/dev/null | sha256sum || true
}
live_schema() {
  setpriv --reuid=cardtutor --regid=cardtutor --init-groups -- \
    sqlite3 "$DB" "$SCHEMA_SQL" 2>/dev/null | sha256sum || true
}

[ "$(id -u)" -eq 0 ] || die "run as root"
[[ "$release_id" =~ ^[0-9]{14}-[0-9a-f]{7,40}$ ]] || die "bad release id: $release_id"
[ -f "$staging/requirements.lock" ] && [ -f "$staging/pyproject.toml" ] || die "$staging does not look like a release tree"
dest="$RELEASES/$release_id"
[ ! -e "$dest" ] || die "$dest already exists"

# --- preconditions ----------------------------------------------------------
[ -r "$ENV_FILE" ] || die "$ENV_FILE is missing; run deploy/provision.sh first"
# Only assignments count: the file's own comments mention the token too.
placeholders="$(grep -E '^[A-Z0-9_]+=CHANGE_ME[[:space:]]*$' "$ENV_FILE" | cut -d= -f1 || true)"
if [ -n "$placeholders" ]; then
  die "$ENV_FILE still has CHANGE_ME values: $(echo "$placeholders" | tr '\n' ' ')- fill them in first"
fi
id cardtutor >/dev/null 2>&1 || die "user cardtutor is missing; run deploy/provision.sh first"

cleanup_staging() { rm -rf -- "$staging"; }
trap cleanup_staging EXIT

# --- 1. place the release ---------------------------------------------------
install -d -m 0755 "$RELEASES"
mv -- "$staging" "$dest"
chown -R root:root "$dest"
chmod 0755 "$dest"

# --- 2. venv and dependencies ----------------------------------------------
say "creating venv and installing dependencies (this takes a minute)"
python3 -m venv "$dest/.venv"
(
  cd "$dest"
  # Only wheels whose hashes are in the lock; the project is then built with the
  # backend from the lock (no build isolation) and nothing is fetched for it.
  .venv/bin/python -m pip install --disable-pip-version-check --no-cache-dir --require-hashes --only-binary :all: -r requirements.lock
  .venv/bin/python -m pip install --disable-pip-version-check --no-cache-dir --no-deps --no-build-isolation --no-index '.[web]'
)
[ -x "$dest/.venv/bin/cz-mtg-compare-web" ] || die "cz-mtg-compare-web missing from the new venv"
[ -x "$dest/.venv/bin/alembic" ] || die "alembic missing from the new venv"

# --- 3. pre-migration backup -----------------------------------------------
backup_file=""
old_revision=""
if [ -f "$DB" ]; then
  if [ -r "$BACKUP_ENV" ]; then
    say "pre-migration backup (restic)"
    "$dest/deploy/bin/backup.sh" --wait
  else
    say "WARNING: $BACKUP_ENV does not exist, so backups are not configured yet."
    say "WARNING: making a LOCAL-ONLY copy; it is not an off-server backup."
    "$dest/deploy/bin/backup.sh" --local-only --wait
  fi
  # Keep the pre-migration copy apart from the hourly copies (backup.sh keeps
  # only the last 3 of those, so it would be gone after about 3 hours).
  install -d -m 0700 "$PRE_DEPLOY_DIR"
  backup_file="$PRE_DEPLOY_DIR/$release_id.db"
  cp -- "$(readlink -f "$BACKUP_DIR/latest.db")" "$backup_file"
  chmod 0600 "$backup_file"
  # shellcheck disable=SC2012  # names are our own release ids
  ls -1 "$PRE_DEPLOY_DIR"/*.db 2>/dev/null | sort -r | tail -n "+$((KEEP_PRE_DEPLOY + 1))" | while IFS= read -r old; do
    rm -f -- "$old"
  done
  old_revision="$(copy_revision "$backup_file")"
  say "pre-migration copy: $backup_file (alembic revision ${old_revision:-unknown})"
else
  say "no database yet (first deploy): nothing to back up"
fi

# --- 4. systemd units -------------------------------------------------------
units_changed=0
for unit in cardtutor.service cardtutor-backup.service cardtutor-backup.timer; do
  if ! cmp -s "$dest/deploy/systemd/$unit" "/etc/systemd/system/$unit"; then
    install -m 0644 "$dest/deploy/systemd/$unit" "/etc/systemd/system/$unit"
    units_changed=1
    say "installed unit $unit"
  fi
done
if [ "$units_changed" -eq 1 ]; then systemctl daemon-reload; fi
systemctl enable cardtutor.service >/dev/null 2>&1
systemctl enable --now cardtutor-backup.timer >/dev/null 2>&1

# --- 5. switch and restart --------------------------------------------------
previous=""
if [ -L "$CURRENT" ]; then previous="$(readlink -f "$CURRENT")"; fi

switch_to() {
  ln -sfn "$1" "$CURRENT.new"
  mv -T "$CURRENT.new" "$CURRENT"
}

wait_healthy() {
  local _
  for _ in $(seq 1 30); do
    if systemctl is-active --quiet cardtutor && curl -fsS -m 5 -o /dev/null "$HEALTH_URL"; then
      return 0
    fi
    sleep 2
  done
  return 1
}

say "switching current -> $dest and restarting cardtutor (migrations run now)"
switch_to "$dest"
systemctl reset-failed cardtutor >/dev/null 2>&1 || true
failed=0
systemctl restart cardtutor || failed=1
if [ "$failed" -eq 0 ] && ! wait_healthy; then failed=1; fi

# --- 6. failure: switch back -----------------------------------------------
if [ "$failed" -eq 1 ]; then
  echo
  say "DEPLOY FAILED. Journal tail of the new release:"
  journalctl -u cardtutor -n 60 --no-pager || true
  echo
  if [ -n "$previous" ] && [ -d "$previous" ]; then
    systemctl stop cardtutor >/dev/null 2>&1 || true
    new_revision=""
    schema_changed=0
    if [ -f "$DB" ]; then
      new_revision="$(live_revision)"
      if [ -n "$backup_file" ] && [ "$(live_schema)" != "$(copy_schema "$backup_file")" ]; then
        schema_changed=1
      fi
    fi
    say "switching back to $previous"
    switch_to "$previous"
    systemctl reset-failed cardtutor >/dev/null 2>&1 || true
    if [ -n "$backup_file" ] && { [ "$new_revision" != "$old_revision" ] || [ "$schema_changed" -eq 1 ]; }; then
      # The failed release migrated the schema (revision ${old_revision} -> ${new_revision});
      # the previous code cannot start on it. It never passed the health check, so
      # restoring the copy taken a moment before loses at most the writes of those
      # few seconds. restore.sh keeps the migrated database aside.
      echo "!!! The failed release changed the database schema (${old_revision:-none} -> ${new_revision:-none})."
      echo "!!! Restoring the pre-migration copy $backup_file for the previous release."
      if "$dest/deploy/bin/restore.sh" --file "$backup_file" --apply; then
        say "previous release is healthy again on the pre-migration database; the failed release stays in $dest"
      else
        say "restore or restart failed: read the output above and docs/production.md (Rollback)"
      fi
    elif systemctl restart cardtutor && wait_healthy; then
      say "previous release is healthy again; the failed release stays in $dest for inspection"
    else
      journalctl -u cardtutor -n 40 --no-pager || true
      say "the previous release does not start either. Read docs/production.md (Rollback)."
      if [ -n "$backup_file" ]; then
        say "pre-migration copy: $backup_file (restore: sudo $dest/deploy/bin/restore.sh --file $backup_file --apply)"
      fi
    fi
  else
    say "no previous release to switch back to (first deploy). Fix the problem and deploy again."
  fi
  exit 1
fi
say "service healthy"

# --- 7. keep the last releases ---------------------------------------------
cur_real="$(readlink -f "$CURRENT")"
count=0
while IFS= read -r d; do
  count=$((count + 1))
  if [ "$count" -le "$KEEP_RELEASES" ]; then continue; fi
  full="$RELEASES/$d"
  if [ "$full" = "$cur_real" ] || [ "$full" = "$previous" ]; then continue; fi
  say "removing old release $d"
  rm -rf -- "$full"
done < <(find "$RELEASES" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort -r)
say "done: $release_id is live"

# --- drift warnings (never fatal) -------------------------------------------
# provision.sh sets these up; a deploy only says when the server no longer has them.
grep -q '^Status: active' < <(ufw status 2>/dev/null) ||
  say "WARNING: the firewall is not active; re-run deploy/provision.sh"
systemctl is-enabled --quiet ufw 2>/dev/null ||
  say "WARNING: the ufw unit is not enabled, so the firewall would not load after a reboot; re-run deploy/provision.sh"
for timer in apt-daily.timer apt-daily-upgrade.timer; do
  systemctl is-enabled --quiet "$timer" 2>/dev/null ||
    say "WARNING: $timer is not enabled, so security updates are not automatic; re-run deploy/provision.sh"
done
