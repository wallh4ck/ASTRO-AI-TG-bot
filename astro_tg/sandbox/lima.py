"""Lima backend for macOS (PLAN §5.1).

One Lima instance per chat, named `astro-<chat_id>`, driven entirely
through the `limactl` CLI as subprocesses behind the injectable Runner
protocol (same pattern as the qemu backend — unit tests never need Lima
or a network):

- ensure(): `limactl start --name <name> <template>` on first run (the
  template is rendered per instance from packaging/lima/astro-template.yaml
  into state_dir/sandboxes/<chat_id>/lima.yaml), `limactl start <name>`
  resumes a stopped instance, then a readiness loop waits for
  `limactl shell` to succeed (same pattern as the qemu SSH wait);
- execute/read_file/write_file/list_files: shared base64-over-ssh tool
  transport (ssh_tools.RemoteToolsMixin) via `limactl shell --user astro`;
  identical workspace-relative path rules as qemu (no `..`, no `/`);
- stop(): `limactl stop <name>` (instance disk kept — like the qemu
  overlay); reset(): `limactl delete <name> --force` + instance dir
  removal (caller confirms); reconcile(): `limactl list --json` after a
  bot restart — known instances are marked stopped, absent ones forgotten.

Lima downloads and caches its own Linux image, so no base image
management is needed for this backend.

Security notes (PLAN §5.1): the rendered template mounts NO host
directories; the guest runs as the non-root user `astro` — but Lima
templates carry a default sudo-capable user, so unlike the qemu/NoCloud
seed the guest account may escalate inside the VM; the VM boundary is
the security boundary. Lima manages its own SSH keys for `limactl
shell` (password auth is off; no host key or key handling on our side).
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from pathlib import Path

from astro_tg.config import SandboxConfig

from .base import (
    ABSENT,
    CREATING,
    DESTROYING,
    ERROR,
    READY,
    STOPPED,
    STOPPING,
    SandboxBackend,
    SandboxError,
)
from .ssh_tools import RealRunner, RemoteToolsMixin, Runner

log = logging.getLogger(__name__)

SSH_USER = "astro"
SSH_POLL_INTERVAL = 2.0

INSTANCE_PREFIX = "astro-"


def lima_name(chat_id: int) -> str:
    """Lima instance name for a chat."""
    return f"{INSTANCE_PREFIX}{chat_id}"


class LimaBackend(RemoteToolsMixin, SandboxBackend):
    """One Lima instance per chat; `limactl shell` tool transport."""

    def __init__(
        self,
        config: SandboxConfig,
        runner: Runner | None = None,
        poll_interval: float = SSH_POLL_INTERVAL,
        clock: object = time.monotonic,
    ) -> None:
        self.config = config
        self.runner = runner or RealRunner()
        self.poll_interval = poll_interval
        self._clock = clock  # type: ignore[assignment]
        self._states: dict[int, str] = {}
        self._last_used: dict[int, float] = {}

    # -- paths -----------------------------------------------------------------

    def sandboxes_root(self) -> Path:
        return Path(self.config.state_dir) / "sandboxes"

    def vm_dir(self, chat_id: int) -> Path:
        return self.sandboxes_root() / str(chat_id)

    def template_path(self, chat_id: int) -> Path:
        return self.vm_dir(chat_id) / "lima.yaml"

    # -- states ------------------------------------------------------------------

    async def status(self, chat_id: int) -> str:
        state = self._states.get(chat_id)
        if state:
            return state
        # derive from disk after a restart: a rendered template means the
        # instance exists (reconcile() refines this via `limactl list`)
        if not self.vm_dir(chat_id).exists():
            return ABSENT
        return STOPPED

    def active_count(self) -> int:
        return sum(1 for s in self._states.values() if s in (CREATING, READY))

    async def touch(self, chat_id: int) -> None:
        self._last_used[chat_id] = self._clock()  # type: ignore[misc]

    def idle_chat_ids(self, idle_timeout: float) -> list[int]:
        now = self._clock()  # type: ignore[misc]
        return [
            chat_id
            for chat_id, state in self._states.items()
            if state == READY and now - self._last_used.get(chat_id, now) > idle_timeout
        ]

    # -- lifecycle ------------------------------------------------------------------

    async def ensure(self, chat_id: int) -> None:
        state = await self.status(chat_id)
        if state == READY:
            return
        if state == CREATING:
            return  # another task is already creating this instance
        self._states[chat_id] = CREATING
        try:
            vm = self.vm_dir(chat_id)
            vm.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            template = self.template_path(chat_id)
            if template.exists():
                # resume a stopped instance (disk kept, like the qemu overlay)
                await self._checked(["limactl", "start", lima_name(chat_id)])
            else:
                vm.mkdir(mode=0o700, exist_ok=True)
                template.write_text(self._render_template())
                await self._checked(
                    ["limactl", "start", "--name", lima_name(chat_id), str(template)]
                )
            await self._wait_shell(chat_id)
            self._states[chat_id] = READY
            await self.touch(chat_id)
            log.info("sandbox ready: chat=%s instance=%s", chat_id, lima_name(chat_id))
        except Exception:
            self._states[chat_id] = ERROR
            raise

    def _render_template(self) -> str:
        """Per-instance Lima YAML from the packaging base template."""
        template_dir = Path(__file__).resolve().parents[2] / "packaging" / "lima"
        base = (template_dir / "astro-template.yaml").read_text()
        return (
            base.replace("{{VM_TYPE}}", self.config.lima_vmtype)
            .replace("{{CPUS}}", str(self.config.vm_smp))
            .replace("{{MEMORY}}", _lima_memory(self.config.vm_memory))
        )

    async def _wait_shell(self, chat_id: int) -> None:
        deadline = self._clock() + self.config.ssh_ready_timeout  # type: ignore[misc]
        while self._clock() < deadline:  # type: ignore[misc]
            code, _, _ = await self.runner.run(self._shell_args(chat_id) + ["true"])
            if code == 0:
                return
            await asyncio.sleep(self.poll_interval)
        raise SandboxError("Lima instance did not become reachable in time")

    def _shell_args(self, chat_id: int) -> list[str]:
        return [
            "limactl", "shell", "--user", SSH_USER, lima_name(chat_id), "--",
        ]

    async def _remote(
        self,
        chat_id: int,
        remote_command: str,
        timeout: float | None = None,
        input_bytes: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        return await self.runner.run(
            self._shell_args(chat_id) + ["bash", "-c", remote_command],
            timeout=timeout,
            input_bytes=input_bytes,
        )

    async def _checked(self, args: list[str]) -> None:
        code, _, err = await self.runner.run(args)
        if code != 0:
            raise SandboxError(
                f"{args[0]} failed: {err.decode(errors='replace').strip()[:200]}"
            )

    # -- stop / reset / reconcile -------------------------------------------------------

    async def stop(self, chat_id: int) -> None:
        if await self.status(chat_id) == ABSENT:
            return  # nothing to stop
        self._states[chat_id] = STOPPING
        try:
            await self._checked(["limactl", "stop", lima_name(chat_id)])
        except SandboxError:
            self._states[chat_id] = ERROR
            raise
        self._states[chat_id] = STOPPED
        log.info("sandbox stopped (disk kept): chat=%s", chat_id)

    async def reset(self, chat_id: int) -> None:
        """Destroy the instance entirely (the caller confirms first)."""
        self._states[chat_id] = DESTROYING
        # a non-existent instance is not an error here — reset is idempotent
        await self.runner.run(["limactl", "delete", "--force", lima_name(chat_id)])
        vm = self.vm_dir(chat_id)
        if vm.exists():
            await asyncio.to_thread(shutil.rmtree, vm)
        self._states.pop(chat_id, None)

    async def reconcile(self) -> None:
        """After a bot restart: mark all known instances stopped.

        We never assume an instance is running: the next tool call goes
        through ensure(), which resumes a stopped instance.
        """
        code, out, _ = await self.runner.run(["limactl", "list", "--json"])
        if code != 0:
            log.warning("reconcile: limactl list failed — keeping derived states")
            return
        known: set[int] = set()
        for line in out.decode(errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            name = entry.get("name", "")
            if not str(name).startswith(INSTANCE_PREFIX):
                continue
            try:
                chat_id = int(str(name)[len(INSTANCE_PREFIX):])
            except ValueError:
                continue
            known.add(chat_id)
            if self._states.get(chat_id) not in (CREATING,):
                self._states[chat_id] = STOPPED
        # instance dirs whose instances vanished: forget them entirely
        root = self.sandboxes_root()
        if root.exists():
            for vm in root.iterdir():
                if not vm.is_dir():
                    continue
                try:
                    chat_id = int(vm.name)
                except ValueError:
                    continue
                if chat_id not in known and chat_id not in self._states:
                    self._states[chat_id] = ABSENT


def _lima_memory(vm_memory: str) -> str:
    """Map the config's qemu-style memory ('2G') to Lima's form ('2GiB')."""
    value = vm_memory.strip().upper()
    if value.endswith("G"):
        return value[:-1] + "GiB"
    if value.endswith("M"):
        return value[:-1] + "MiB"
    return value
