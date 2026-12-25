"""One process at a time runs a scheduled task.

The lock used to be the existence of a file: created with ``O_EXCL`` before the
task, unlinked after it. A process killed in between leaves the file behind, and
``/tmp`` of a container outlives both ``docker restart`` and a reboot of the
host. On 25.12.2026 the hoster rebooted the server in the middle of
``record_user_usages``; from then on every tick found the file, returned without
a word, and nobody's traffic was counted for 13 hours. Restarting the panel did
not help, and nothing in the log said why.

Now the lock is ``flock`` on an open descriptor. The kernel drops it with the
process, however the process ends, and a file left in the directory means
nothing.
"""

import logging
import os
import tempfile
import time
from functools import wraps

try:
    import fcntl
except ImportError:  # Windows: development only, one process
    fcntl = None

logger = logging.getLogger(__name__)

LOCK_DIR = os.path.join(tempfile.gettempdir(), "marzneshin_locks")
# Losing one tick to a neighbour is what the lock is for. Losing them for this
# long means the task is not being done here, and that must not be silent.
BLOCKED_WARN_AFTER = 600  # seconds


def _acquire(path: str) -> int | None:
    """An open, locked descriptor; None when another process holds the lock.

    Raises OSError when the lock cannot be tried at all.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def single_instance(func):
    """Skip the tick when another process is already running ``func``."""
    name = func.__name__
    blocked_since: float | None = None
    warned = False

    @wraps(func)
    async def wrapper(*args, **kwargs):
        nonlocal blocked_since, warned
        fd = None
        try:
            fd = _acquire(os.path.join(LOCK_DIR, f"{name}.lock"))
        except OSError as exc:
            # A full disk or a read-only /tmp is no reason to stop counting
            # traffic: the panel runs in one process, the lock is a precaution.
            logger.warning("%s: no lock (%s), running without it", name, exc)
        else:
            if fd is None:
                now = time.monotonic()
                if blocked_since is None:
                    blocked_since = now
                elif not warned and now - blocked_since >= BLOCKED_WARN_AFTER:
                    warned = True
                    logger.warning(
                        "%s: skipped for %d minutes, another process holds "
                        "the lock", name, (now - blocked_since) / 60,
                    )
                return None
        blocked_since, warned = None, False
        try:
            return await func(*args, **kwargs)
        finally:
            if fd is not None:
                # Closing drops the lock. The file stays: unlinking it would
                # let two processes hold locks on two files of one name.
                os.close(fd)

    return wrapper
