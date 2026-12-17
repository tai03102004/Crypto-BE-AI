"""
Crash-safe, process-safe helpers for the shared JSON state files
(live_runner_state.json is written by the daemon, the dashboard and manual_order.py).

- state_lock(path): exclusive advisory lock (fcntl.flock) on "<path>.lock".
  Hold it around any read-modify-write of the state file, including the
  exchange calls that the write depends on, so two processes cannot interleave.
- atomic_write_json(path, data): write to a temp file in the same directory,
  fsync, then os.replace() -> readers never see a half-written file.
"""

import fcntl
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


_held = threading.local()


@contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """Exclusive cross-process lock. Re-entrant within the same thread
    (flock on a second fd of the same file would otherwise self-deadlock)."""
    path = Path(path).resolve()
    depths = getattr(_held, "depths", None)
    if depths is None:
        depths = _held.depths = {}
    key = str(path)
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        depths[key] = 1
        try:
            yield
        finally:
            depths[key] = 0
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
