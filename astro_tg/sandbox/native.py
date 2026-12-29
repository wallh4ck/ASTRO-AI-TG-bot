"""Native backend: direct host access, no VM (PLAN §5.3a).

Opt-in single-user mode. The workspace directory is only the default cwd —
path traversal OUT of the workspace is deliberately allowed: that is the
entire point of native mode. All other limits (timeout, output caps, file
size caps) still apply.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path, PurePosixPath

from astro_tg.config import SandboxConfig

from .base import ABSENT, READY, ExecResult, SandboxBackend, SandboxError, truncate

log = logging.getLogger(__name__)

READ_CAP = 256 * 1024  # read_file: max 256 KiB
WRITE_CAP = 512 * 1024  # write_file: max 512 KiB
LIST_CAP = 500  # list_files: max 500 entries


def _valid_relative(path: str) -> PurePosixPath:
    """Normalize a workspace-relative path spec into a PurePosixPath."""
    return PurePosixPath(path) if path else PurePosixPath(".")


class NativeBackend(SandboxBackend):
    """Same contract as the VM backend, but on the host filesystem."""

    def __init__(self, config: SandboxConfig) -> None:
        self.config = config
        self._root = Path(config.state_dir) / "workspaces"
        self._ready = False  # one workspace root for every chat, created lazily

    def workspace(self, chat_id: int) -> Path:
        return self._root / str(chat_id)

    async def ensure(self, chat_id: int) -> None:
        ws = self.workspace(chat_id)
        try:
            ws.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise SandboxError(f"cannot create workspace directory: {exc}") from None
        self._ready = True

    async def status(self, chat_id: int) -> str:
        return READY if self.workspace(chat_id).is_dir() else ABSENT

    async def execute(
        self, chat_id: int, command: str, cwd: str | None = None, timeout: float = 120.0
    ) -> ExecResult:
        await self.ensure(chat_id)
        workdir = self._resolve(chat_id, cwd or ".")
        log.debug("native exec: chat=%s cwd=%s timeout=%s", chat_id, cwd, timeout)
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(workdir) if workdir.exists() else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,  # own process group: kill the whole tree
            )
        except OSError as exc:
            raise SandboxError(f"cannot spawn process: {exc}") from None
        timed_out = False
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            timed_out = True
            _kill_process_group(proc)
            stdout, stderr = await _drain_after_kill(proc)
        except asyncio.CancelledError:
            # /cancel mid-tool-call: kill the whole process group, then abort
            _kill_process_group(proc)
            await _drain_after_kill(proc)
            raise
        return ExecResult(
            stdout=truncate(stdout or b""),
            stderr=truncate(stderr or b""),
            exit_code=proc.returncode if not timed_out else -9,
            timed_out=timed_out,
        )

    async def read_file(self, chat_id: int, path: str) -> bytes:
        target = self._resolve(chat_id, path)
        try:
            data = await asyncio.to_thread(target.read_bytes)
        except OSError as exc:
            raise SandboxError(f"cannot read {path}: {exc.strerror or exc}") from None
        if len(data) > READ_CAP:
            raise SandboxError(f"file too large to read (>{READ_CAP // 1024} KiB): {path}")
        return data

    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        if len(content) > WRITE_CAP:
            raise SandboxError(f"content too large to write (>{WRITE_CAP // 1024} KiB)")
        target = self._resolve(chat_id, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            await asyncio.to_thread(target.write_bytes, content)
        except OSError as exc:
            raise SandboxError(f"cannot write {path}: {exc.strerror or exc}") from None

    async def list_files(
        self, chat_id: int, path: str, depth: int = 3, limit: int = 200
    ) -> list[str]:
        base = self._resolve(chat_id, path)
        if not base.exists():
            raise SandboxError(f"no such directory: {path}")
        limit = min(limit, LIST_CAP)
        depth = max(depth, 1)
        entries: list[str] = []
        if base.is_dir():
            for current, dirs, files in os.walk(base):
                dirs.sort()
                rel_dir = Path(current).relative_to(base)
                if len(rel_dir.parts) + 1 >= depth:
                    dirs[:] = []  # do not descend deeper than *depth*
                for name in sorted(files + dirs):
                    rel = str(rel_dir / name) if str(rel_dir) != "." else name
                    if len(Path(rel).parts) > depth:
                        continue
                    entries.append(rel)
                    if len(entries) >= limit:
                        return entries
        else:
            entries.append(base.name)
        return entries

    async def stop(self, chat_id: int) -> None:
        return None  # nothing to stop — no VM in native mode

    async def reset(self, chat_id: int) -> None:
        ws = self.workspace(chat_id)
        if ws.exists():
            await asyncio.to_thread(shutil.rmtree, ws)

    async def reconcile(self) -> None:
        return None

    # -- path handling ---------------------------------------------------------

    def _resolve(self, chat_id: int, path: str) -> Path:
        """Resolve *path* against the chat workspace.

        Native mode deliberately does NOT block `..` (PLAN §5.3a): the
        workspace is only the default cwd, not a security boundary.
        Absolute paths are honoured as-is.
        """
        pure = _valid_relative(path)
        if pure.is_absolute():
            return Path(pure)
        return (self.workspace(chat_id) / pure).resolve()


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the process group started with start_new_session=True."""
    try:
        os.killpg(os.getpgid(proc.pid), 9)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def _drain_after_kill(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    """Collect whatever the killed process managed to write."""
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except TimeoutError:
        return b"", b""
