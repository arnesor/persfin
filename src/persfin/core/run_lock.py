"""A lock that keeps persfin runs on one machine from overlapping."""

import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

if sys.platform != "win32":
    import fcntl

_POLL_SECONDS = 0.5


class RunInProgressError(RuntimeError):
    """Another run held the lock for longer than the waiting time."""


@contextmanager
def exclusive_run(path: Path, timeout: float = 300) -> Iterator[None]:
    """Hold the lock at *path*, waiting up to *timeout* seconds for another run.

    The operating system releases the lock when a process ends, so a crash cannot
    leave it behind. Windows has no equivalent here and runs without the lock.

    Raises:
        RunInProgressError: If the other run did not finish in time.
    """
    if sys.platform == "win32":
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    deadline = time.monotonic() + timeout
    waiting = False
    with path.open("w") as lock_file:
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RunInProgressError(
                        "Another persfin run is still active. Try again later."
                    ) from None
                if not waiting:
                    print("Waiting for another persfin run to finish...")
                    waiting = True
                time.sleep(_POLL_SECONDS)
        yield
