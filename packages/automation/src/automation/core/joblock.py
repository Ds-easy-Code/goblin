"""One download job per database, across processes. The OS drops the lock if a process dies."""

import os
from contextlib import contextmanager
from pathlib import Path

from automation.core.base import GoblinError


@contextmanager
def job_lock(db_path: Path):
    with open(f"{db_path}.lock", "a+b") as fh:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise GoblinError("Another download job is already running on this database") from None
        try:
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
