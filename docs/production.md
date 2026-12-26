# Production runbook

How to take Card Tutor (FastAPI backend + static web) from an empty VPS to a
running, backed-up, monitored site, and how to operate it afterwards. Written
for one operator on one machine: one `uvicorn` process on `127.0.0.1` behind
Caddy, SQLite file database, payments off. Everything the runbook installs
lives in [`deploy/`](../deploy/README.md); nothing here needs the repository on
the server.

`cardtutor.example` stands for your domain and `<admin>` for the admin login
you choose. Substitute your own values when you type the commands.

## Contents

1. [Architecture](#architecture-on-one-vps)
2. [Layout on the server](#layout-on-the-server)
3. [Prerequisites](#prerequisites)
4. [Provisioning](#provisioning)
5. [Environment file](#environment-file)
6. [Startup guard](#startup-guard)
7. [Backups](#backups)
8. [First deploy](#first-deploy)
9. [Routine deploy](#routine-deploy)
10. [Rollback](#rollback)
11. [Restore drill](#restore-drill)
12. [Monitoring](#monitoring)
13. [OS maintenance](#os-maintenance)
14. [Log retention](#log-retention)
15. [Secrets rotation](#secrets-rotation)
16. [Incident playbooks](#incident-playbooks)
17. [Reverse proxy requirements](#reverse-proxy-requirements)
18. [Running notes and product statistics](#running-notes)
19. [Pre-launch checklist](#pre-launch-checklist)

## Architecture on one VPS

```
                      Internet
                         |
   browser  --- 80/443 tcp, 443 udp (HTTP/3) ---> ufw (SSH, 80, 443 open)
                         |
                  +------v-------+
                  |   Caddy v2   |  automatic HTTPS (Let's Encrypt)
                  |  (user caddy)|  access log: /var/log/caddy/ (14 days)
                  +--+--------+--+
        static files |        | only /v1/*  (127.0.0.1:8080, never "localhost")
  /var/www/cardtutor/current  |
                              v
                  +-----------------------+
                  | uvicorn, ONE process  |  cz-mtg-compare-web, user cardtutor
                  | FastAPI app           |  state in memory: rate limiter, shop
                  +----+------------+-----+  circuit breaker, result cache,
                       |            |        e-mail caps, maintenance loop
                       v            |
              SQLite (WAL)          +--> outbound HTTPS: Czech and EU card shops,
         /var/lib/cardtutor/app.db       Scryfall, CNB (exchange rates)
                       |            +--> outbound SMTP: Resend
                       v
        hourly backup (systemd timer, root)
        sqlite3 .backup -> integrity_check -> restic -> off-server EU storage
```

Exactly **one** uvicorn process serves the API. The app keeps its state in
process memory (rate limiter, shop circuit breaker, result cache, e-mail and
signup caps, the daily maintenance loop). More workers or a second instance
multiply every limit, split the breaker state and run the maintenance several
times. Do not add `--workers`, do not start a second unit, do not load-balance.
The systemd unit says the same in a comment.

## Layout on the server

| Path | Owner / mode | What |
|---|---|---|
| `/opt/cardtutor/releases/<release-id>/` | root, 0755 | one backend release: `git archive` of a commit + its own `.venv` |
| `/opt/cardtutor/current` | symlink | active backend release |
| `/etc/cardtutor/cardtutor.env` | root:cardtutor 0640 | production environment (secrets) |
| `/etc/cardtutor/backup.env` | root 0600 | restic repository, credentials, dead-man URL |
| `/var/lib/cardtutor/` | cardtutor 0750 | `app.db` (+ `-wal`, `-shm`) |
| `/var/cache/cardtutor/scryfall`, `/var/cache/cardtutor/fx` | cardtutor 0750 | `CZ_MTG_SCRYFALL_CACHE`, `CZ_MTG_FX_CACHE` |
| `/var/backups/cardtutor/` | root 0700 | local backup staging (last 3 copies, `latest.db` link) |
| `/var/backups/cardtutor/pre-deploy/` | root 0700 | pre-migration copy of every deploy (`<release-id>.db`, last 5) |
| `/var/www/cardtutor/releases/<release-id>/` | root, 0755 | one web release |
| `/var/www/cardtutor/current` | symlink | active web release, Caddy `root` |
| `/var/log/caddy/` | caddy | access log |
| `/etc/caddy/Caddyfile` | root:caddy 0640 | generated from `deploy/caddy/Caddyfile` with your domain |
| `/etc/caddy/Caddyfile.prev` | root:caddy 0640 | the Caddyfile that `provision.sh` last replaced, for a rollback |
| `/etc/systemd/system/caddy.service.d/10-cardtutor.conf` | root 0644 | drop-in: `RuntimeDirectory=caddy`, mode 0750 |
| `/run/caddy/admin.sock` | caddy, inside a 0750 directory | Caddy admin API (no TCP port) |

`<release-id>` is `YYYYMMDDHHMMSS-<short git sha>` (UTC).

## Prerequisites

Before you touch the server:

1. **A VPS** with Ubuntu 24.04 LTS (system Python 3.12). The plan assumed is
   2 GB RAM, 1 vCPU, 15 GB SSD, x86_64. On the first login check what you
   really got: `uname -m` (the pinned wheels in `requirements.lock` were
   checked for x86_64 only), `python3 --version`, `free -h`, `df -h /`.
2. **A domain** and DNS: an `A` record (and `AAAA` if the VPS has IPv6) of
   `cardtutor.example` pointing at the server. Create it **before**
   provisioning; Caddy requests the certificate as soon as it starts and
   needs the name to resolve to this machine on ports 80 and 443. A wrong
   record just delays the certificate (Caddy retries with backoff), but fix it
   rather than wait.
3. **A Resend account** and a verified sending domain. Add the DNS records
   Resend shows for the domain: SPF (`TXT`), DKIM (`TXT`/`CNAME` as shown) and
   a DMARC record (`TXT` on `_dmarc.cardtutor.example`, start with
   `v=DMARC1; p=none; rua=mailto:<mailbox you read>`). After two weeks of
   clean reports move to `p=quarantine`, then to `p=reject`. Create
   an API key with sending access; it is the SMTP password. Without
   working e-mail nobody can verify an account.
4. **An SSH key pair** on your machine (`ssh-keygen -t ed25519`). The
   provisioning script refuses to harden SSH unless your public key is
   already on the server.
5. **A backup target in the EU, not on this server.** restic supports any
   S3-compatible bucket (choose an EU region) and SFTP. Create the bucket (or
   storage account) and an access key limited to that bucket. Decide where
   you will keep the restic password outside the server (a password manager);
   if it is lost, every backup is unreadable.
6. **Optional but recommended:** a free dead-man check (healthchecks.io style)
   with a 1 hour period and 2 hour grace, and an external uptime monitor
   (see [Monitoring](#monitoring)).
7. **Operator details** in the web repository (`src/site-config.js`) filled
   in; `npm run check:launch` blocks the web deploy otherwise.

Check on the first login, do not assume (these are not verified for the
provider):

- whether the image already ships a firewall or panel-level firewall rules
  (ufw is configured by the script; a provider firewall in front of it must
  also allow 22, 80, 443/tcp and 443/udp);
- whether outbound SMTP on port 587 (and 465) is allowed:
  `timeout 5 bash -c '</dev/tcp/smtp.resend.com/587' && echo open`;
- whether the provider's anti-abuse protection reacts to many concurrent
  outbound requests to shops (a search fans out to every enabled shop); ask
  support before launch;
- IPv6, the time zone (`timedatectl`; the unattended reboot time and the daily
  prune use server local time), and that you can reach the provider's
  emergency console in case SSH breaks.

## Provisioning

`deploy/provision.sh` is run once as root on the fresh server and can be
re-run safely. It:

- updates the system and installs `python3 python3-venv sqlite3 restic ufw
  unattended-upgrades curl rsync` and Caddy from the official Caddy apt
  repository;
- creates the `cardtutor` system user (no login shell, no home) and the
  directories and modes from the layout table;
- creates your admin user with passwordless sudo and copies root's
  `authorized_keys` to it;
- hardens SSH (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`,
  `PermitRootLogin no`) through `/etc/ssh/sshd_config.d/10-cardtutor.conf`,
  validated with `sshd -t` before the reload;
- configures ufw (deny incoming; allow SSH, 80/tcp, 443/tcp, 443/udp),
  unmasks and enables `ufw.service` so the rules load after a reboot, and stops
  if the firewall is not active and enabled afterwards;
- enables unattended security upgrades with an automatic reboot at 04:30 when
  one is required, enables the `apt-daily` and `apt-daily-upgrade` timers that
  run them, and stops if either timer is not enabled;
- limits journald to 500 MB and 14 days;
- installs the systemd units, a Caddy drop-in for `/run/caddy` and the
  Caddyfile (domain filled in, validated, previous file kept as
  `Caddyfile.prev`, then reloaded; restarted instead when the admin socket does
  not exist yet);
- creates `/etc/cardtutor/cardtutor.env` from the template **only if it does
  not exist** (never overwrites), fills in the domain and a generated
  `CZ_MTG_QUOTA_HASH_SECRET`, and lists what is still to fill in;
- leaves `/etc/cardtutor/backup.env.example` next to it (the real
  `backup.env` is yours to create).

It ends with a note when a reboot is pending (`/var/run/reboot-required`): the
kernel in use is outdated until then.

Steps:

```bash
# 1. On your machine: put your key on the server (root login with the password
#    the provider gave you, one time only), and check it works without a password.
ssh-copy-id -i ~/.ssh/id_ed25519.pub root@<server-ip>
ssh -i ~/.ssh/id_ed25519 root@<server-ip> true

# 2. Upload the deploy/ directory of the backend repository (any commit).
git archive HEAD deploy | ssh root@<server-ip> 'mkdir -p /root/cardtutor && tar -x -C /root/cardtutor'

# 3. Provision in an interactive session that stays open until the new login
#    is tested (a one-shot "ssh root@... 'bash ...'" would already be closed).
ssh root@<server-ip>
bash /root/cardtutor/deploy/provision.sh --domain cardtutor.example --admin-user <admin>
# ... leave this session open; in a SECOND terminal: ssh <admin>@<server-ip>
```

The script refuses to start (and changes nothing) when `/root/.ssh/authorized_keys`
is missing or empty, because turning off password login without a key would lock
you out. When it finishes it prints the next steps. **Open a second terminal and
log in as `<admin>` before you close the first session.** Root login is off from
now on.

Before it turns root login off, the script also stops (and changes nothing about
SSH) when sshd has `AllowUsers`, `AllowGroups`, `DenyUsers` or `DenyGroups` set,
because it does not evaluate those lists; ufw allows the port(s) sshd really
listens on, not just 22.

Re-running it later (for example to change the domain or to pick up a changed
Caddyfile) is safe; it never touches an existing `cardtutor.env`. The first run
that moves the Caddy admin API to the unix socket restarts Caddy once (a second
or two); later runs reload it. Root login is
off by then, so re-run it as the admin:
`git archive HEAD deploy | ssh <admin>@<server> 'mkdir -p ~/cardtutor && tar -x -C ~/cardtutor'`,
then `ssh <admin>@<server> 'sudo bash ~/cardtutor/deploy/provision.sh --domain ... --admin-user <admin>'`.

### Outbound DNS (check once per server)

Every shop and Scryfall request opens its connection by host name, and the
connect timeout of the shared HTTP client (`http_client.DEFAULT_TIMEOUT`,
5 s) includes the name lookup. `provision.sh` does not touch DNS, so check how
the server resolves names before launch:

```sh
ls -l /etc/resolv.conf                    # a symlink to /run/systemd/resolve/... or a plain file?
systemctl is-enabled systemd-resolved     # "masked" on some provider images
grep -v '^#' /etc/resolv.conf
```

Some VPS images mask `systemd-resolved` and ship a plain `/etc/resolv.conf`
that lists the provider's resolvers. glibc then asks them in order, waits 5 s
for each (`options timeout:`), and caches nothing: every new connection needs
a fresh lookup, so one slow or dead resolver at the top of the list makes
every shop fail at once with `ConnectTimeout` (see
[Every shop fails at once](#every-shop-fails-at-once-connecttimeout-for-all-hosts)).
Probe each resolver from the server a few times
(`dig +time=2 +tries=1 @<resolver> api.scryfall.com`); drop the ones that do
not answer every time.

Recommended setup: `systemd-resolved` as a local cache that keeps answering
from its cache when every upstream resolver fails (`StaleRetentionSec`,
systemd 254 or newer; Ubuntu 24.04 ships 255):

```sh
sudo cp -a /etc/resolv.conf /etc/resolv.conf.provider.bak
sudo mkdir -p /etc/systemd/resolved.conf.d
sudo tee /etc/systemd/resolved.conf.d/cardtutor.conf >/dev/null <<'EOF'
[Resolve]
# The provider's resolvers, most reliable first; public resolvers last, if you want them.
DNS=<resolver-1> <resolver-2> <resolver-3>
# Keep answering from the cache for up to a day when every upstream resolver fails.
StaleRetentionSec=1d
EOF
sudo systemctl unmask systemd-resolved
sudo systemctl enable --now systemd-resolved
resolvectl status                          # "Global" lists the DNS= servers
resolvectl query api.scryfall.com          # answers through the new resolver
sudo ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf
getent ahosts api.scryfall.com             # glibc now asks 127.0.0.53
sudo systemctl restart cardtutor           # outside a running list search
curl -fsS http://127.0.0.1:8080/v1/health
```

`FallbackDNS=` is used only when no `DNS=` server is known at all, so a public
resolver meant as a last resort belongs at the end of `DNS=`. With ifupdown,
the `dns-nameservers` lines in `/etc/network/interfaces` only matter when the
`resolvconf` package is installed; without it they are inert and can stay.

Rollback: `sudo rm /etc/resolv.conf && sudo cp -a /etc/resolv.conf.provider.bak /etc/resolv.conf`,
`sudo systemctl disable --now systemd-resolved && sudo systemctl mask systemd-resolved`,
`sudo systemctl restart cardtutor`.

## Environment file

All configuration is in `/etc/cardtutor/cardtutor.env` (root:cardtutor 0640),
read by systemd. The template with every variable, grouped as required,
recommended, beta, optional and must-stay-unset, each with a comment and a safe
example value, is [`deploy/cardtutor.env.example`](../deploy/cardtutor.env.example);
the full reference with defaults is the Configuration reference in the README.
Edit with `sudoedit /etc/cardtutor/cardtutor.env`, then
`sudo systemctl restart cardtutor` (the environment is read at start).

File format: `KEY=value` per line, comments on their own lines only (a trailing
`# ...` becomes part of the value), no `export`, no `$` expansion.

Required for production:

- `CZ_MTG_PUBLIC_BASE_URL`: the public origin, e.g. `https://cardtutor.example`
  (http(s) with a host; `cardtutor.cz` without a scheme is rejected). A
  non-loopback host switches on the startup guard below. The app (and so the
  `cz-mtg-compare-web` script and `uvicorn cz_mtg_compare.web.app:app`) refuses
  to start when it is unset or blank.
- `CZ_MTG_DATABASE_URL`: a file database, e.g.
  `sqlite+aiosqlite:////var/lib/cardtutor/app.db` (absolute path, writable
  directory). Postgres stays supported but is unverified.
- `CZ_MTG_SMTP_HOST` and `CZ_MTG_SMTP_FROM` (plus `CZ_MTG_SMTP_USER`,
  `CZ_MTG_SMTP_PASSWORD`, `CZ_MTG_SMTP_PORT`, `CZ_MTG_SMTP_SECURITY` as your
  provider needs). Without them verification and reset mails would only be
  logged. For Resend: host `smtp.resend.com`, user `resend`, the API key as
  password, port 587 with `starttls` (confirm the current values in the Resend
  documentation).
- `CZ_MTG_QUOTA_HASH_SECRET`: long random string, kept stable across restarts.
- `CZ_MTG_COOKIE_SECURE`: leave unset (default `true`) or `true`.
- `CZ_MTG_TRUSTED_PROXIES`: must match the address the proxy connects from
  (see Reverse proxy requirements). With Caddy on the same machine that is
  `127.0.0.1`, the default.
- `CZ_MTG_SCRYFALL_CACHE` and `CZ_MTG_FX_CACHE`: writable directories
  (`/var/cache/cardtutor/scryfall`, `/var/cache/cardtutor/fx`).
- Optional: `CZ_MTG_CONTACT` (URL or e-mail in the `User-Agent` sent to shops;
  default is the project homepage), `CZ_MTG_BETA_FREE_PREMIUM=true` for the open
  beta, `CZ_MTG_MAIL_DAILY_BUDGET` (set it at or below your Resend plan's daily
  limit), Google OAuth variables.

`deploy.sh` refuses to install a release while `cardtutor.env` still contains a
`CHANGE_ME` placeholder.

## Startup guard

When `CZ_MTG_PUBLIC_BASE_URL` is a non-loopback host the app raises
`RuntimeError` at startup, naming every missing item, if the database URL is
unset or in-memory, SMTP is not configured, `CZ_MTG_QUOTA_HASH_SECRET` is unset
while the quota is enabled, or `CZ_MTG_COOKIE_SECURE` is false. It also refuses
any non-empty `CZ_MTG_<SHOP>_USER` / `_PASS` / `_PASSWORD` or Cardmarket credential (`MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET`),
`CZ_MTG_QUOTA_ENABLED=false`, an `http://` `CZ_MTG_PUBLIC_BASE_URL`,
`CZ_MTG_TRUSTED_PROXIES` trusting every peer (`*`, `0.0.0.0/0`, `::/0`), `CZ_MTG_COOKIE_SAMESITE=none` and
`CZ_MTG_DATABASE_ECHO=true` (it logs session ids). It never fires for loopback
base URLs. In production the app also serves no `/docs`, `/redoc` or
`/openapi.json`, and uvicorn sends no `Server` header.

A refused start shows up as a failed `cardtutor.service`; the message naming
every problem is in `journalctl -u cardtutor -n 50`.

Request bodies above `CZ_MTG_MAX_BODY_BYTES` (default 524288) get `413`; the
proxy below caps them first. `422` responses carry only `loc`, `msg` and `type`,
never the submitted values.

### Must stay unset in production

- `CZ_MTG_BILLING_DEV_FAKE` (gives paid plans away; refused for non-loopback
  anyway).
- `CZ_MTG_QUOTA_ENABLED=false` (removes quota, shop and bulk limits).
- Every `CZ_MTG_<SHOP>_USER` / `CZ_MTG_<SHOP>_PASS` and every Cardmarket credential (`MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET`):
  public searches would run under the operator's shop accounts.
- Stripe variables, while payments are off.

## Backups

The database is the only state worth keeping (caches rebuild themselves). The
design: every hour a systemd timer runs `deploy/bin/backup.sh` as root:

1. `sqlite3 app.db ".backup ..."` as the service user: a consistent online copy
   next to the database (WAL mode; never copy `app.db` alone with `cp`). Root
   then copies it into the staging directory as `app-<ts>.db` without following
   links and removes the temporary file; anything but a regular file fails the
   run,
2. `PRAGMA integrity_check` on the copy (anything but `ok` aborts and fails the
   run),
3. `restic backup` of the copy to the repository in `/etc/cardtutor/backup.env`,
4. `restic forget --keep-hourly 48 --keep-daily 30 --keep-weekly 12`; the
   expensive `--prune` (followed by `restic check`) runs once a day, at the
   first run after 03:00 server time,
5. only the last 3 local copies stay in `/var/backups/cardtutor/`,
6. if `BACKUP_HEALTHCHECK_URL` is set, success pings the URL and a failure pings
   `<url>/fail` (healthchecks.io convention).

The timer is `Persistent=true` with a randomized delay, so a missed run happens
after a reboot. The recovery point is therefore at most about one hour of data
(plus the dead-man grace time before you notice a stopped backup).

Until `backup.env` exists the hourly run makes only the local copy, ends
successfully and logs a `WARNING ... LOCAL-ONLY` line: there is then **no
off-server copy** of the database, and the last 3 local copies reach back only
about 3 hours. See [Setting it up](#setting-it-up-once-before-launch). A failing
`cardtutor-backup.service` (`systemctl --failed`) means that a copy, its
integrity check or the upload failed.

### Setting it up (once, before launch)

On the server as `<admin>`:

```bash
# 1. Repository configuration. Pick S3-compatible EU bucket or SFTP; both are
#    documented in the file. The restic password goes into a file (mode 0600).
sudo install -m 0600 -o root -g root /etc/cardtutor/backup.env.example /etc/cardtutor/backup.env
sudo install -m 0600 -o root -g root /dev/null /etc/cardtutor/restic-password
sudoedit /etc/cardtutor/restic-password       # one line: a long random password
sudoedit /etc/cardtutor/backup.env            # repository, credentials, dead-man URL

# 2. Store the restic password OUTSIDE the server now (password manager).
#    Lost password = every backup unreadable.

# 3. Initialise the repository, once.
sudo bash -c 'set -a; . /etc/cardtutor/backup.env; set +a; restic init'
```

The timer is enabled by the first deploy (the database does not exist before
it). After the first deploy run one backup by hand and check it:

```bash
sudo /opt/cardtutor/current/deploy/bin/backup.sh
sudo bash -c 'set -a; . /etc/cardtutor/backup.env; set +a; restic snapshots'
systemctl list-timers cardtutor-backup.timer
journalctl -u cardtutor-backup -n 20 --no-pager
```

Until `/etc/cardtutor/backup.env` exists, a deploy makes a **local-only** copy
before migrating and says so loudly. That is not an off-server backup; do not
launch like that.

Storage options (no choice is made here): any S3-compatible bucket in an EU
region (set `RESTIC_REPOSITORY=s3:https://<endpoint>/<bucket>` and the
`AWS_*` keys), or an SFTP server (`RESTIC_REPOSITORY=sftp:<user>@<host>:/<path>`
with a passwordless key for root). Create a key that can only touch that
bucket or path. Backups contain personal data (e-mail addresses, password
hashes): keep the bucket private and in the EU.

## First deploy

Backend, from your machine, in a clean checkout of the backend repository:

```bash
deploy/bin/deploy.sh <admin>@cardtutor.example
```

(or a specific tag/commit as the second argument; the working tree must be clean).
`deploy.sh` runs `git archive` for the commit, streams it over ssh into a temp
directory on the server, and runs the `remote-install.sh` of that commit with
`sudo`. On the server that script:

1. unpacks into `/opt/cardtutor/releases/<release-id>/`, creates a `.venv`
   with `python3 -m venv`, installs `requirements.lock` with
   `--require-hashes --only-binary :all:` and then the project with
   `--no-deps --no-build-isolation --no-index` (commands in
   [Running notes](#running-notes));
2. makes a pre-migration backup (restic if configured, otherwise a local
   copy; none on the very first deploy because no database exists yet);
3. installs changed systemd units, switches `/opt/cardtutor/current` atomically
   and restarts `cardtutor` (its `ExecStartPre` runs `alembic upgrade head`,
   which creates the database on a fresh server);
4. checks `curl http://127.0.0.1:8080/v1/health` with retries; on failure it
   switches back to the previous release, restarts, prints the journal tail
   and exits non-zero;
5. keeps the last 5 releases and deletes older ones;
6. prints a `WARNING` (the deploy still succeeds) when ufw is not active or not
   enabled, or an apt timer is not enabled.

Web, from your machine, in a clean checkout of the web repository (the web
repository is private; the server never needs access to it):

```bash
scripts/deploy.sh <admin>@cardtutor.example
```

It runs `npm ci`, `npm run build`, `npm test`, `npm run check` and
`npm run check:launch` (all must pass) and uploads the built `dist/`
(pages in both languages, scripts, CSS) to `/var/www/cardtutor/releases/<release-id>/`,
then switches `/var/www/cardtutor/current` atomically. Never ship
`src/` (its pages are unrendered templates), `node_modules/` or `server.mjs` (the dev server is
never run in production).

Then verify from your machine:

```bash
curl -fsS https://cardtutor.example/v1/health          # {"status": ...}
curl -sI https://cardtutor.example/ | head -20         # 200, security headers, no Server header
curl -s -o /dev/null -w '%{http_code}\n' https://cardtutor.example/nonexistent   # 404
curl -s -o /dev/null -w '%{http_code}\n' https://cardtutor.example/docs          # 404 (never proxied)
```

and in a browser: sign up with a real address, receive the verification mail,
log in, run a search, run a list search (the progress bar must advance while
the search runs, not jump at the end).

## Routine deploy

```bash
# backend repo
git switch main && git pull
deploy/bin/deploy.sh <admin>@cardtutor.example            # or: ... <tag-or-commit>

# web repo
git switch main && git pull
scripts/deploy.sh <admin>@cardtutor.example
```

A backend deploy restarts the service: in-flight requests end and the in-memory
state (rate limits, circuit breaker, caches, e-mail caps) starts empty, so
deploy at quiet hours. The first deploy of a release with the `__Host-` cookie
names logs everyone out once (existing session ids are rehashed by migration
`0009`); that is irrelevant on a fresh database.

Watch the output: it prints the release id, the pre-migration copy, and whether
the health check passed.

## Rollback

**Live database commands always run as `cardtutor`** (`sudo -u cardtutor sqlite3 ...`,
also with `-readonly`). Opening the WAL database as root creates root-owned
`app.db-wal`/`app.db-shm` files when they are absent (a read-only connection cannot
remove them again), and the service then cannot write. Backup copies under
`/var/backups/cardtutor` are self-contained files and can be read as root.

### Code (backend)

Automatic: a failed health check after a deploy switches back to the previous
release by itself. Before every deploy `remote-install.sh` runs `backup.sh --wait` (it waits for a
running hourly backup instead of reusing that run's older copy) and keeps the pre-migration
copy of the database in `/var/backups/cardtutor/pre-deploy/<release-id>.db`
(the last 5 deploys). If the failed release changed the Alembic revision or the
schema itself (a migration that failed halfway changes tables without changing
the revision; SQLite DDL is not transactional under Alembic), the
switch back also restores that copy (`restore.sh --file ... --apply`), because
the older code cannot start on the newer schema. The failed release never
passed its health check, so at most the writes of those few seconds are lost;
the migrated database is kept as `app.db.pre-restore-<timestamp>`.

Manual, when the new release started fine but misbehaves:

```bash
ls -1 /opt/cardtutor/releases                      # newest last; "current" shows the active one
readlink /opt/cardtutor/current
sudo ln -sfn /opt/cardtutor/releases/<older-release-id> /opt/cardtutor/current.new
sudo mv -T /opt/cardtutor/current.new /opt/cardtutor/current
sudo systemctl restart cardtutor
curl -fsS http://127.0.0.1:8080/v1/health
```

**Migrations are not rolled back.** `alembic upgrade head` ran when the newer
release started. If that release added a migration, the database is now at a
schema the older code does not know, and the older release's `alembic upgrade
head` (in `ExecStartPre`) fails with a message about a revision it cannot find,
so the service does not start. To check before switching back:

```bash
sudo -u cardtutor sqlite3 -readonly /var/lib/cardtutor/app.db 'select version_num from alembic_version'
sudo bash -c 'set -a; . /etc/cardtutor/cardtutor.env; set +a; cd /opt/cardtutor/releases/<older-release-id> && .venv/bin/alembic heads'
```

Same revision: the schema did not change, switching back is safe. Different:
restore the database from the **pre-migration copy** of that deploy
(`/var/backups/cardtutor/pre-deploy/<release-id>.db`, printed by the deploy;
the restic snapshot taken right before the deploy has the same content) together
with the older release, accepting that everything written since the deploy is lost.

### Database

```bash
# list snapshots (hourly for 48 h, daily for 30 days, weekly for 12 weeks)
sudo /opt/cardtutor/current/deploy/bin/restore.sh --list

# restore a snapshot to a scratch path only (drill; the live database is not touched)
sudo /opt/cardtutor/current/deploy/bin/restore.sh --snapshot <id>

# replace the live database: stops the service, moves app.db (+wal/shm) aside
# as app.db.pre-restore-<timestamp>, installs the restored file (cardtutor,
# 0640), starts the service, checks /v1/health
sudo /opt/cardtutor/current/deploy/bin/restore.sh --snapshot <id> --apply
# from a local copy instead of restic:
sudo /opt/cardtutor/current/deploy/bin/restore.sh --file /var/backups/cardtutor/latest.db --apply
```

Without `--snapshot` the latest snapshot is used. `--apply` runs
`PRAGMA integrity_check` on the restored file before it stops anything. Delete
the `.pre-restore-*` files once you are sure. Restoring the database also
resets what users did after that snapshot (signups, password changes, searches):
decide whether to tell them.

### Web

```bash
ls -1 /var/www/cardtutor/releases
sudo ln -sfn /var/www/cardtutor/releases/<older-release-id> /var/www/cardtutor/current.new
sudo mv -T /var/www/cardtutor/current.new /var/www/cardtutor/current
```

No restart is needed; Caddy follows the symlink. Check that the web and backend
releases are compatible (the web reads fields the backend returns).

## Restore drill

A backup you have never restored is a hope, not a backup. **Do the drill once
before launch and then monthly.** Put a recurring reminder in your calendar.

1. On the server, restore the latest snapshot to a scratch path (no `--apply`):

   ```bash
   sudo /opt/cardtutor/current/deploy/bin/restore.sh
   ```

   It prints the path, size, number of tables and Alembic revision, and runs
   `PRAGMA integrity_check`.
2. Look at the data: `sudo sqlite3 -readonly <path> 'select count(*) from users;'`,
   and compare with `sudo -u cardtutor sqlite3 -readonly /var/lib/cardtutor/app.db 'select count(*) from users;'`
   (the restored one may lag by up to an hour).
3. Check the repository itself: `sudo bash -c 'set -a; . /etc/cardtutor/backup.env; set +a; restic check'`.
4. **Once**, from a different machine (your laptop): install restic, export the
   repository variables and password from your password manager, and run
   `restic snapshots` and `restic dump latest /app.db > /tmp/drill.db`. This
   proves the credentials and the password survive the loss of the server, which
   is the situation the backup exists for.
5. Remove the scratch copy (`rm -rf` the directory the script printed) and note
   the date of the drill.

Time it. The recovery time you measured is the number to expect in an incident.

## Monitoring

The server does not alert you by itself; set up these three things before launch.

1. **External uptime check** of `https://cardtutor.example/v1/health`, every
   1 to 5 minutes, alerting by e-mail or phone (UptimeRobot, Better Stack or
   similar). `/v1/health` answers `200` only when the process is up and the database
   can read a row of the `users` table within 2 seconds; otherwise `503`, so a
   missing schema, a corrupt file or an unreachable database raises the alert
   (a full disk or a read-only file system is not detected by a read). Add a second check on
   `https://cardtutor.example/` (expect `200` and a word from the page) so a
   broken web release or Caddy outage is also caught. Because the check comes
   from outside, it also catches an expired certificate or a closed port.
2. **Backup dead-man ping**: set `BACKUP_HEALTHCHECK_URL` in
   `/etc/cardtutor/backup.env` (period 1 hour, grace 2 hours). It alerts when
   backups fail (`/fail` ping) or silently stop (no ping at all, for example the
   timer is dead or the server is down). A failing `cardtutor-backup.service`
   (`systemctl --failed`) means there is no off-server copy, see
   [Setting it up](#setting-it-up-once-before-launch).
3. **Disk space**: the database, caches, journal, logs, releases and backup
   staging share 15 GB. Check monthly (and after an incident):

   ```bash
   df -h /
   sudo du -sh /var/lib/cardtutor /var/cache/cardtutor /var/backups/cardtutor /var/log/caddy /opt/cardtutor /var/www/cardtutor
   journalctl --disk-usage
   ```

   Scryfall cache files older than 30 days (printings: 7; cards: 365) are deleted
   by the daily maintenance pass, but the cache still grows with distinct cards
   searched: watch `/var/cache/cardtutor/scryfall`. If the provider's panel
   offers disk or CPU graphs or alerts, switch them on (not verified).

Where to look:

| What | Where |
|---|---|
| Backend log | `journalctl -u cardtutor -f` (and `-n 200 --no-pager`) |
| Backup runs | `journalctl -u cardtutor-backup` ; `systemctl list-timers cardtutor-backup.timer` |
| Caddy service log (certificates, config) | `journalctl -u caddy` |
| Caddy access log (JSON, one line per request) | `/var/log/caddy/cardtutor.access.log` (`sudo jq . ` or `sudo tail -f`) |
| Unattended upgrades | `/var/log/unattended-upgrades/` ; `/var/run/reboot-required` exists when a reboot is pending |
| Service state | `systemctl status cardtutor caddy` |

Product numbers (signups, searches, top cards) come from the database, see
[Running notes](#running-notes).

## OS maintenance

- **Security updates** install automatically every day (unattended-upgrades,
  security pocket of Ubuntu only). When an update needs a reboot the server
  reboots by itself at **04:30 server time**. `cardtutor`, `caddy` and the
  backup timer are enabled systemd units and come back on their own; the
  database survives a clean or unclean stop (WAL). The in-memory state starts
  empty after a reboot, which is harmless.
- **Check monthly** that the updates and the firewall are really on:

  ```bash
  systemctl is-enabled ufw apt-daily.timer apt-daily-upgrade.timer   # three times "enabled"
  sudo ufw status verbose                                            # "Status: active"
  ls /var/log/unattended-upgrades/                                   # recent log files
  uname -r                                                           # older than the installed kernel: reboot
  ```
- **Caddy** comes from its own apt repository, which is not part of the security
  pocket, so it is **not** upgraded automatically. Run `sudo apt update && sudo
  apt upgrade` monthly (it restarts nothing unexpected; Caddy reloads), and
  after a Caddy security announcement.
- **Certificates** renew by themselves (Caddy, Let's Encrypt, about 30 days
  before expiry). Nothing to do as long as ports 80 and 443 stay reachable and
  the DNS record stays correct. The external uptime check catches a failure.
- **Python dependencies** are pinned with their hashes in `requirements.lock`
  and change only through a deploy. Regenerate the lock
  ([Running notes](#running-notes)) when `pyproject.toml` dependencies change and
  after security advisories for a pinned package.
- **Ubuntu 24.04** is supported until 2029 (standard security maintenance);
  plan the next LTS before then.
- After a manual reboot or a kernel update check: `systemctl is-active
  cardtutor caddy`, `curl -fsS http://127.0.0.1:8080/v1/health`.

## Log retention

Operator's chosen retention: **14 days** for journald and for Caddy access
logs. The privacy policy only promises "as long as needed for operation and
security"; 14 days is the number set here.

| Log | Where it is set | Detail |
|---|---|---|
| journald (backend, Caddy service, SSH, backups) | `/etc/systemd/journald.conf.d/10-cardtutor.conf` | `MaxRetentionSec=14day`, `SystemMaxUse=500M` |
| Caddy access log | `roll_keep_for 336h` in the `log` block of `/etc/caddy/Caddyfile` | rotated files older than 14 days are deleted; `roll_size 10MiB`, `roll_keep 50` |

Caveat for the access log: Caddy rotates by size only, and it deletes aged files
when it rotates. With very little traffic the active file may hold lines older
than 14 days until it reaches 10 MiB. At the traffic levels of the beta that is
a few days at most; if you need a hard guarantee, truncate by hand now and then
(`sudo systemctl reload caddy` does not rotate; deleting the file requires a
Caddy restart) or add a logrotate rule of your own.

The access log never contains the one-time token of e-mail links (`token` query
parameter is deleted), the `code` and `state` parameters of the Google sign-in
callback, nor the `Referer` header. The backend writes no per-request lines to
the journal. Application data has its own
retention, enforced by the app's maintenance pass (below). Backups keep hourly
copies for 48 hours, daily for 30 days and weekly for 12 weeks, so deleted
accounts survive in old backups for up to 12 weeks; mention that if you promise
deletion times.

## Secrets rotation

| Secret | Where | Effect and procedure |
|---|---|---|
| `CZ_MTG_QUOTA_HASH_SECRET` | `cardtutor.env` | Used to HMAC client addresses for the anonymous daily quota and the per-address signup and feedback caps. Rotating it **resets anonymous quota counting**: every visitor looks like a new one, so everyone gets a fresh allowance for the current day. Accounts, sessions and passwords are not affected. Generate with `openssl rand -hex 32`, `sudoedit`, `sudo systemctl restart cardtutor`. Never run without it in production (the guard refuses). Keep it stable otherwise; rotate on suspected leak. |
| SMTP password (Resend API key) | `cardtutor.env` | Create a new key in Resend, put it in `CZ_MTG_SMTP_PASSWORD`, restart, send a test signup, then delete the old key in Resend. |
| restic password | `/etc/cardtutor/restic-password` and your password manager | **Losing it loses every backup.** Rotate without re-encrypting data: `restic key add` (new password), update the file and your password manager, then `restic key remove <old-id>` (list with `restic key list`). Do it with the `backup.env` loaded as in the restore drill. |
| Storage keys (`AWS_*`, SFTP key) | `backup.env` | Create a new key, update `backup.env`, run one backup by hand, revoke the old key. |
| Dead-man URL | `backup.env` | Regenerate in the monitoring service when it leaks. |
| Google OAuth client secret, GitHub feedback token | `cardtutor.env` (if used) | Rotate at the provider, update, restart. |
| SSH keys | `/home/<admin>/.ssh/authorized_keys` | Add the new key first, test it in a second terminal, then remove the old line. |

Rotating anything in `cardtutor.env` needs `sudo systemctl restart cardtutor`.

### Leftover copies

Copies of secrets and data outlive the reason they were made: editor backups of
the env files, `app.db.pre-restore-*` next to the database, old upload
directories of `deploy/`. Find them with

```bash
sudo find /etc/cardtutor /var/lib/cardtutor /root /home -maxdepth 3 \( -name '*.bak' -o -name '*~' -o -name 'app.db.pre-restore-*' -o -name '*.env.*' \)
```

delete them (the `*.env.example` templates the search also lists are not
copies), and rotate any secret that was in one.

## Incident playbooks

First look, in every incident: `systemctl status cardtutor caddy`, `journalctl
-u cardtutor -n 100 --no-pager`, `df -h /`, `curl -fsS http://127.0.0.1:8080/v1/health`.

### Backend down (uptime alert, 502 from Caddy)

1. `systemctl status cardtutor`. If `failed`, read `journalctl -u cardtutor -n 100 --no-pager`.
2. Typical causes:
   - the startup guard refused the configuration (the message names every
     problem): fix `cardtutor.env`, restart;
   - the migration in `ExecStartPre` failed (after a deploy or a rollback to
     older code on a migrated database): see [Rollback](#rollback);
   - disk full (see the disk playbook), or the database file is not writable by
     `cardtutor` (`ls -l /var/lib/cardtutor`);
   - the start limit was hit (5 failures in 5 minutes): after fixing the cause
     `sudo systemctl reset-failed cardtutor && sudo systemctl start cardtutor`;
   - out of memory (`journalctl -k | grep -i oom`): the unit has a ceiling
     (`MemoryMax=1400M`, no swap); above it the kernel stops this unit only and
     systemd starts it again with empty in-memory state. Look at what ran
     concurrently, see "Memory" in [Running notes](#running-notes).
3. If it follows a deploy: roll back (code), see above.
4. If the database is corrupt (`sudo -u cardtutor sqlite3 -readonly /var/lib/cardtutor/app.db 'pragma integrity_check'`
   is not `ok`): restore with `restore.sh --apply`.
5. Caddy itself: `journalctl -u caddy -n 50`; `sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile`.

### A shop blocks our traffic or returns 429/403

Symptoms: one shop is missing from results, `shop_status` shows it as not
answering, the log shows repeated failures for that host. The per-shop circuit
breaker opens after 3 consecutive failures and skips the shop for 15 minutes
(`CZ_MTG_SHOP_FAILURE_THRESHOLD`, `CZ_MTG_SHOP_COOLDOWN_S`), then probes it once.

1. Confirm from the server (one request, not a loop): `curl -sI -A 'curl' https://<shop-host>/`.
   A block that only hits the server's address (works from your laptop, not from
   the VPS) means the provider's IP range or our rate is blocked.
2. Reduce pressure: raise the minimum interval between requests per host
   (`CZ_MTG_HOST_MIN_INTERVAL=<host>=1`), lower `CZ_MTG_OPTIMIZE_CONCURRENCY`,
   lower the rate limits (`CZ_MTG_RATE_*`), restart.
3. Take the shop out while you sort it out: `CZ_MTG_DISABLED_SHOPS=<id>`, restart.
4. Make sure `CZ_MTG_CONTACT` points to a page or mailbox the shop can use to
   reach you (it is in the `User-Agent`); contact the shop. Respect a refusal.
5. If many shops block at once, the provider's anti-abuse may be reacting to the
   fan-out: contact the provider's support.

### Every shop fails at once (`ConnectTimeout` for all hosts)

Symptoms: within a few seconds the log shows `adapter <id> failed:
ConnectTimeout` (or `ConnectError`) for every shop and `scryfall ... failed:
ConnectTimeout`, while inbound traffic (SSH, the site itself) works. That is
the server's own outbound network or DNS, not the shops.

What the backend does on its own (details in `docs/dev/architecture.md`,
"Circuit breaker", and `docs/dev/decklist-and-optimizer.md`): in a search over
two or more shops, transport failures are not counted against a shop when no
shop of that search answered, so the breakers do not open for 15 minutes; a
list search asks once more, for each card a shop failed on, when that shop
answered for another card of the same list; the result's `shop_status` names
the shops that still did not answer.

Limit: the HTTP client keeps idle connections open for a few seconds, so
during a DNS-only outage the shops with an open connection may keep
answering while the others fail to connect. Those failures then count, and
the breakers of the affected shops can stay open for the cooldown (15
minutes, or until `sudo systemctl restart cardtutor`). A local DNS cache that
serves stale answers (see [Outbound DNS](#outbound-dns-check-once-per-server))
prevents exactly this case.

1. DNS first: `time getent ahosts api.scryfall.com`; with `systemd-resolved`
   also `resolvectl status` and `resolvectl statistics`; probe each resolver
   with `dig +time=2 +tries=1 @<resolver> api.scryfall.com`. A resolver that
   does not answer within a second or two is the usual cause; see
   [Outbound DNS](#outbound-dns-check-once-per-server).
2. Then routing, per address family: `ping -c3 <gateway>`,
   `curl -4 -sS -o /dev/null -w '%{http_code}\n' https://api.scryfall.com/`
   and the same with `-6`.
3. If it persists, contact the provider. Nothing in the application needs a
   restart once the network is back.

### SMTP failing (nobody receives verification or reset mails)

1. `journalctl -u cardtutor --since '1 hour ago' | grep -i -E 'mail|smtp'`.
2. Check Resend's dashboard: API key valid, domain verified, SPF/DKIM/DMARC
   green, plan limit not reached. Is `CZ_MTG_MAIL_DAILY_BUDGET` spent? Then
   signup answers `503 signup temporarily unavailable` and other mail is
   silently skipped until UTC midnight or a restart (the counter is in memory).
3. Network: `timeout 5 bash -c '</dev/tcp/smtp.resend.com/587' && echo open`
   and `openssl s_client -starttls smtp -connect smtp.resend.com:587 </dev/null`.
   If the provider blocks the port, try 465 with `CZ_MTG_SMTP_SECURITY=ssl`, or
   ask the provider to unblock it.
4. After a credential change: `sudo systemctl restart cardtutor`.
5. Users who never got a mail can request a new one from the sign-in page.

### Disk full

Symptoms: errors about the database being unable to write, failed backups,
failed deploys.

1. `df -h /` then `sudo du -xh --max-depth=2 / 2>/dev/null | sort -h | tail -20`.
2. Cheap wins, in this order: `sudo journalctl --vacuum-time=7d`;
   old releases (`ls /opt/cardtutor/releases /var/www/cardtutor/releases`, delete
   all but the current and previous with `sudo rm -rf`); `.pre-restore-*` files
   in `/var/lib/cardtutor`; `sudo apt clean`; old local backups and
   `restore-*` scratch directories in `/var/backups/cardtutor`; rotated
   Caddy logs; the Scryfall cache (`/var/cache/cardtutor/scryfall`, safe to
   delete, it refills).
3. `sudo systemctl restart cardtutor` once there is space; check the next
   backup succeeds.
4. If the database itself is the problem, the provider can add disk; do not
   delete `app.db*`.

### Suspected compromise

1. **Isolate.** Cut access but keep the evidence: `sudo ufw default deny incoming`
   then allow only your own address (`sudo ufw allow from <your-ip> to any port 22`)
   and delete the 80/443 rules, or power the network off from the provider panel.
   Do not reboot or delete anything yet.
2. **Preserve.** Copy `/var/log/caddy/`, `journalctl --no-pager > journal.txt`,
   `last -a`, `/var/log/auth.log`, `/home/<admin>/.ssh/authorized_keys` and a
   copy of the database off the machine. If the provider can snapshot the disk,
   take one.
3. **Decide the blast radius.** The server holds password hashes (Argon2),
   e-mail addresses, search history, session ids (stored hashed) and every
   secret in `cardtutor.env` and `backup.env`.
4. **Rotate everything** from a clean machine: Resend API key, restic password
   and storage keys (the attacker could delete backups: check the repository and
   use a bucket policy that disallows deletion if the provider offers it),
   `CZ_MTG_QUOTA_HASH_SECRET`, Google OAuth secret, GitHub token, dead-man URL,
   SSH keys, provider panel password.
5. **Rebuild instead of cleaning.** Order a fresh VPS (or reinstall), run
   [Provisioning](#provisioning), fill a new `cardtutor.env` with the new
   secrets, and restore the database from a snapshot taken **before** the
   compromise (`restore.sh --list`; hourly for 48 hours, then daily). Deploy
   backend and web. Point DNS at the new machine.
6. **Invalidate sessions** (the restore may bring back old ones):
   `sudo -u cardtutor sqlite3 /var/lib/cardtutor/app.db 'delete from sessions;'` with the
   service stopped, and consider forcing password resets.
7. **Tell people.** If personal data may have been exposed, a notification duty
   towards the supervisory authority (in the Czech Republic the Office for
   Personal Data Protection) and the affected users can apply, in general within
   72 hours of becoming aware. Check with a lawyer; this runbook is not legal
   advice.

## Reverse proxy requirements

The repository's Caddyfile ([`deploy/caddy/Caddyfile`](../deploy/caddy/Caddyfile))
implements all of these. If you ever use another proxy, it must too.

- Serve the web files and `/v1` from the same origin. There is no CORS.
- The proxy must dial `127.0.0.1`, not `localhost` (which can resolve to `::1`),
  and `CZ_MTG_TRUSTED_PROXIES` must match that peer address. Otherwise every
  visitor shares one anonymous quota and one rate-limit bucket.
- Rewrite the `/verify` and `/reset` paths used in e-mail links to `/auth.html`
  (keeping the query string); internal rewrites, not redirects.
- Disable response buffering and compression for
  `/v1/decklists/optimize/stream` (NDJSON progress events).
- Forward **only** `/v1/*` to the backend (so nothing else, such as `/docs`, is
  reachable even if enabled), cap request bodies (`request_body max_size 512KB`
  on both `/v1` handlers), and set the security headers (HSTS, CSP, `X-Frame-Options`,
  `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`, no `Server`).
- `Cache-Control: public, max-age=31536000, immutable` for existing files in `/assets/<version>/` (the web build changes the address with the content) and `no-cache` for every other static response (`/`, the rewritten `/verify`, `/reset` and a missing file in `/assets/` included); `encode zstd gzip` for the
  static files and for `/v1/*` except the stream; unknown paths return `404.html`
  with status 404.
- Do not log the `token` query parameter of the e-mail links, the `code` and
  `state` parameters of the Google sign-in callback, nor the `Referer` header
  (the access log filter deletes them).
- Do not expose the proxy's admin interface on a TCP port: Caddy's listens on
  the unix socket `/run/caddy/admin.sock`.
- Copy the built `dist/`, not `src/` (unrendered page templates, style sources);
  `scripts/deploy.sh` in the web repository does this.

Caddy replaces any client-sent `X-Forwarded-For` for untrusted peers, which is
what the rate limiter relies on. Keep `CZ_MTG_TRUSTED_PROXIES=127.0.0.1` (the
default) with this setup, and run uvicorn bound to `127.0.0.1` only.

### Caddy admin socket

The admin API can replace the whole configuration, so only the `caddy` user (and
root) can reach it. Check after provisioning or a Caddy upgrade:

```bash
sudo ls -ld /run/caddy                        # drwxr-x--- caddy caddy
curl -s -m 2 http://127.0.0.1:2019/config/    # must fail: nothing listens there
sudo systemctl reload caddy                   # must succeed
```

Rollback, when Caddy does not come up or cannot be reloaded:

```bash
sudo cp /etc/caddy/Caddyfile.prev /etc/caddy/Caddyfile && sudo systemctl restart caddy
```

## Running notes

- The unit runs `.venv/bin/cz-mtg-compare-web --host 127.0.0.1 --port 8080`.
  Never run `scripts/dev_web.py` in production.
- `alembic upgrade head` runs before every start (`ExecStartPre`). Start
  production on a fresh database (not a copy of a development one).
- Install order for a release, as `remote-install.sh` does it:

  ```bash
  pip install --require-hashes --only-binary :all: -r requirements.lock
  pip install --no-deps --no-build-isolation --no-index '.[web]'
  ```

  Every file pip installs must match a hash in the lock, and the build backend
  (hatchling) comes from the lock as well.
- `requirements.lock` is written by `uv` from `pyproject.toml` (extras `web` and
  `dev`, all platforms); never edit it by hand. Regenerate it from the repository
  root whenever the dependencies change:

  ```bash
  uv pip compile pyproject.toml --extra web --extra dev --universal --python-version 3.12 --only-binary :all: --generate-hashes -o requirements.lock
  ```

  Versions already in the file are kept. To bump one package add
  `--upgrade-package <name>` and read the diff. The lock includes development
  packages (pytest and others), which only costs disk.
- The SQLite file runs in WAL mode: back it up with `sqlite3 app.db ".backup ..."`
  (the backup script does) or copy the `-wal` file together with it.
- A maintenance pass runs at startup and every 24 hours: search history older
  than 90 days, anonymous quota rows, expired sessions, used or expired tokens
  older than 7 days, and accounts that never verified their e-mail and have no
  Google sign-in (older than 7 days) are deleted. The daily pass (not the one at startup) also prunes
  old Scryfall cache files.
- Memory: one process on a 2 GB machine, capped by the unit (`MemoryMax=1400M`,
  `MemorySwapMax=0`). Before changing the cap read
  `systemctl show cardtutor -p MemoryPeak`; a cap set too low turns into
  restarts. If a bulk search load gets the service killed, lower
  `CZ_MTG_OPTIMIZE_CONCURRENCY` and `CZ_MTG_MAX_UNIQUE_CARDS`.

### Product statistics

`scripts/beta_stats.py` prints beta numbers (new and verified accounts, active
users, card and list searches, top cards, feedback) straight from the database.
Run it as the OS user that runs the service, from a release directory with the
service's environment (the script needs `src` on the path; with the installed
venv a plain `python` works too):

```bash
cd /opt/cardtutor/current
sudo -u cardtutor env CZ_MTG_DATABASE_URL=sqlite+aiosqlite:////var/lib/cardtutor/app.db \
    PYTHONPATH=src .venv/bin/python scripts/beta_stats.py [--days 14] [--json]
```

It opens a SQLite file read-only (no pragmas, no writes, no `-wal` / `-shm`
files created by the script) and prints counts and card names only. Anonymous
usage rows are pruned after about 2 days, so the anonymous columns only cover
those.

## Pre-launch checklist

Server and deploy:

- [ ] DNS `A`/`AAAA` for the domain point at the server; `https://cardtutor.example`
      loads with a valid certificate; `http://` redirects to `https://`.
- [ ] Provisioned; you can log in as `<admin>`; root and password logins are
      refused (`ssh root@... ` fails); `sudo ufw status` shows only SSH, 80, 443/tcp, 443/udp.
- [ ] `ufw`, `apt-daily.timer` and `apt-daily-upgrade.timer` are enabled
      ([OS maintenance](#os-maintenance)); the [Caddy admin socket](#caddy-admin-socket)
      checks pass.
- [ ] Checked on the first login: architecture x86_64, outbound SMTP port open,
      the provider's firewall and anti-abuse understood, emergency console works.
- [ ] `cardtutor.env` has no `CHANGE_ME`; `CZ_MTG_PUBLIC_BASE_URL` is the https
      origin; none of the must-stay-unset variables is set; the service starts
      (the guard is satisfied).
- [ ] `CZ_MTG_BETA_FREE_PREMIUM=true` for the open beta; payments off.
- [ ] Backend and web deployed; `/v1/health` returns OK; `/docs` and
      `/openapi.json` return 404; no `Server` header; security headers present;
      `/verify?token=x` and `/reset?token=x` show the auth page (not a redirect).
- [ ] The stream works through Caddy: a list search shows progress while it runs.
- [ ] Sign up with a real address: the verification mail arrives (not in spam;
      SPF/DKIM/DMARC pass), the link verifies the account, password reset works.
- [ ] Reminder set to tighten DMARC to `p=quarantine` after two weeks of clean
      reports, then `p=reject`.
- [ ] Operator details in `src/site-config.js` real (`npm run check:launch` passed
      in the web deploy), legal pages reviewed by you.

Backups and monitoring:

- [ ] `backup.env` configured, restic repository initialised, **restic password
      stored outside the server**.
- [ ] One backup ran by hand and the hourly timer is active (`systemctl list-timers`).
- [ ] **Restore drill done**, including the restore from a second machine, and
      timed.
- [ ] Dead-man ping set up and seen working (and its alert tested once).
- [ ] External uptime monitor on `/v1/health` and on `/`, alerts reach you.
- [ ] You know where the logs are and that retention is 14 days.

Cookies and sessions:

- [ ] Session and CSRF cookies use `__Host-` names on the first production
      deploy. Switching to those names logs everyone out once; on a fresh
      database nobody is logged in yet, so this is irrelevant for the launch.

Afterwards, monthly: the restore drill, `apt upgrade` (Caddy), disk space check,
a look at `restic snapshots` and the failed units (`systemctl --failed`).
