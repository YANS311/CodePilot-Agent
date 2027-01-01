"""Run pytest under per-invocation process ownership."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryFile

# The Windows bootstrap waits for the parent to assign it to a job before
# running any project code or creating any descendants.
_WINDOWS_BOOTSTRAP = (
    "import sys; "
    "sys.stdin.buffer.read(1) == b'1' or sys.exit(1); "
    "import runpy, site; site.main(); runpy.run_module('pytest', run_name='__main__', alter_sys=True)"
)


def run_owned_pytest(
    command: list[str], workspace: Path, timeout: float, cancelled: threading.Event,
) -> subprocess.CompletedProcess[bytes]:
    if cancelled.is_set():
        raise subprocess.TimeoutExpired(command, timeout)

    windows = os.name == "nt"
    if not windows and not hasattr(os, "waitid"):
        # Preserve the local runner on platforms lacking non-reaping wait.
        return subprocess.run(command, cwd=workspace, capture_output=True, timeout=timeout)
    if windows:
        from app.execution._windows_job import WindowsJob
        owner = WindowsJob()
        launch = [command[0], "-S", "-c", _WINDOWS_BOOTSTRAP, *command[3:]]
    else:
        owner = nullcontext()
        launch = command

    with owner as job, TemporaryFile() as stdout, TemporaryFile() as stderr:
        process = subprocess.Popen(
            launch, cwd=workspace,
            stdin=subprocess.PIPE if windows else subprocess.DEVNULL,
            stdout=stdout, stderr=stderr,
            start_new_session=not windows,
        )
        try:
            if job is not None:
                job.assign(process.pid)
                assert process.stdin is not None
                with process.stdin:
                    if not cancelled.is_set():
                        process.stdin.write(b"1")
            _wait_for_exit(process, command, timeout, cancelled)
        finally:
            try:
                if job is not None:
                    job.stop()
                elif not windows:
                    # The unreaped leader still owns the process-group ID.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            finally:
                if windows and process.returncode is None:
                    process.kill()
                process.wait()

        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(command, process.returncode, stdout.read(), stderr.read())


def _wait_for_exit(
    process: subprocess.Popen[bytes], command: list[str], timeout: float,
    cancelled: threading.Event,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if cancelled.is_set() or time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(command, timeout)
        if os.name == "nt":
            if process.poll() is not None:
                return
        elif os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
            return
        cancelled.wait(0.02)
