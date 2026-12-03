#!/usr/bin/env python3
"""
Container entrypoint.

Gunicorn creates its worker heartbeat file *before* loading the WSGI app, so
dropping privileges inside the app (as ``state.prepare_data_dir`` used to do)
makes gunicorn's ``os.utime`` fail with EPERM. This entrypoint fixes the data
directory ownership and drops privileges **before** exec'ing gunicorn, so the
master and workers already run as the target uid/gid.

Order of operations:

1. create DATA_DIR (default /data);
2. run ``manage.py migrate`` as root (only when no explicit command is given);
3. chown DATA_DIR to its owner, or APP_UID/APP_GID when it is root-owned;
4. drop to that uid/gid;
5. exec the given command, or gunicorn by default.
"""

import os
import subprocess
import sys
from pathlib import Path


def _target_ids(data_dir):
    stat_info = data_dir.stat()
    uid = stat_info.st_uid
    gid = stat_info.st_gid
    if uid == 0:
        uid = int(os.getenv("APP_UID", "1000"))
    if gid == 0:
        gid = int(os.getenv("APP_GID", "1000"))
    return uid, gid


def _chown_tree(path, uid, gid):
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass
    for child in path.rglob("*"):
        try:
            os.chown(child, uid, gid)
        except OSError:
            pass


def main():
    data_dir = Path(os.getenv("DATA_DIR", "/data"))
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"entrypoint: cannot create {data_dir}: {exc}", file=sys.stderr)
        return 1

    args = sys.argv[1:]

    # Migrations need write access to DATA_DIR, so run them before dropping
    # privileges. Skip when an explicit command was supplied (e.g. the
    # food-checker profile or `docker compose run ... python manage.py ...`).
    if not args:
        try:
            subprocess.run(
                [sys.executable, "manage.py", "migrate", "--noinput"],
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            print(f"entrypoint: migrations failed ({exc})", file=sys.stderr)
            return 1

    if os.geteuid() == 0:
        uid, gid = _target_ids(data_dir)
        _chown_tree(data_dir, uid, gid)
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
        except OSError as exc:
            print(
                f"entrypoint: cannot drop privileges to {uid}:{gid}: {exc}",
                file=sys.stderr,
            )
            return 1
        print(f"entrypoint: running as uid={uid} gid={gid}", flush=True)

    if args:
        os.execvp(args[0], args)

    host = os.getenv("WEBHOOK_HOST", "127.0.0.1")
    port = os.getenv("WEBHOOK_PORT", "8080")
    # Use the current interpreter so this works both in the container and in a
    # local virtualenv where gunicorn is not on PATH.
    os.execvp(
        sys.executable,
        [
            sys.executable,
            "-m",
            "gunicorn",
            "panel_project.wsgi:application",
            "--bind",
            f"{host}:{port}",
            "--workers",
            "1",
            "--threads",
            "8",
            "--timeout",
            "60",
        ],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())