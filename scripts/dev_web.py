"""Migrate a local development database and start the loopback web server."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    venv_python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not venv_python.is_file():
        raise SystemExit(f"Missing project virtualenv Python: {venv_python}. Create the venv and install the web extra first.")
    local = ROOT / ".local"
    local.mkdir(exist_ok=True)
    env = os.environ.copy()
    custom_database = "CZ_MTG_DATABASE_URL" in env
    env.setdefault("CZ_MTG_DATABASE_URL", f"sqlite+aiosqlite:///{local / 'web.sqlite3'}")
    env.setdefault("CZ_MTG_COOKIE_SECURE", "false")
    env.setdefault("CZ_MTG_PUBLIC_BASE_URL", "http://127.0.0.1:5173")
    env.setdefault("CZ_MTG_FX_CACHE", str(local / "cache"))
    if not env.get("CZ_MTG_STRIPE_SECRET_KEY"):
        # Fake billing (paid plans without payment); the backend refuses it
        # unless CZ_MTG_PUBLIC_BASE_URL is a loopback host.
        env.setdefault("CZ_MTG_BILLING_DEV_FAKE", "true")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), env.get("PYTHONPATH", "")]))
    if custom_database:
        print("Using explicit CZ_MTG_DATABASE_URL; skipping automatic migration. Run migrations separately if needed.", flush=True)
    else:
        print("Migrating .local/web.sqlite3", flush=True)
        subprocess.run([str(venv_python), "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True)
    print("Backend: http://127.0.0.1:8080 | Frontend: http://127.0.0.1:5173", flush=True)
    print("Frontend (separate terminal): cd ../czech-mtg-price-comparator-web && PORT=5173 npm run dev", flush=True)
    os.chdir(ROOT)
    os.execve(str(venv_python), [str(venv_python), "-m", "cz_mtg_compare.web.main", "--host", "127.0.0.1", "--port", "8080"], env)


if __name__ == "__main__":
    main()
