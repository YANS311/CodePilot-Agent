"""Exercise the actual pytest process tree using harmless marker files."""

import asyncio
import os
import time

import pytest

from app.execution import local_runner
from app.execution.local_runner import LocalExecutionRunner


@pytest.mark.skipif(os.name != "nt" and not hasattr(os, "waitid"), reason="requires process ownership support")
@pytest.mark.parametrize("mode", ["cancel", "timeout", "parent-exit"])
def test_attempt_owns_its_processes(tmp_path, monkeypatch, mode):
    older = tmp_path / "first"
    newer = tmp_path / "second"
    older.mkdir()
    newer.mkdir()
    late = tmp_path / "late"
    ready = tmp_path / "ready"
    child = (
        "from pathlib import Path; import time; "
        f"Path({str(ready)!r}).touch(); time.sleep(2.5); Path({str(late)!r}).touch()"
    )
    original_test = f"""
from pathlib import Path
import os, subprocess, sys, time

def test_first():
    mode = {mode!r}
    if mode == "parent-exit":
        process = subprocess.Popen(
            [sys.executable, "-c", {child!r}],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 6
        while not Path({str(ready)!r}).exists() and time.monotonic() < deadline:
            time.sleep(.02)
        os._exit(23 if Path({str(ready)!r}).exists() else 24)
    Path({str(ready)!r}).touch()
    time.sleep(2.5)
    Path({str(late)!r}).touch()
"""
    (older / "test_probe.py").write_text(original_test, encoding="utf-8")
    (newer / "test_probe.py").write_text("def test_next(): pass\n", encoding="utf-8")

    async def exercise():
        runner = LocalExecutionRunner()
        monkeypatch.setattr(local_runner, "_TIMEOUT", 1.8 if mode == "timeout" else 10)
        first = asyncio.create_task(runner.run_pytest(str(older)))
        try:
            deadline = time.monotonic() + 8
            while not ready.exists() and time.monotonic() < deadline:
                await asyncio.sleep(.02)
            assert ready.exists(), "pytest did not reach the synchronized step"
            if mode == "cancel":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                result = await asyncio.wait_for(first, 10)
                assert not result.success
                if mode == "parent-exit":
                    assert result.return_code == 23
                else:
                    assert result.return_code == -1
            monkeypatch.setattr(local_runner, "_TIMEOUT", 10)
            next_result = await runner.run_pytest(str(newer))
            assert next_result.success and next_result.passed == 1, next_result
            # Also wait beyond the write deadline to detect an orphan after the next run.
            await asyncio.sleep(2.6)
            assert not late.exists()
        finally:
            if not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)

    asyncio.run(exercise())
