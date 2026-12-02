"""
state.py

Runtime file IO for the checker: DATA_DIR preparation, the single-instance
lock, and the state / selfs / session JSON files.

Paths are derived from ``config.data_dir()`` on every call, so DATA_DIR is
read at call time like every other setting.
"""

import fcntl
import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

import requests

import config


logger = logging.getLogger("foodPlanChecker.state")

# One module-level lock guards every read/write/reset of state.json so the
# watcher thread, the bot's command workers and the CLI never interleave.
_STATE_LOCK = threading.RLock()

# The flock handle must stay referenced for the process lifetime: closing it
# would release the lock.
_instance_lock_handle = None
_instance_lock_guard = threading.Lock()

# The dining-hall option text ends with " - <id>" (or " - null").
_SELF_SUFFIX_RE = re.compile(r"\s*-\s*(?:\d+|null)\s*$", re.IGNORECASE)


# -- paths -----------------------------------------------------------------


def session_file():
    return config.data_dir() / "session.json"


def state_file():
    return config.data_dir() / "state.json"


def self_file():
    return config.data_dir() / "selfs.json"


def last_ok_file():
    return config.data_dir() / "last_ok"


def debug_dump_file():
    return config.data_dir() / "debug_next_week.html"


def instance_lock_file():
    return config.data_dir() / ".lock"


# -- data directory --------------------------------------------------------


def prepare_data_dir():
    """
    Make DATA_DIR usable without hard-coding a host uid.

    Inside the container the process starts as root so it can take ownership of
    the bind-mounted volume, then drops to a non-root uid/gid taken from the
    directory's existing owner (or APP_UID/APP_GID). On a host run the process
    is already non-root and this is a no-op.
    """
    data_dir = config.data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create %s: %s", data_dir, exc)
        return

    if os.geteuid() != 0:
        return

    try:
        stat_info = data_dir.stat()
    except OSError as exc:
        logger.warning("Could not stat %s: %s", data_dir, exc)
        return

    # Keep the volume's existing owner when it is a real user, otherwise fall
    # back to APP_UID/APP_GID (default 1000).
    uid = stat_info.st_uid or config.app_uid()
    gid = stat_info.st_gid or config.app_gid()

    try:
        os.chown(data_dir, uid, gid)
        for child in data_dir.iterdir():
            try:
                os.chown(child, uid, gid)
            except OSError:
                pass
        os.chmod(data_dir, 0o755)
    except OSError as exc:
        logger.warning("Could not fix ownership of %s: %s", data_dir, exc)

    if uid == 0:
        logger.warning(
            "%s is owned by root and the process runs as root; "
            "files will be created as root",
            data_dir,
        )
        return

    try:
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
    except OSError as exc:
        logger.warning("Could not drop privileges to %s:%s: %s", uid, gid, exc)
        return

    logger.info("Dropped privileges to uid=%s gid=%s", uid, gid)


# -- single-instance guard -------------------------------------------------


def acquire_instance_lock(path=None):
    """
    Take an exclusive, non-blocking flock on DATA_DIR/.lock.

    Only one long-running process may own the data directory: a second one
    would race on state.json and check the same dining halls twice. Raises
    RuntimeError when the lock is already held (by another process, or by a
    second open file description in this one).
    """
    global _instance_lock_handle

    lock_path = Path(path) if path is not None else instance_lock_file()
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+", encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"Could not open the instance lock {lock_path}: {exc}"
        ) from exc

    with _instance_lock_guard:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeError(
                "Another instance is already running "
                f"(lock held on {lock_path})"
            ) from exc

        try:
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n")
            handle.flush()
        except OSError:
            pass

        _instance_lock_handle = handle

    logger.info("Acquired instance lock %s", lock_path)
    return handle


def release_instance_lock():
    """Release the lock taken by acquire_instance_lock(), if any."""
    global _instance_lock_handle

    with _instance_lock_guard:
        handle = _instance_lock_handle
        _instance_lock_handle = None

    if handle is None:
        return

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


# -- JSON helpers ----------------------------------------------------------


def atomic_write_json(path, payload, mode=0o600):
    """Write JSON atomically: temp file in the same directory, then rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def cookies_to_json(session):
    cookies = []
    for cookie in session.cookies:
        cookies.append({
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path,
            "secure": bool(cookie.secure),
            "expires": cookie.expires,
        })
    return {"cookies": cookies}


def load_cookies_into_session(session, payload):
    for item in payload.get("cookies", []):
        name = item.get("name")
        value = item.get("value")
        if not name or value is None:
            continue

        cookie = requests.cookies.create_cookie(
            name=name,
            value=value,
            domain=item.get("domain") or "",
            path=item.get("path") or "/",
            secure=bool(item.get("secure")),
            expires=item.get("expires"),
        )
        session.cookies.set_cookie(cookie)


# -- notification state ----------------------------------------------------


def load_state():
    with _STATE_LOCK:
        try:
            return json.loads(state_file().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("Could not read state file: %s", exc)
            return {}


def save_state(state):
    with _STATE_LOCK:
        try:
            atomic_write_json(state_file(), state)
        except OSError as exc:
            logger.warning("Could not save state file: %s", exc)


def reset_state():
    with _STATE_LOCK:
        try:
            state_file().unlink()
        except FileNotFoundError:
            logger.info("Notification state is already clear")
            return
        except OSError as exc:
            logger.error("Could not reset notification state: %s", exc)
            raise

        logger.info("Notification state cleared")


def touch_last_ok():
    path = last_ok_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError as exc:
        logger.warning("Could not touch %s: %s", path, exc)


def write_debug_dump(html):
    path = debug_dump_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(html)
        os.replace(tmp_name, path)
        logger.info("Wrote debug dump to %s", path)
    except OSError as exc:
        logger.warning("Could not write debug dump: %s", exc)


# -- dining hall cache -----------------------------------------------------


def clean_self_name(name):
    return _SELF_SUFFIX_RE.sub("", name).strip()


def load_selfs():
    try:
        data = json.loads(self_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Could not read dining hall cache: %s", exc)
        return None

    if not isinstance(data, list):
        return None

    selfs = []
    for item in data:
        if not isinstance(item, dict):
            continue
        self_id = str(item.get("id", "")).strip()
        name = clean_self_name(str(item.get("name", "")).strip())
        if self_id and name:
            selfs.append({"id": self_id, "name": name})

    return selfs or None


def save_selfs(selfs):
    atomic_write_json(self_file(), selfs, mode=0o600)
