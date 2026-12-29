"""Tests for the lock between runs."""

import sys
from pathlib import Path

import pytest

from persfin.core.run_lock import RunInProgressError, exclusive_run


@pytest.mark.skipif(sys.platform == "win32", reason="No lock on Windows")
def test_second_run_gives_up_after_the_timeout(tmp_path: Path) -> None:
    path = tmp_path / "run.lock"

    with exclusive_run(path):
        with pytest.raises(RunInProgressError):
            with exclusive_run(path, timeout=0):
                pass


def test_lock_is_released_after_a_failure(tmp_path: Path) -> None:
    path = tmp_path / "run.lock"

    with pytest.raises(ValueError, match="boom"):
        with exclusive_run(path):
            raise ValueError("boom")

    with exclusive_run(path, timeout=0):
        pass
