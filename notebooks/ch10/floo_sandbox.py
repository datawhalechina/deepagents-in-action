"""Chapter-only Floo adapter; commands and file transfers run in a Floo sandbox.

Modeled on ``docker_sandbox.py`` in this directory: same ``BaseSandbox``
surface (``id``, ``execute()``, ``upload_files()``, ``download_files()`` and
the offload variants), so the notebook and the chapter text can swap the
Docker teaching backend for a remote Floo sandbox without changing the
Agent code. Provider calls use the ``floo-sandbox`` Python SDK published on
PyPI (``pip install floo-sandbox``), verified against the 0.2.0 wheel:

- Create: ``App.lookup(name, create_if_missing=True)`` plus
  ``Sandbox.create(app=app, timeout=...)``; the sandbox id is
  ``sandbox.object_id``.
- Commands: ``Sandbox.exec("bash", "-lc", command)`` returns a process whose
  ``stdout.read()`` / ``stderr.read()`` give the output and whose ``wait()``
  returns the exit code.
- Files: ``Sandbox.filesystem.write_bytes(data, path)`` /
  ``read_bytes(path)`` carry the upload/download bytes.
- Cleanup: ``Sandbox.terminate()``.

Auth: the SDK itself reads ``FLOO_API_KEY``. Following this repo's other
provider examples, this adapter accepts ``FLOO_KEY`` (or an explicit
``api_key=`` argument) and bridges it to ``FLOO_API_KEY`` when the latter is
unset. A person's key also needs ``FLOO_ORG_ID`` set to the org it acts in;
see the SDK README. Creating a real sandbox needs a live Floo key, so the
end-to-end path is not exercised by the offline chapter tests.
"""
import asyncio
import os
from pathlib import PurePosixPath

from deepagents.backends.protocol import (
    ExecuteOffloadResult, ExecuteResponse, FileDownloadResponse, FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox


def _error_name(error):
    """Map an SDK filesystem refusal to the error strings BaseSandbox expects.

    The Docker adapter's transfer script returns ``file_not_found``,
    ``permission_denied`` and ``is_directory``; the Floo filesystem raises
    Modal-style exceptions with those words in the class name.
    """
    name = type(error).__name__
    if "NotFound" in name:
        return "file_not_found"
    if "IsADirectory" in name:
        return "is_directory"
    if "Permission" in name:
        return "permission_denied"
    return str(error)


def _valid_target(path):
    target = PurePosixPath(path)
    return target.is_absolute() and ".." not in target.parts and "\x00" not in path


class FlooSandbox(BaseSandbox):
    """Remote teaching adapter backed by one Floo sandbox per context.

    Unlike the Docker adapter there is no local lifetime cap: the sandbox
    timeout is fixed when the sandbox is created (Floo has no per-call
    timeout refresh), and ``close()`` terminates the sandbox.
    """

    def __init__(self, *, app_name="deepagents-ch10", timeout=300, api_key=None):
        self.app_name = app_name
        self.timeout = timeout
        self.api_key = api_key
        self._sandbox = None

    @property
    def id(self):
        if self._sandbox is None:
            raise RuntimeError("沙箱尚未启动或已经回收；请重新创建实验。")
        return self._sandbox.object_id

    def __enter__(self):
        try:
            import floo_sandbox
        except ImportError:
            raise RuntimeError(
                "请先安装 Floo 沙箱 SDK：pip install floo-sandbox。"
            ) from None
        key = self.api_key or os.environ.get("FLOO_KEY") or os.environ.get("FLOO_API_KEY")
        if not key:
            raise RuntimeError("请设置 FLOO_KEY（Floo API Key），再运行本章的 Floo 示例。")
        # The SDK reads FLOO_API_KEY itself; bridge FLOO_KEY to it.
        os.environ.setdefault("FLOO_API_KEY", key)
        app = floo_sandbox.App.lookup(self.app_name, create_if_missing=True)
        self._sandbox = floo_sandbox.Sandbox.create(app=app, timeout=self.timeout)
        return self

    def __exit__(self, *exception):
        self.close()

    def close(self):
        if self._sandbox is not None:
            self._sandbox.terminate()
            self._sandbox = None

    def execute(self, command, *, timeout=None):
        if self._sandbox is None:
            raise RuntimeError("沙箱尚未启动或已经回收；请重新创建实验。")
        seconds = 30 if timeout is None else timeout
        if not isinstance(seconds, int) or not 1 <= seconds <= self.timeout:
            raise ValueError(f"命令超时须为 1～{self.timeout} 秒的整数。")
        process = self._sandbox.exec("bash", "-lc", command, timeout=seconds)
        # BaseSandbox merges stderr into the command output; the Floo process
        # exposes the two streams separately, so they are read and joined.
        output = process.stdout.read() + process.stderr.read()
        return ExecuteResponse(output=output, exit_code=process.wait(), truncated=False)

    def execute_with_offload(self, command, capture_path, *, max_inline_bytes,
                             max_capture_bytes=None, timeout=None):
        """Bound ordinary Agent command display without clipping file protocols.

        Same contract as the Docker adapter: this adapter does not offload
        logs or write capture_path; raw execute() stays complete for every
        inherited file operation.
        """
        if not isinstance(max_inline_bytes, int) or max_inline_bytes < 0:
            raise ValueError("命令展示预算必须是非负整数字节数。")
        response = self.execute(command, timeout=timeout)
        limit = min(32768, max_inline_bytes)
        data = response.output.encode("utf-8")
        if len(data) > limit:
            response.output = data[:limit].decode("utf-8", errors="ignore")
            response.truncated = True
        return ExecuteOffloadResult(offloaded=False, response=response)

    async def aexecute_with_offload(self, command, capture_path, *, max_inline_bytes,
                                    max_capture_bytes=None, timeout=None):
        return await asyncio.to_thread(
            self.execute_with_offload, command, capture_path,
            max_inline_bytes=max_inline_bytes, max_capture_bytes=max_capture_bytes,
            timeout=timeout,
        )

    def upload_files(self, files):
        results = []
        for path, data in files:
            if not _valid_target(path):
                results.append(FileUploadResponse(path=path, error="invalid_path"))
                continue
            try:
                parent = str(PurePosixPath(path).parent)
                if parent != "/":
                    self._sandbox.filesystem.make_directory(parent)
                self._sandbox.filesystem.write_bytes(data, path)
                error = None
            except Exception as upload_error:  # per-file results, like the Docker adapter
                error = _error_name(upload_error)
            results.append(FileUploadResponse(path=path, error=error))
        return results

    def download_files(self, paths):
        results = []
        for path in paths:
            if not _valid_target(path):
                results.append(FileDownloadResponse(path=path, content=None,
                                                    error="invalid_path"))
                continue
            try:
                content = self._sandbox.filesystem.read_bytes(path)
                error = None
            except Exception as download_error:  # per-file results, like the Docker adapter
                content, error = None, _error_name(download_error)
            results.append(FileDownloadResponse(path=path, content=content, error=error))
        return results
