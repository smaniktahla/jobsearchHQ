"""Cross-process lock for atomic JSON account and invitation updates. Author: Codex."""

from contextlib import contextmanager
import fcntl
import os


@contextmanager
def locked(path, thread_lock):
    with thread_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600), "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
