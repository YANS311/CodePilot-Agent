"""LocalExecutionRunner — 本地执行环境。

当前默认 Runner，在本地进程中执行 pytest。
使用同步 subprocess + run_in_executor 避免 Windows event loop 兼容问题。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

from app.execution._pytest_process import run_owned_pytest
from app.execution.base import BaseExecutionRunner, ExecutionResult
from app.execution.pytest_report import read_pytest_counts, verification_error

_MAX_OUTPUT = 50 * 1024  # 50KB
_TIMEOUT = 30  # seconds
_logger = logging.getLogger(__name__)


class LocalExecutionRunner(BaseExecutionRunner):
    """本地执行环境 — 在本地进程中运行 pytest。

    体现多态：与 BaseExecutionRunner 接口一致，
    但具体执行逻辑是本地 subprocess。
    """

    async def run_pytest(
        self,
        workspace_path: str,
        target: Optional[str] = None,
    ) -> ExecutionResult:
        ws = Path(workspace_path).resolve()
        if not ws.exists():
            return ExecutionResult(error=f"workspace 不存在 — {workspace_path}")

        # 构建 pytest 命令
        cmd = [sys.executable, "-m", "pytest"]

        if target:
            # pytest node ID 格式: path/to/test.py::TestClass::test_method
            # 只取文件路径部分做安全检查，完整 node ID 传给 pytest
            file_part = target.split("::")[0]
            target_path = (ws / file_part).resolve()
            if not str(target_path).startswith(str(ws)):
                return ExecutionResult(error=f"target 路径超出范围 — {target}")
            cmd.append(str(target_path))
            # 如果有 node ID 后缀，追加到命令
            if "::" in target:
                cmd[-1] = str(target_path) + target[len(file_part):]

        cmd.extend(["-v", "--tb=short", "--no-header"])

        t0 = time.monotonic()
        cancelled = threading.Event()
        worker = asyncio.create_task(asyncio.to_thread(_run_with_report, cmd, ws, cancelled))
        try:
            result, counts = await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            # The caller owns the workspace and can remove it after we return.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled() and (error := worker.exception()) is not None:
                if not isinstance(error, subprocess.TimeoutExpired):
                    _logger.error("Failed to clean up cancelled pytest invocation", exc_info=error)
            raise
        except subprocess.TimeoutExpired:
            duration = int((time.monotonic() - t0) * 1000)
            return ExecutionResult(
                error=f"pytest 执行超时 ({_TIMEOUT}s)",
                duration_ms=duration,
            )

        duration = int((time.monotonic() - t0) * 1000)
        full_stdout = result.stdout.decode("utf-8", errors="replace")
        full_stderr = result.stderr.decode("utf-8", errors="replace")
        stdout_str = full_stdout[:_MAX_OUTPUT]
        stderr_str = full_stderr[:_MAX_OUTPUT]

        passed, failed = counts or (0, 0)
        error = verification_error(result.returncode, counts)

        return ExecutionResult(
            success=result.returncode == 0 and not error,
            return_code=result.returncode,
            stdout=stdout_str,
            stderr=stderr_str,
            duration_ms=duration,
            passed=passed,
            failed=failed,
            error=error,
        )


def _run_with_report(
    cmd: list[str], workspace: Path, cancelled: threading.Event,
) -> tuple[subprocess.CompletedProcess[bytes], tuple[int, int] | None]:
    # Own the report in the subprocess worker so cancellation of the awaiting
    # coroutine cannot remove the report directory while pytest is writing it.
    with TemporaryDirectory(prefix="codepilot-pytest-") as directory:
        report = Path(directory) / "result.xml"
        result = run_owned_pytest([*cmd, f"--junitxml={report}"], workspace, _TIMEOUT, cancelled)
        return result, read_pytest_counts(report)
