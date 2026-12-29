"""QEMU/KVM backend (PLAN §5.5-5.8).

Per-chat VM directory under state_dir/sandboxes/<chat_id>/ with a qcow2
overlay over the read-only Debian base image, an ed25519 SSH keypair, a
NoCloud seed ISO and a unix-socket QEMU monitor. Tools run over plain
`ssh` subprocesses (no SSH library dependency). Guest port 22 is forwarded
to a random loopback port.

Every subprocess goes through an injectable runner so unit tests never
need qemu, ssh or a network.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import shutil
import signal
import socket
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
from .images import image_path
from .ssh_tools import (
    ProcessHandle,
    RealRunner,
    RemoteToolsMixin,
    Runner,
)

__all__ = ["ProcessHandle", "QemuBackend", "RealRunner", "Runner"]

log = logging.getLogger(__name__)

SSH_USER = "astro"
SSH_POLL_INTERVAL = 2.0


class QemuBackend(RemoteToolsMixin, SandboxBackend):
    """One QEMU VM per chat; SSH transport; overlay disk kept across stops.

    The tool transport (execute/read/write/list over base64+ssh) is shared
    with the lima backend — see ssh_tools.RemoteToolsMixin.
    """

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

    def _key_path(self, chat_id: int) -> Path:
        return self.vm_dir(chat_id) / "id_ed25519"

    def _port_file(self, chat_id: int) -> Path:
        return self.vm_dir(chat_id) / "port"

    def _pid_file(self, chat_id: int) -> Path:
        return self.vm_dir(chat_id) / "qemu.pid"

    def _read_port(self, chat_id: int) -> int:
        try:
            return int(self._port_file(chat_id).read_text().strip())
        except (OSError, ValueError):
            raise SandboxError("VM port file is missing or corrupt — /sandbox reset") from None

    # -- states ------------------------------------------------------------------

    async def status(self, chat_id: int) -> str:
        state = self._states.get(chat_id)
        if state:
            return state
        # derive from disk after a restart
        if not self.vm_dir(chat_id).exists():
            return ABSENT
        return READY if self._pid_alive(chat_id) else STOPPED

    def _pid_alive(self, chat_id: int) -> bool:
        pid = self._read_pid(chat_id)
        if pid is None:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return self._pid_is_qemu(pid)
        return self._pid_is_qemu(pid)

    @staticmethod
    def _pid_is_qemu(pid: int) -> bool:
        """True only if /proc/<pid>/cmdline mentions qemu (PID reuse guard).

        When /proc is unavailable (non-Linux, tests), the check cannot run
        and the pid is assumed to be ours — same behaviour as before.
        """
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return b"qemu" in cmdline

    def _read_pid(self, chat_id: int) -> int | None:
        try:
            return int(self._pid_file(chat_id).read_text().strip())
        except (OSError, ValueError):
            return None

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
        vm = self.vm_dir(chat_id)
        if state == STOPPED and vm.exists():
            await self._boot(chat_id)  # resume: overlay disk already exists
            return
        if state == CREATING:
            return  # another task is already creating this VM
        await self._create(chat_id)

    async def _create(self, chat_id: int) -> None:
        base = image_path(self.config)
        if not base.is_file():
            raise SandboxError(
                "base image is missing — run the installer image bootstrap "
                f"(expected at {base})"
            )
        self._states[chat_id] = CREATING
        vm = self.vm_dir(chat_id)
        vm.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            vm.mkdir(mode=0o700, exist_ok=True)
            overlay = vm / "overlay.qcow2"
            if not overlay.exists():
                await self._checked(
                    ["qemu-img", "create", "-f", "qcow2", "-F", "qcow2",
                     "-b", str(base), str(overlay)]
                )
            key = self._key_path(chat_id)
            if not key.exists():
                await self._checked(
                    ["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-f", str(key)]
                )
            await self._write_seed(chat_id, vm)
            await self._boot(chat_id)
        except Exception:
            self._states[chat_id] = ERROR
            raise

    async def _write_seed(self, chat_id: int, vm: Path) -> None:
        seed = vm / "seed.iso"
        if seed.exists():
            return
        pubkey = (vm / "id_ed25519.pub").read_text().strip()
        user_data = self._user_data(pubkey)
        (vm / "user-data").write_text(user_data)
        (vm / "meta-data").write_text(f"instance-id: astro-{chat_id}\n")
        await self._checked(
            [self.config.seed_tool, "-output", str(seed), "-volid", "cidata",
             "-joliet", "-rock", str(vm / "user-data"), str(vm / "meta-data")]
        )

    def _user_data(self, pubkey: str) -> str:
        """NoCloud user-data from the packaging template."""
        template_dir = Path(__file__).resolve().parents[2] / "packaging" / "cloud-init"
        template = (template_dir / "user-data").read_text()
        return template.replace("{{SSH_PUBLIC_KEY}}", pubkey)

    @staticmethod
    def _qemu_binary() -> str:
        """System emulator matching the host arch (x86_64 or aarch64/arm64)."""
        import platform

        machine = platform.machine().lower()
        if machine in ("aarch64", "arm64"):
            return "qemu-system-aarch64"
        return "qemu-system-x86_64"

    async def _boot(self, chat_id: int) -> None:
        if self._states.get(chat_id) != READY:
            self._states[chat_id] = CREATING
        vm = self.vm_dir(chat_id)
        port = self._allocate_port(chat_id)
        qemu_bin = self._qemu_binary()
        args = [
            qemu_bin,
        ]
        if self.config.kvm:
            args.append("-enable-kvm")
        args += [
            "-m", self.config.vm_memory,
            "-smp", str(self.config.vm_smp),
            "-drive", f"file={vm / 'overlay.qcow2'},if=virtio,format=qcow2",
            "-drive", f"file={vm / 'seed.iso'},if=virtio,format=raw,readonly=on",
            "-netdev", f"user,id=n0,hostfwd=tcp:127.0.0.1:{port}-:22",
            "-device", "virtio-net-pci,netdev=n0",
            "-display", "none",
            "-monitor", f"unix:{vm / 'monitor.sock'},server,nowait",
            "-pidfile", str(self._pid_file(chat_id)),
            "-daemonize",
        ]
        code, _, err = await self.runner.run(args)
        if code != 0:
            raise SandboxError(
                f"qemu failed to start — is {qemu_bin} installed? "
                f"({err.decode(errors='replace').strip()[:200] or 'no stderr'})"
            )
        try:
            await self._wait_ssh(chat_id, port)
        except SandboxError:
            await self._terminate(chat_id)
            raise
        self._states[chat_id] = READY
        await self.touch(chat_id)
        log.info("sandbox ready: chat=%s port=%s", chat_id, port)

    def _allocate_port(self, chat_id: int) -> int:
        """Random loopback port, remembered in the VM dir for resume."""
        port_file = self._port_file(chat_id)
        if port_file.exists():
            try:
                return int(port_file.read_text().strip())
            except ValueError:
                pass
        port = self._free_port()
        port_file.write_text(str(port))
        return port

    @staticmethod
    def _free_port() -> int:
        """A random port verified free by binding 127.0.0.1 first (a few tries)."""
        for _ in range(5):
            port = random.randint(20000, 40000)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind(("127.0.0.1", port))
                except OSError:
                    continue  # taken: try another
                return port
        return random.randint(20000, 40000)  # last resort

    async def _wait_ssh(self, chat_id: int, port: int) -> None:
        deadline = self._clock() + self.config.ssh_ready_timeout  # type: ignore[misc]
        while self._clock() < deadline:  # type: ignore[misc]
            code, _, _ = await self.runner.run(
                self._ssh_args(chat_id, port) + ["true"]
            )
            if code == 0:
                return
            await asyncio.sleep(self.poll_interval)
        raise SandboxError("VM did not become SSH-reachable in time")

    def _ssh_args(self, chat_id: int, port: int) -> list[str]:
        return [
            "ssh", "-i", str(self._key_path(chat_id)),
            "-p", str(port),
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=5",
            "-o", "BatchMode=yes",
            f"{SSH_USER}@127.0.0.1", "--",
        ]

    async def _remote(
        self,
        chat_id: int,
        remote_command: str,
        timeout: float | None = None,
        input_bytes: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        port = self._read_port(chat_id)
        return await self.runner.run(
            self._ssh_args(chat_id, port) + [remote_command],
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
        self._states[chat_id] = STOPPING
        await self._terminate(chat_id)
        self._states[chat_id] = STOPPED
        log.info("sandbox stopped (disk kept): chat=%s", chat_id)

    async def _terminate(self, chat_id: int) -> None:
        """Graceful ACPI powerdown via the QEMU monitor; SIGTERM fallback."""
        monitor = self.vm_dir(chat_id) / "monitor.sock"
        powered = False
        try:
            _reader, writer = await asyncio.open_unix_connection(str(monitor))
            writer.write(b"system_powerdown\n")
            await writer.drain()
            writer.close()
            powered = True
        except (OSError, NotImplementedError):
            powered = False
        pid = self._read_pid(chat_id)
        if pid is not None:
            for _ in range(20):  # give ACPI up to ~10s
                if not self._pid_alive(chat_id):
                    return
                await asyncio.sleep(0.5)
            try:
                if self._pid_is_qemu(pid):
                    os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        self._pid_file(chat_id).unlink(missing_ok=True)
        if powered:
            log.debug("monitor powerdown sent: chat=%s", chat_id)

    async def reset(self, chat_id: int) -> None:
        self._states[chat_id] = DESTROYING
        await self._terminate(chat_id)  # never rmtree under a running VM
        vm = self.vm_dir(chat_id)
        if vm.exists():
            await asyncio.to_thread(shutil.rmtree, vm)
        self._states.pop(chat_id, None)

    async def reconcile(self) -> None:
        """After a bot restart: kill leftover VM processes, mark all stopped."""
        root = self.sandboxes_root()
        if not root.exists():
            return
        for vm in root.iterdir():
            if not vm.is_dir():
                continue
            pid_file = vm / "qemu.pid"
            if pid_file.exists():
                try:
                    pid = int(pid_file.read_text().strip())
                    if self._pid_is_qemu(pid):
                        os.kill(pid, signal.SIGTERM)
                        log.info("reconcile: terminated leftover VM pid %s", pid)
                except (ValueError, ProcessLookupError, PermissionError, OSError):
                    pass
                pid_file.unlink(missing_ok=True)
            try:
                chat_id = int(vm.name)
            except ValueError:
                continue
            self._states[chat_id] = STOPPED
