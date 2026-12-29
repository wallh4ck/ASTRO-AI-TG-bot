"""Sandbox backend contract (PLAN §4.4).

One backend instance per bot process; every method is keyed by chat_id.
States: absent | creating | ready | stopped | stopping | error | destroying.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

# VM states (PLAN §4.4)
ABSENT = "absent"
CREATING = "creating"
READY = "ready"
STOPPED = "stopped"
STOPPING = "stopping"
ERROR = "error"
DESTROYING = "destroying"

# Output caps: 64 KiB per stream inside the sandbox backends (PLAN §4.5).
OUTPUT_CAP = 64 * 1024
TRUNCATED_NOTE = b"\n[truncated]"


class SandboxError(Exception):
    """Human-readable sandbox failure (missing image, no qemu, ...)."""


@dataclass
class ExecResult:
    stdout: bytes
    stderr: bytes
    exit_code: int
    timed_out: bool = False


def truncate(data: bytes, cap: int = OUTPUT_CAP) -> bytes:
    """Cap a captured stream, marking the cut with [truncated]."""
    if len(data) <= cap:
        return data
    return data[:cap] + TRUNCATED_NOTE


class SandboxBackend(ABC):
    """Async per-chat execution environment."""

    @abstractmethod
    async def ensure(self, chat_id: int) -> None:
        """Create/start the environment for *chat_id* (idempotent)."""

    @abstractmethod
    async def status(self, chat_id: int) -> str:
        """Current state string for *chat_id*."""

    @abstractmethod
    async def execute(
        self, chat_id: int, command: str, cwd: str | None = None, timeout: float = 120.0
    ) -> ExecResult:
        """Run *command* in the chat's environment; kill on timeout/cancel."""

    @abstractmethod
    async def read_file(self, chat_id: int, path: str) -> bytes:
        """Read a file (workspace-relative by default)."""

    @abstractmethod
    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        """Write a file (workspace-relative by default)."""

    @abstractmethod
    async def list_files(
        self, chat_id: int, path: str, depth: int = 3, limit: int = 200
    ) -> list[str]:
        """List entries under *path* (workspace-relative by default)."""

    @abstractmethod
    async def make_directory(self, chat_id: int, path: str) -> None:
        """Create a directory, parents included (backend path policy applies)."""

    @abstractmethod
    async def stop(self, chat_id: int) -> None:
        """Stop the environment, keeping its persistent files."""

    @abstractmethod
    async def reset(self, chat_id: int) -> None:
        """Destroy the environment entirely (caller confirms first)."""

    @abstractmethod
    async def reconcile(self) -> None:
        """Restore consistent state after a bot restart."""

    def active_count(self) -> int:
        """Environments currently creating/ready (for global caps)."""
        return 0

    async def touch(self, chat_id: int) -> None:
        """Mark the environment as recently used (idle reaper hook)."""

    async def exists(self, chat_id: int, path: str) -> bool:
        """Does *path* exist in the chat's environment? (no content read)"""
        raise SandboxError("existence check not supported by this backend")
