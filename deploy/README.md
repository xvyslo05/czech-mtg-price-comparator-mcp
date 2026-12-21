# deploy/

Everything needed to run Card Tutor on one Ubuntu 24.04 VPS. The full
step-by-step runbook is [`docs/production.md`](../docs/production.md); start
there.

| File | What it is | Runs where |
|---|---|---|
| `provision.sh` | One-time (re-runnable) server setup: packages, Caddy, users, directories, firewall (unit enabled), SSH hardening, unattended upgrades (apt timers enabled), journald limits, units, Caddy drop-in for the admin socket, Caddyfile, env template. Uses the files next to it, so upload this whole directory first. | server, as root |
| `bin/deploy.sh` | `deploy.sh <ssh-target> [git-ref]`: clean-tree check, `git archive`, upload over ssh, remote install. | developer machine |
| `bin/remote-install.sh` | Server half of a deploy: venv from the hash-locked `requirements.lock`, pre-migration backup, atomic switch, restart, health check, automatic switch-back, keep 5 releases, warnings when the firewall or apt timers are off. Streamed to the server by `deploy.sh`. | server, as root |
| `bin/backup.sh` | Online-safe SQLite copy, integrity check, restic upload, retention, dead-man ping. | server, as root (timer) |
| `bin/restore.sh` | Restore a snapshot to a scratch path (restore drill) or, with `--apply`, replace the live database. | server, as root |
| `systemd/cardtutor.service` | The single uvicorn process on `127.0.0.1:8080`, sandboxed, with a memory ceiling. | server |
| `systemd/cardtutor-backup.service`, `.timer` | Hourly backup. | server |
| `caddy/Caddyfile` | Static web + `/v1/*` proxy, headers, access log, admin API on a unix socket. `provision.sh` fills in the domain. | server |
| `cardtutor.env.example` | Every production variable, grouped. Becomes `/etc/cardtutor/cardtutor.env`. | server |
| `backup.env.example` | restic repository, credentials, dead-man URL. Becomes `/etc/cardtutor/backup.env`. | server |

Every script has `--help`. No secret, host name or address lives in this
directory; `cardtutor.example` is a placeholder domain.
