#!/usr/bin/env bash
# Deploy the backend to the VPS. Runs on the DEVELOPER'S machine, from a clean
# checkout of this repository; the server never needs access to GitHub.
#
#   deploy.sh <ssh-target> [git-ref]
#
# 1. refuse a dirty working tree, resolve the ref to a commit
# 2. "git archive" that commit and stream it over ssh into a temp directory on
#    the server (one connection, no rsync needed, only committed files travel)
# 3. run deploy/bin/remote-install.sh of THAT commit on the server through
#    "sudo bash -s" (it builds the venv, backs up, switches, health-checks and
#    rolls back by itself)
# The release id and the staging path are built here on purpose and expanded
# on the client side; both only contain [0-9a-z./-].
# shellcheck disable=SC2029
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: deploy.sh <ssh-target> [git-ref]

  <ssh-target>  user@host of the admin account created by provision.sh
                (anything ssh accepts, e.g. a Host from ~/.ssh/config).
  [git-ref]     branch, tag or commit to deploy (default: HEAD).

Requires a clean working tree. The admin user needs passwordless sudo on the
server (provision.sh sets that up). Migrations run on every start. A
pre-migration copy of the database is made first; when the new release fails
its health check after changing the schema, the server switches back to the
previous release and restores that copy.
USAGE
}

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
esac
if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then usage >&2; exit 2; fi
target="$1"
ref="${2:-HEAD}"

die() { echo "deploy.sh: $*" >&2; exit 1; }

case "$target" in
  -*) die "ssh target must not start with a dash: $target" ;;
esac

root="$(git rev-parse --show-toplevel 2>/dev/null)" || die "not inside a git repository"
cd "$root"
[ -f deploy/bin/remote-install.sh ] || die "run this from the backend repository (deploy/bin/remote-install.sh not found)"

if [ -n "$(git status --porcelain)" ]; then
  git status --short >&2
  die "working tree is not clean; commit or stash first"
fi

commit="$(git rev-parse --verify "$ref^{commit}")" || die "cannot resolve git ref: $ref"
short="$(git rev-parse --short=7 "$commit")"
release_id="$(date -u +%Y%m%d%H%M%S)-$short"

echo "deploy: commit $commit"
echo "deploy: release $release_id -> $target"

git cat-file -e "$commit:deploy/bin/remote-install.sh" 2>/dev/null || die "commit $short has no deploy/bin/remote-install.sh"
git cat-file -e "$commit:requirements.lock" 2>/dev/null || die "commit $short has no requirements.lock"

staging="$(ssh "$target" 'mktemp -d /tmp/cardtutor-release.XXXXXX')"
case "$staging" in
  /tmp/cardtutor-release.*) ;;
  *) die "unexpected staging path from the server: $staging" ;;
esac

cleanup_remote() { ssh "$target" "rm -rf '$staging'" >/dev/null 2>&1 || true; }
trap cleanup_remote EXIT

echo "deploy: uploading to $staging"
git archive --format=tar "$commit" | ssh "$target" "tar -xf - -C '$staging'"

echo "deploy: installing on the server"
if git show "$commit:deploy/bin/remote-install.sh" | ssh "$target" "sudo bash -s -- '$release_id' '$staging'"; then
  echo "deploy: OK, $release_id is live"
else
  rc=$?
  echo "deploy: FAILED (exit $rc). The server switched back to the previous release if there was one" >&2
  echo "deploy: (and restored the pre-migration database if the failed release changed the schema)." >&2
  echo "deploy: Read the output above and docs/production.md (Rollback)." >&2
  exit "$rc"
fi
