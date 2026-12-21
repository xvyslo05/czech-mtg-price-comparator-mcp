#!/usr/bin/env bash
# One-time (and safe to re-run) setup of a fresh Ubuntu 24.04 VPS for Card Tutor.
# Run as root, from a copy of this deploy/ directory uploaded to the server:
# the systemd units, the Caddyfile and the env template are installed from the
# directory this script lives in (no network access to the repository needed).
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: provision.sh --domain <domain> --admin-user <name>
       provision.sh --help

Run as root on a fresh Ubuntu 24.04 LTS, from an uploaded copy of deploy/:
  git archive HEAD deploy | ssh root@<server> 'mkdir -p /root/cardtutor && tar -x -C /root/cardtutor'
  ssh root@<server> 'bash /root/cardtutor/deploy/provision.sh --domain cardtutor.example --admin-user <admin>'

  --domain      public host name (the DNS A/AAAA record must already point at this server)
  --admin-user  the login you will use from now on (passwordless sudo); it
                receives root's authorized_keys. Root login is then disabled.

Safe to re-run. Refuses to continue unless /root/.ssh/authorized_keys exists and
is non-empty (otherwise hardening SSH would lock you out).
USAGE
}

domain=""
admin=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --domain) [ "$#" -ge 2 ] || { echo "provision.sh: --domain needs a value" >&2; exit 2; }; domain="$2"; shift ;;
    --admin-user) [ "$#" -ge 2 ] || { echo "provision.sh: --admin-user needs a value" >&2; exit 2; }; admin="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "provision.sh: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

die() { echo "provision.sh: $*" >&2; exit 1; }
step() { printf '\n==> %s\n' "$*"; }

[ -n "$domain" ] && [ -n "$admin" ] || { usage >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || die "run as root"
[[ "$domain" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$ ]] || die "invalid domain (lowercase host name expected): $domain"
[[ "$admin" =~ ^[a-z_][a-z0-9_-]{0,30}$ ]] || die "invalid admin user name: $admin"
case "$admin" in root|cardtutor|caddy|www-data) die "choose another admin user name" ;; esac

deploy_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for f in systemd/cardtutor.service systemd/cardtutor-backup.service systemd/cardtutor-backup.timer \
         caddy/Caddyfile cardtutor.env.example backup.env.example; do
  [ -f "$deploy_dir/$f" ] || die "$deploy_dir/$f is missing; upload the whole deploy/ directory"
done

# shellcheck disable=SC1091
. /etc/os-release
if [ "${ID:-}" != "ubuntu" ] || [ "${VERSION_ID:-}" != "24.04" ]; then
  die "this script is written for Ubuntu 24.04 LTS (found: ${PRETTY_NAME:-unknown})"
fi

# --- lockout guard (before any change) ---------------------------------------
root_keys="/root/.ssh/authorized_keys"
if [ ! -s "$root_keys" ]; then
  cat >&2 <<MSG
provision.sh: REFUSING TO CONTINUE: $root_keys does not exist or is empty.
This script disables SSH password login and root login. Without an SSH key in
that file you would lock yourself out. Nothing has been changed.

On your own machine, install your public key first, then run this script again:
  ssh-copy-id -i ~/.ssh/id_ed25519.pub root@<server>
  ssh -i ~/.ssh/id_ed25519 root@<server> true     # must work WITHOUT a password prompt
MSG
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
apt_install() { apt-get install -y -o Dpkg::Options::=--force-confold "$@"; }

# --- packages ----------------------------------------------------------------
step "apt update/upgrade and base packages"
apt-get update
apt-get upgrade -y -o Dpkg::Options::=--force-confold
apt_install python3 python3-venv sqlite3 restic ufw unattended-upgrades curl rsync \
  debian-keyring debian-archive-keyring apt-transport-https gpg openssl

step "Caddy from the official apt repository"
keyring="/usr/share/keyrings/caddy-stable-archive-keyring.gpg"
list="/etc/apt/sources.list.d/caddy-stable.list"
if [ ! -s "$keyring" ] || [ ! -s "$list" ]; then
  tmp="$(mktemp -d)"
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' -o "$tmp/gpg.key"
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' -o "$tmp/caddy-stable.list"
  grep -q '^deb ' "$tmp/caddy-stable.list" || die "unexpected content from the Caddy repository list"
  gpg --dearmor --yes -o "$keyring" "$tmp/gpg.key"
  chmod o+r "$keyring"
  install -m 0644 "$tmp/caddy-stable.list" "$list"
  rm -rf "$tmp"
  apt-get update
fi
apt_install caddy

# --- users and directories -----------------------------------------------------
step "system user and directories"
if ! id cardtutor >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin cardtutor
fi
install -d -o root -g root -m 0755 /opt/cardtutor /opt/cardtutor/releases
install -d -o root -g cardtutor -m 0750 /etc/cardtutor
install -d -o cardtutor -g cardtutor -m 0750 /var/lib/cardtutor
install -d -o cardtutor -g cardtutor -m 0750 /var/cache/cardtutor /var/cache/cardtutor/scryfall /var/cache/cardtutor/fx
install -d -o root -g root -m 0700 /var/backups/cardtutor
install -d -o root -g root -m 0755 /var/www/cardtutor /var/www/cardtutor/releases
install -d -o caddy -g caddy -m 0755 /var/log/caddy

# --- admin user ---------------------------------------------------------------
step "admin user '$admin' with passwordless sudo and root's SSH keys"
if ! id "$admin" >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash --groups sudo "$admin"
fi
install -d -o "$admin" -g "$admin" -m 0700 "/home/$admin/.ssh"
tmp_keys="$(mktemp)"
cat "$root_keys" "/home/$admin/.ssh/authorized_keys" 2>/dev/null | awk 'NF && !seen[$0]++' >"$tmp_keys" || true
install -o "$admin" -g "$admin" -m 0600 "$tmp_keys" "/home/$admin/.ssh/authorized_keys"
rm -f "$tmp_keys"
[ -s "/home/$admin/.ssh/authorized_keys" ] || die "/home/$admin/.ssh/authorized_keys is empty after copying; not hardening SSH"

sudoers_tmp="$(mktemp)"
echo "$admin ALL=(ALL) NOPASSWD:ALL" >"$sudoers_tmp"
visudo -cf "$sudoers_tmp" >/dev/null || die "generated sudoers entry is invalid"
install -o root -g root -m 0440 "$sudoers_tmp" "/etc/sudoers.d/90-cardtutor-admin"
rm -f "$sudoers_tmp"

# --- SSH hardening ------------------------------------------------------------
step "SSH hardening (keys only, no root login)"
# An AllowUsers/AllowGroups/DenyUsers/DenyGroups list could keep the new admin
# out once root login is off. This script does not evaluate them: stop instead.
if grep -qiE '^(allowusers|allowgroups|denyusers|denygroups) ' < <(sshd -T); then
  die "sshd has AllowUsers/AllowGroups/DenyUsers/DenyGroups set; make sure $admin may log in, then re-run (nothing about SSH was changed)"
fi
ssh_conf="/etc/ssh/sshd_config.d/10-cardtutor.conf"
ssh_tmp="$(mktemp)"
cat >"$ssh_tmp" <<'CONF'
# Managed by deploy/provision.sh. Loaded before cloud-init's 50-*.conf, and sshd
# uses the first value it sees, so these win.
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
CONF
if ! cmp -s "$ssh_tmp" "$ssh_conf" 2>/dev/null; then
  old_conf=""
  if [ -e "$ssh_conf" ]; then old_conf="$(mktemp)"; cp -- "$ssh_conf" "$old_conf"; fi
  install -o root -g root -m 0644 "$ssh_tmp" "$ssh_conf"
  if sshd -t; then
    systemctl reload ssh
    echo "sshd reloaded; effective settings:"
    sshd -T | grep -iE '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin) '
  else
    # Never reload on a failed check: restore the previous state.
    if [ -n "$old_conf" ]; then cp -- "$old_conf" "$ssh_conf"; else rm -f "$ssh_conf"; fi
    rm -f "$ssh_tmp"
    die "sshd -t rejected the configuration; the running sshd was left untouched"
  fi
  [ -z "$old_conf" ] || rm -f "$old_conf"
fi
rm -f "$ssh_tmp"

# --- firewall -----------------------------------------------------------------
step "ufw: deny incoming; allow the SSH port(s), 80/tcp, 443/tcp, 443/udp"
# The rules are loaded at boot by ufw.service; some images ship it disabled or masked.
systemctl unmask ufw >/dev/null 2>&1 || true
systemctl enable ufw
ufw default deny incoming
ufw default allow outgoing
# Allow the port(s) sshd really uses (not just 22), so ufw cannot lock us out.
ssh_ports="$(sshd -T | awk '$1 == "port" { print $2 }' | sort -u)"
[ -n "$ssh_ports" ] || ssh_ports=22
for port in $ssh_ports; do
  ufw allow "$port/tcp"
done
ufw allow 80/tcp
ufw allow 443/tcp
ufw allow 443/udp
ufw --force enable
grep -q '^Status: active' < <(ufw status) || die "ufw is not active after enabling it"
systemctl is-enabled --quiet ufw || die "the ufw unit is not enabled: the firewall would not load after a reboot"
ufw status verbose

# --- unattended upgrades ------------------------------------------------------
step "unattended-upgrades: daily security updates, reboot at 04:30 when required"
cat >/etc/apt/apt.conf.d/20auto-upgrades <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
CONF
cat >/etc/apt/apt.conf.d/52cardtutor-unattended-upgrades <<'CONF'
// Managed by deploy/provision.sh. Time is the server's local time (UTC unless changed).
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:30";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
CONF
# The settings above do nothing unless the apt timers run.
systemctl unmask apt-daily.timer apt-daily-upgrade.timer >/dev/null 2>&1 || true
systemctl enable --now apt-daily.timer apt-daily-upgrade.timer
systemctl enable unattended-upgrades.service
# One call each: is-enabled with several units succeeds when any one of them is enabled.
for timer in apt-daily.timer apt-daily-upgrade.timer; do
  systemctl is-enabled --quiet "$timer" || die "$timer is not enabled: no automatic security updates"
done

# --- journald -----------------------------------------------------------------
step "journald: 500M and 14 days"
install -d -m 0755 /etc/systemd/journald.conf.d
journal_tmp="$(mktemp)"
cat >"$journal_tmp" <<'CONF'
# Managed by deploy/provision.sh
[Journal]
SystemMaxUse=500M
MaxRetentionSec=14day
CONF
if ! cmp -s "$journal_tmp" /etc/systemd/journald.conf.d/10-cardtutor.conf 2>/dev/null; then
  install -m 0644 "$journal_tmp" /etc/systemd/journald.conf.d/10-cardtutor.conf
  systemctl restart systemd-journald
fi
rm -f "$journal_tmp"

# --- systemd units ------------------------------------------------------------
step "systemd units (installed from $deploy_dir/systemd)"
for unit in cardtutor.service cardtutor-backup.service cardtutor-backup.timer; do
  install -o root -g root -m 0644 "$deploy_dir/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
# The service itself is enabled by the first deploy (nothing to run before).

# --- Caddy --------------------------------------------------------------------
step "Caddyfile for $domain"
# /run/caddy holds the admin socket (see the Caddyfile); only the caddy user may enter it.
dropin="/etc/systemd/system/caddy.service.d/10-cardtutor.conf"
dropin_tmp="$(mktemp)"
cat >"$dropin_tmp" <<'CONF'
# Managed by deploy/provision.sh
[Service]
RuntimeDirectory=caddy
RuntimeDirectoryMode=0750
CONF
if ! cmp -s "$dropin_tmp" "$dropin" 2>/dev/null; then
  install -d -m 0755 /etc/systemd/system/caddy.service.d
  install -o root -g root -m 0644 "$dropin_tmp" "$dropin"
  systemctl daemon-reload
fi
rm -f "$dropin_tmp"
[ -e /etc/caddy/Caddyfile.dist ] || { [ ! -e /etc/caddy/Caddyfile ] || cp -- /etc/caddy/Caddyfile /etc/caddy/Caddyfile.dist; }
caddy_tmp="$(mktemp)"
sed "s|{\$CARDTUTOR_DOMAIN}|$domain|g" "$deploy_dir/caddy/Caddyfile" >"$caddy_tmp"
if grep -qF "{\$CARDTUTOR_DOMAIN}" "$caddy_tmp"; then die "domain substitution failed"; fi
# validate opens the access log; make sure it exists and belongs to caddy first.
[ -e /var/log/caddy/cardtutor.access.log ] || install -o caddy -g caddy -m 0640 /dev/null /var/log/caddy/cardtutor.access.log
chmod 0644 "$caddy_tmp"
caddy validate --config "$caddy_tmp" --adapter caddyfile
chown caddy:caddy /var/log/caddy/cardtutor.access.log
# Keep the previous file for a rollback; a re-run with no change must not overwrite it.
if [ -e /etc/caddy/Caddyfile ] && ! cmp -s "$caddy_tmp" /etc/caddy/Caddyfile; then
  cp -p -- /etc/caddy/Caddyfile /etc/caddy/Caddyfile.prev
fi
install -o root -g caddy -m 0640 "$caddy_tmp" /etc/caddy/Caddyfile
rm -f "$caddy_tmp"
systemctl enable caddy >/dev/null 2>&1
# Reload talks to the running Caddy over the admin socket the new file names.
# Before the first start with the socket (or when Caddy is stopped) only a
# restart creates /run/caddy and the socket.
if systemctl is-active --quiet caddy && [ -S /run/caddy/admin.sock ]; then
  systemctl reload caddy
else
  # A failed start is reported by the check below, with the way back.
  systemctl restart caddy || true
fi
systemctl is-active --quiet caddy || die "Caddy did not come up; roll back: cp /etc/caddy/Caddyfile.prev /etc/caddy/Caddyfile && systemctl restart caddy"

# --- environment files --------------------------------------------------------
step "environment files"
env_file="/etc/cardtutor/cardtutor.env"
if [ ! -e "$env_file" ]; then
  env_tmp="$(mktemp)"
  secret="$(openssl rand -hex 32)"
  sed -e "s|https://cardtutor.example|https://$domain|g" \
      -e "s|noreply@cardtutor.example|noreply@$domain|g" \
      -e "s|^CZ_MTG_QUOTA_HASH_SECRET=CHANGE_ME\$|CZ_MTG_QUOTA_HASH_SECRET=$secret|" \
      "$deploy_dir/cardtutor.env.example" >"$env_tmp"
  install -o root -g cardtutor -m 0640 "$env_tmp" "$env_file"
  rm -f "$env_tmp"
  echo "created $env_file (CZ_MTG_QUOTA_HASH_SECRET generated, domain filled in)"
else
  echo "$env_file already exists: left untouched"
fi
install -o root -g root -m 0600 "$deploy_dir/backup.env.example" /etc/cardtutor/backup.env.example

pending="$(grep -E '^[A-Z0-9_]+=CHANGE_ME[[:space:]]*$' "$env_file" | cut -d= -f1 || true)"

reboot_note=""
if [ -e /var/run/reboot-required ]; then
  reboot_note="A REBOOT IS PENDING: the kernel in use is outdated until then."
fi

# --- summary ------------------------------------------------------------------
cat <<MSG

==> Provisioning finished for $domain.

Admin login from now on:   ssh $admin@<server>   (root login and passwords are off)
OPEN A SECOND TERMINAL AND TEST THAT LOGIN BEFORE YOU CLOSE THIS SESSION.

Values still to fill in $env_file:
${pending:-  (none)}

Next steps:
  1. Fill in the values above:   sudoedit $env_file
  2. DNS: the A/AAAA record of $domain must point at this server (Caddy gets the
     certificate automatically once it does; see docs/production.md).
  3. Backups: create /etc/cardtutor/backup.env from /etc/cardtutor/backup.env.example,
     initialise the restic repository, run one backup and one restore drill.
  4. First deploy from your machine:
        deploy/bin/deploy.sh $admin@<server>          (backend repository)
        scripts/deploy.sh $admin@<server>             (web repository)
  Unattended upgrades reboot the server at 04:30 (server time) when a security
  update needs it; the services come back on their own (enabled systemd units).
${reboot_note:+
$reboot_note}
MSG
