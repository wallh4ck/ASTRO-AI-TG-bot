"""Shared SSH tool transport for the VM backends (PLAN §5.6).

Both the qemu and the lima backend run the model's tools over a plain
`ssh`-style subprocess transport with base64-encoded file payloads. A
backend only provides `_remote(chat_id, remote_command, ...) -> (code,
stdout, stderr)`; everything else — workspace path policy, the remote
command construction, base64 file transfer, output caps — lives here and
is identical for both backends.

Also hosts the injectable subprocess front-end (Runner/RealRunner) shared
by the VM backends, so unit tests never need qemu, ssh or limactl.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import shlex
from pathlib import Path
from typing import Protocol

from .base import READY, ExecResult, SandboxError, truncate

WORKSPACE = "/workspace"
READ_CAP = 256 * 1024
WRITE_CAP = 512 * 1024


def check_path(path: str) -> str:
    """Workspace-relative path policy for the VM backends: no `..`, no `/`."""
    cleaned = (path or ".").strip()
    if not cleaned or cleaned == ".":
        return "."
    if cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise SandboxError(f"path is not workspace-relative: {path}")
    return cleaned


class ProcessHandle(Protocol):
    """A long-running started process (the QEMU VM itself)."""

    @property
    def pid(self) -> int: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


class Runner(Protocol):
    """Injectable subprocess front-end (real asyncio by default)."""

    async def run(
        self,
        args: list[str],
        timeout: float | None = None,
        input_bytes: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        """Run to completion; returns (exit_code, stdout, stderr)."""

    async def start(self, args: list[str]) -> ProcessHandle:
        """Start a long-running detached process; return its handle."""


class RealRunner:
    """Default runner: asyncio.create_subprocess_exec, nothing else.

    Cancellation (/cancel) and timeouts both kill the subprocess before
    propagating, so an aborted tool call never leaves it running.
    """

    async def run(
        self,
        args: list[str],
        timeout: float | None = None,
        input_bytes: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE if input_bytes is not None else None,
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(input=input_bytes), timeout=timeout
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise SandboxError(f"command timed out: {args[0]}") from None
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        return proc.returncode or 0, out or b"", err or b""

    async def start(self, args: list[str]) -> ProcessHandle:
        return await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )


class RemoteToolsMixin:
    """execute/read_file/write_file/list_files over a remote shell.

    Requires the backend (a SandboxBackend) to implement `status()` and
    `_remote(chat_id, remote_command, timeout, input_bytes)`.
    """

    async def _remote(
        self,
        chat_id: int,
        remote_command: str,
        timeout: float | None = None,
        input_bytes: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        raise NotImplementedError  # pragma: no cover - concrete backends provide it

    # -- tools ----------------------------------------------------------------

    check_path = staticmethod(check_path)

    async def execute(
        self, chat_id: int, command: str, cwd: str | None = None, timeout: float = 120.0
    ) -> ExecResult:
        if await self.status(chat_id) != READY:
            raise SandboxError("sandbox is not running — try again or /sandbox")
        directory = WORKSPACE if not cwd else f"{WORKSPACE}/{self.check_path(cwd)}"
        remote = f"cd {shlex.quote(directory)} && exec bash -lc {shlex.quote(command)}"
        try:
            code, out, err = await self._remote(chat_id, remote, timeout=timeout + 5.0)
        except SandboxError as exc:
            return ExecResult(
                stdout=b"", stderr=b"connection failed: " + str(exc).encode(), exit_code=-1
            )
        return ExecResult(stdout=truncate(out), stderr=truncate(err), exit_code=code)

    async def read_file(self, chat_id: int, path: str) -> bytes:
        target = self._remote_path(path)
        # head -c keeps huge files from being fully base64'd (and buffered)
        # before the size cap is applied — one extra byte marks oversize.
        remote = f"head -c {READ_CAP + 1} {shlex.quote(target)} | base64"
        code, out, err = await self._remote(chat_id, remote, timeout=30.0)
        if code != 0:
            raise SandboxError(f"cannot read {path}: {err.decode(errors='replace').strip()}")
        try:
            data = base64.b64decode(out, validate=False)
        except (ValueError, binascii.Error):
            raise SandboxError(f"invalid base64 from guest for {path}") from None
        if len(data) > READ_CAP:
            raise SandboxError(f"file too large to read (>{READ_CAP // 1024} KiB): {path}")
        return data

    async def exists(self, chat_id: int, path: str) -> bool:
        target = self._remote_path(path)
        code, _, err = await self._remote(
            chat_id, f"test -e {shlex.quote(target)}", timeout=30.0
        )
        if code == 255:
            # ssh transport failure (VM unreachable / connection refused) —
            # NOT "file missing"; raise so callers never treat it as "absent"
            raise SandboxError(
                "cannot check the file: "
                + (err.decode(errors="replace").strip() or "ssh connection failed")
            )
        return code == 0

    async def make_directory(self, chat_id: int, path: str) -> None:
        """mkdir -p over the remote transport; nonzero exit raises."""
        target = self._remote_path(path)  # check_path: workspace-relative only
        code, _, err = await self._remote(
            chat_id, f"mkdir -p -- {shlex.quote(target)}", timeout=30.0
        )
        if code != 0:
            raise SandboxError(
                "mkdir failed: " + err.decode(errors="replace").strip()
            )

    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        if len(content) > WRITE_CAP:
            raise SandboxError(f"content too large to write (>{WRITE_CAP // 1024} KiB)")
        target = self._remote_path(path)
        parent = shlex.quote(str(Path(target).parent))
        remote = f"mkdir -p {parent} && base64 -d > {shlex.quote(target)}"
        encoded = base64.b64encode(content)
        code, _, err = await self._remote(chat_id, remote, timeout=30.0, input_bytes=encoded)
        if code != 0:
            raise SandboxError(f"cannot write {path}: {err.decode(errors='replace').strip()}")

    async def list_files(
        self, chat_id: int, path: str, depth: int = 3, limit: int = 200
    ) -> list[str]:
        base = self.check_path(path)
        if base == ".":
            find = f"find {shlex.quote(WORKSPACE)}"
        else:
            find = f"find {shlex.quote(f'{WORKSPACE}/{base}')}"
        remote = (
            f"{find} -maxdepth {max(1, depth)} -print | sed 's|^{WORKSPACE}/||' "
            f"| sort | head -{limit}"
        )
        code, out, err = await self._remote(chat_id, remote, timeout=30.0)
        if code != 0:
            raise SandboxError(f"cannot list {path}: {err.decode(errors='replace').strip()}")
        return [line for line in out.decode(errors="replace").splitlines() if line]

    def _remote_path(self, path: str) -> str:
        return f"{WORKSPACE}/{self.check_path(path)}"
