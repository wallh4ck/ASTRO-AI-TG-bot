"""SandboxManager: backend choice, per-chat locks, idle reaper, global caps.

Contract wrapper (PLAN §4.4): two messages must never create the same VM
in parallel (per-chat asyncio.Lock) and the number of concurrently running
VMs is capped globally.
"""

from __future__ import annotations

import asyncio
import logging
import shutil

from astro_tg.config import Config

from .base import (
    CREATING,
    READY,
    SandboxBackend,
    SandboxError,
)
from .lima import LimaBackend
from .native import NativeBackend
from .qemu import QemuBackend

log = logging.getLogger(__name__)

REAP_INTERVAL = 60.0

NATIVE_MULTI_USER_ERROR = (
    "sandbox backend 'native' gives the model direct host access and is only "
    "allowed in single-owner mode (no allowed_user_ids beyond the admins). "
    "Set sandbox.allow_unsafe_native = true to override this deliberately."
)


class SandboxManager:
    """One backend + per-chat locks + background idle reaper."""

    def __init__(self, config: Config, runner: object | None = None) -> None:
        self.config = config
        if config.sandbox.backend == "native":
            extra_users = [
                uid for uid in config.security.allowed_user_ids
                if uid not in config.security.admin_ids
            ]
            if extra_users and not config.sandbox.allow_unsafe_native:
                raise SandboxError(NATIVE_MULTI_USER_ERROR)
            self.backend: SandboxBackend = NativeBackend(config.sandbox, app_config=config)
        elif config.sandbox.backend == "lima":
            if shutil.which("limactl") is None:
                raise SandboxError(
                    "sandbox backend 'lima' needs the limactl CLI — install Lima "
                    "(brew install lima) or switch sandbox.backend"
                )
            kwargs = {}
            if runner is not None:
                kwargs["runner"] = runner
            self.backend = LimaBackend(config.sandbox, **kwargs)
        else:
            kwargs = {}
            if runner is not None:
                kwargs["runner"] = runner
            self.backend = QemuBackend(config.sandbox, **kwargs)
        self._locks: dict[int, asyncio.Lock] = {}
        self._reaper: asyncio.Task[None] | None = None

    # -- per-chat locking ---------------------------------------------------------

    def _lock(self, chat_id: int) -> asyncio.Lock:
        return self._locks.setdefault(chat_id, asyncio.Lock())

    # -- delegated contract (locked) -------------------------------------------------

    async def ensure(self, chat_id: int) -> None:
        async with self._lock(chat_id):
            active = self.backend.active_count()
            status = await self.backend.status(chat_id)
            if (
                status not in (READY, CREATING)
                and active >= self.config.limits.max_concurrent_vms
            ):
                raise SandboxError(
                    f"the VM limit is reached ({self.config.limits.max_concurrent_vms} "
                    "concurrent sandboxes) — try again later or /sandbox stop another chat"
                )
            await self.backend.ensure(chat_id)

    async def status(self, chat_id: int) -> str:
        return await self.backend.status(chat_id)

    async def execute(
        self, chat_id: int, command: str, cwd: str | None = None, timeout: float = 120.0
    ):
        async with self._lock(chat_id):
            await self.backend.touch(chat_id)
            return await self.backend.execute(chat_id, command, cwd, timeout)

    async def read_file(self, chat_id: int, path: str) -> bytes:
        async with self._lock(chat_id):
            await self.backend.touch(chat_id)
            return await self.backend.read_file(chat_id, path)

    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        async with self._lock(chat_id):
            await self.backend.touch(chat_id)
            await self.backend.write_file(chat_id, path, content)

    async def exists(self, chat_id: int, path: str) -> bool:
        async with self._lock(chat_id):
            await self.backend.touch(chat_id)
            return await self.backend.exists(chat_id, path)

    async def list_files(
        self, chat_id: int, path: str, depth: int = 3, limit: int = 200
    ) -> list[str]:
        async with self._lock(chat_id):
            await self.backend.touch(chat_id)
            return await self.backend.list_files(chat_id, path, depth, limit)

    async def make_directory(self, chat_id: int, path: str) -> None:
        async with self._lock(chat_id):
            await self.backend.touch(chat_id)
            await self.backend.make_directory(chat_id, path)

    async def stop(self, chat_id: int) -> None:
        async with self._lock(chat_id):
            await self.backend.stop(chat_id)

    async def reset(self, chat_id: int) -> None:
        async with self._lock(chat_id):
            await self.backend.reset(chat_id)

    async def reconcile(self) -> None:
        await self.backend.reconcile()

    # -- presentation -----------------------------------------------------------------

    async def status_line(self, chat_id: int) -> str:
        """/status sandbox line: always visible (PLAN §5.3a)."""
        if isinstance(self.backend, NativeBackend):
            return "native (direct host access)"
        kind = "lima" if isinstance(self.backend, LimaBackend) else "qemu"
        return f"vm ({kind}, {await self.backend.status(chat_id)})"

    # -- idle reaper (PLAN §5.7) -------------------------------------------------------

    def start_reaper(self) -> None:
        """Stop VMs idle longer than sandbox.idle_timeout (disks are kept)."""
        if self._reaper is not None or isinstance(self.backend, NativeBackend):
            return
        self._reaper = asyncio.create_task(self._reap_loop())

    async def stop_reaper(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            try:
                await self._reaper
            except asyncio.CancelledError:
                pass
            self._reaper = None

    async def _reap_loop(self) -> None:
        qemu = self.backend
        idle_timeout = self.config.sandbox.idle_timeout
        while True:
            await asyncio.sleep(REAP_INTERVAL)
            try:
                for chat_id in qemu.idle_chat_ids(idle_timeout):  # type: ignore[attr-defined]
                    await self.stop(chat_id)
                    log.info("idle reaper stopped sandbox: chat=%s", chat_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # the reaper must never die
                log.exception("idle reaper iteration failed")
