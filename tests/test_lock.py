import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from jmapvault.lock import LockHeldError, run_lock


def test_second_fd_in_same_process_is_refused(tmp_path: Path):
    with run_lock(tmp_path), pytest.raises(LockHeldError, match="lock"), run_lock(tmp_path):
        pass


def test_released_after_exit_and_after_error(tmp_path: Path):
    with pytest.raises(RuntimeError), run_lock(tmp_path):
        raise RuntimeError
    with run_lock(tmp_path):
        pass


def test_other_process_is_refused(tmp_path: Path):
    code = (
        "import sys; from pathlib import Path; from jmapvault.lock import run_lock, LockHeldError\n"
        "try:\n"
        "    with run_lock(Path(sys.argv[1])): pass\n"
        "except LockHeldError: sys.exit(7)\n"
    )
    with run_lock(tmp_path):
        held = subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=False)
    free = subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=False)
    assert held.returncode == 7
    assert free.returncode == 0


def test_lock_file_is_private(tmp_path: Path):
    old = os.umask(0o022)
    try:
        with run_lock(tmp_path):
            pass
    finally:
        os.umask(old)
    meta = tmp_path / ".jmapvault"
    assert stat.S_IMODE(meta.stat().st_mode) == 0o700
    assert stat.S_IMODE((meta / "lock").stat().st_mode) == 0o600
