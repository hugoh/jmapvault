import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from jmapvault.errors import JmapvaultError
from jmapvault.meta import META_DIR
from jmapvault.store import ensure_private_dir

LOCK_FILE = "lock"


class LockHeldError(JmapvaultError):
    pass


@contextmanager
def run_lock(destination: Path) -> Generator[None]:
    path = destination / META_DIR / LOCK_FILE
    ensure_private_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LockHeldError(
                f"another jmapvault run holds the lock {path}; "
                "wait for it to finish or remove a stale run"
            ) from error
        yield
    finally:
        os.close(fd)
