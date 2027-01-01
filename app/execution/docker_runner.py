"""DockerExecutionRunner — Docker 隔离执行环境。

最小版本：仅支持 pytest，不支持 pip/apt/联网。
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

from app.execution.base import BaseExecutionRunner, ExecutionResult
from app.execution.pytest_report import read_pytest_counts, verification_error

_MAX_OUTPUT = 50 * 1024  # 50KB
_TIMEOUT = 30  # seconds
_DOCKER_IMAGE = "codepilot-pytest:local"
_logger = logging.getLogger(__name__)


class DockerExecutionRunner(BaseExecutionRunner):
    """Docker 执行环境 — 在隔离容器中运行 pytest。

    体现多态：与 BaseExecutionRunner 接口一致，
    但具体执行逻辑是 docker run。

    安全限制：
    - 只读挂载 workspace
    - 不支持 pip install / apt install
    - 网络隔离
    """

    async def run_pytest(
        self,
        workspace_path: str,
        target: Optional[str] = None,
    ) -> ExecutionResult:
        ws = Path(workspace_path).resolve()
        if not ws.exists():
            return ExecutionResult(error=f"workspace 不存在 — {workspace_path}")

        # 先检查 Docker 是否可用
        if not await self._docker_available():
            return ExecutionResult(error="Docker 不可用，请确认 Docker 已安装并运行")

        # 检查镜像是否存在
        if not await self._image_exists():
            return ExecutionResult(
                error=f"Docker 镜像 {_DOCKER_IMAGE} 不存在，请使用 docker build -f Dockerfile.pytest -t codepilot-pytest:local . 构建"
            )

        pytest_args = ["-v", "--tb=short", "--no-header", "-p", "no:cacheprovider"]
        if target:
            file_part, separator, node_id = target.partition("::")
            try:
                relative = (ws / file_part).resolve().relative_to(ws)
            except ValueError:
                return ExecutionResult(error=f"target 路径超出范围 — {target}")
            pytest_args.append(f"/workspace/{relative.as_posix()}{separator}{node_id}")

        cancelled = asyncio.Event()
        worker = asyncio.create_task(self._run_container(ws, pytest_args, cancelled))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled() and (error := worker.exception()) is not None:
                _logger.error("Failed to clean up cancelled Docker pytest invocation", exc_info=error)
            raise

    async def _run_container(
        self, ws: Path, pytest_args: list[str], cancelled: asyncio.Event,
    ) -> ExecutionResult:
        t0 = time.monotonic()
        with TemporaryDirectory(prefix="codepilot-docker-pytest-") as directory:
            cmd = [
                "docker", "create", "--pull=never",
                "--read-only", "--network", "none", "--tmpfs", "/tmp",
                "--mount", f"type=bind,source={ws},target=/workspace,readonly",
                "--mount", f"type=bind,source={directory},target=/report",
                "-w", "/workspace", "--entrypoint", "python", _DOCKER_IMAGE,
                "-m", "pytest", *pytest_args, "--junitxml=/report/result.xml",
            ]
            code, out, err = await _docker_command(*cmd)
            if code:
                return ExecutionResult(
                    return_code=code,
                    stderr=err.decode("utf-8", errors="replace")[:_MAX_OUTPUT],
                    error="Docker could not create the pytest container",
                )
            container = out.decode("ascii").strip()
            try:
                if cancelled.is_set():
                    return ExecutionResult()
                proc = await _docker_process("docker", "start", "--attach", container)
                output = asyncio.create_task(proc.communicate())
                stop = asyncio.create_task(cancelled.wait())
                try:
                    finished, _ = await asyncio.wait(
                        {output, stop}, timeout=_TIMEOUT, return_when=asyncio.FIRST_COMPLETED,
                    )
                    if output not in finished:
                        error = f"pytest 执行超时 ({_TIMEOUT}s)" if not cancelled.is_set() else ""
                        return ExecutionResult(error=error, duration_ms=int((time.monotonic() - t0) * 1000))
                    stdout, stderr = output.result()
                finally:
                    stop.cancel()
                    if not output.done():
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                        await output
                counts = read_pytest_counts(Path(directory) / "result.xml")
            finally:
                cleanup, _, cleanup_stderr = await _docker_command("docker", "rm", "--force", container)
                if cleanup:
                    raise RuntimeError(
                        "Docker could not remove the pytest container: "
                        + cleanup_stderr.decode("utf-8", errors="replace")[:_MAX_OUTPUT]
                    )

        return_code = proc.returncode
        assert return_code is not None
        passed, failed = counts or (0, 0)
        error = verification_error(return_code, counts)
        return ExecutionResult(
            success=return_code == 0 and not error,
            return_code=return_code,
            stdout=stdout.decode("utf-8", errors="replace")[:_MAX_OUTPUT],
            stderr=stderr.decode("utf-8", errors="replace")[:_MAX_OUTPUT],
            duration_ms=int((time.monotonic() - t0) * 1000),
            passed=passed,
            failed=failed,
            error=error,
        )

    @staticmethod
    async def _docker_available() -> bool:
        """检查 Docker 是否可用。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "info",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.communicate()
            return proc.returncode == 0
        except FileNotFoundError:
            return False

    @staticmethod
    async def _image_exists() -> bool:
        """检查 Docker 镜像是否已拉取。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "image", "inspect", _DOCKER_IMAGE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.communicate()
            return proc.returncode == 0
        except FileNotFoundError:
            return False


async def _docker_process(*command: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )


async def _docker_command(*command: str) -> tuple[int, bytes, bytes]:
    proc = await _docker_process(*command)
    stdout, stderr = await proc.communicate()
    assert proc.returncode is not None
    return proc.returncode, stdout, stderr
