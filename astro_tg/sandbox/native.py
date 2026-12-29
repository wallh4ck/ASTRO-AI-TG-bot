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
import stat as statmod
from pathlib import Path, PurePosixPath

from astro_tg.config import Config, SandboxConfig

from .base import ABSENT, READY, ExecResult, SandboxBackend, SandboxError, truncate

log = logging.getLogger(__name__)

READ_CAP = 256 * 1024  # read_file: max 256 KiB
WRITE_CAP = 512 * 1024  # write_file: max 512 KiB
LIST_CAP = 500  # list_files: max 500 entries

# Minimal env for tool subprocesses: nothing inherited from os.environ, so no
# credential variables can leak into model-driven shells (PLAN review P1-3b).
TOOL_ENV_PATH = "/usr/local/bin:/usr/bin:/bin"


def _valid_relative(path: str) -> PurePosixPath:
    """Normalize a workspace-relative path spec into a PurePosixPath."""
    return PurePosixPath(path) if path else PurePosixPath(".")


class NativeBackend(SandboxBackend):
    """Same contract as the VM backend, but on the host filesystem."""

    def __init__(self, config: SandboxConfig, app_config: Config | None = None) -> None:
        self.config = config
        self._root = Path(config.state_dir) / "workspaces"
        self._ready = False  # one workspace root for every chat, created lazily
        # Path blacklist (P1-3a): the native backend runs as the same user that
        # owns secrets.json, so host paths to secrets/config/database are never
        # readable/writable through the tools, even though native mode otherwise
        # allows arbitrary host paths.
        self._forbidden: list[Path] = []
        # Database family rule (P1-3a): every path in the db's parent dir
        # whose name starts with the db file's stem is blocked — covers the
        # db itself, -wal, -shm and *.db.v*.bak migration backups.
        self._db_family: tuple[Path, str] | None = None
        if app_config is not None:
            for raw in (app_config.secrets_path, app_config.config_path):
                if raw:
                    self._forbid(raw)
                    parent = Path(raw).parent
                    # Only block the directory when it is specific (not "." or "/")
                    if str(parent) not in ("", ".", "/"):
                        self._forbid(parent)
            db = app_config.database_path
            if db:
                self._forbid(db)
                db_path = Path(db)
                stem = db_path.stem or db_path.name
                if stem and str(db_path.parent) not in ("", ".", "/"):
                    self._db_family = (self._real(db_path.parent), stem)

    def _real(self, path: Path) -> Path:
        """Fully resolve a path (symlinks included) for blacklist comparisons."""
        try:
            return Path(os.path.realpath(path))
        except OSError:
            try:
                return path.resolve()
            except OSError:
                return path

    def _forbid(self, raw: str | Path) -> None:
        """Add a path to the blacklist, RESOLVED (relative paths included)."""
        if raw:
            self._forbidden.append(self._real(Path(raw)))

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
                env={
                    "PATH": TOOL_ENV_PATH,
                    "HOME": str(self.workspace(chat_id)),
                    "LANG": "C.UTF-8",
                    "TERM": "dumb",
                },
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
            info = await asyncio.to_thread(target.stat)
        except OSError as exc:
            raise SandboxError(f"cannot read {path}: {exc.strerror or exc}") from None
        if not statmod.S_ISREG(info.st_mode):
            raise SandboxError(f"not a regular file: {path}")
        if info.st_size > READ_CAP:
            raise SandboxError(f"file too large to read (>{READ_CAP // 1024} KiB): {path}")
        try:
            data = await asyncio.to_thread(target.read_bytes)
        except OSError as exc:
            raise SandboxError(f"cannot read {path}: {exc.strerror or exc}") from None
        return data

    async def exists(self, chat_id: int, path: str) -> bool:
        return self._resolve(chat_id, path).exists()

    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        if len(content) > WRITE_CAP:
            raise SandboxError(f"content too large to write (>{WRITE_CAP // 1024} KiB)")
        target = self._resolve(chat_id, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            await asyncio.to_thread(target.write_bytes, content)
        except OSError as exc:
            raise SandboxError(f"cannot write {path}: {exc.strerror or exc}") from None

    async def make_directory(self, chat_id: int, path: str) -> None:
        """mkdir -p, validated against the native blacklist via _resolve()."""
        target = self._resolve(chat_id, path)
        try:
            await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
        except OSError as exc:
            raise SandboxError(
                f"cannot create directory {path}: {exc.strerror or exc}") from None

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
        Absolute paths are honoured as-is. The ONE hard exception is the
        secrets/config/database blacklist (P1-3a): those paths are never
        reachable, no matter how they are spelled.
        """
        pure = _valid_relative(path)
        if pure.is_absolute():
            resolved = Path(pure)
        else:
            resolved = (self.workspace(chat_id) / pure).resolve()
        self._check_forbidden(resolved)
        return resolved

    def _check_forbidden(self, resolved: Path) -> None:
        """Reject resolved (and realpath'd) paths on the blacklist."""
        real = self._real(resolved)
        for cand in (resolved, real):
            for banned in self._forbidden:  # already resolved at __init__
                if cand == banned or banned in cand.parents:
                    raise SandboxError("access to that path is not allowed") from None
            if self._db_family is not None:
                db_dir, stem = self._db_family
                if cand.parent == db_dir and cand.name.startswith(stem):
                    raise SandboxError("access to that path is not allowed") from None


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
