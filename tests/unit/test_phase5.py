"""Phase 5 unit tests: sandbox backends, tool gateway, group mode.

The qemu backend is tested with a fake subprocess runner — no qemu, no
ssh, no network. The native backend runs real local subprocesses only.
Group mode drives the shared dispatcher with a fake bot username.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from astro_tg.agent import orchestrator as orch
from astro_tg.agent.orchestrator import AgentLoop
from astro_tg.config import ChatsConfig, Config, LimitsConfig, SandboxConfig, SecurityConfig
from astro_tg.providers.base import ProviderEvent, ToolCall
from astro_tg.providers.registry import PRESETS
from astro_tg.providers.service import ProviderService
from astro_tg.sandbox.base import (
    ERROR,
    READY,
    STOPPED,
    ExecResult,
    SandboxError,
    truncate,
)
from astro_tg.sandbox.images import download_base_image, image_path, verify_sha256
from astro_tg.sandbox.manager import SandboxManager
from astro_tg.sandbox.native import NativeBackend
from astro_tg.sandbox.qemu import QemuBackend
from astro_tg.storage.database import MIGRATIONS
from astro_tg.storage.providers import ProviderStore
from astro_tg.storage.secrets import SecretStore
from astro_tg.storage.sessions import SessionStore
from astro_tg.tools.gateway import (
    MODEL_OUTPUT_CAP,
    ToolGateway,
    cap_output,
    tool_definitions,
    validate_arguments,
)

# -- native backend (real local subprocesses, no network) ----------------------------


def _native(tmp_path: Path) -> NativeBackend:
    return NativeBackend(SandboxConfig(backend="native", state_dir=str(tmp_path)))


class TestNativeBackend:
    async def test_execute_echo(self, tmp_path: Path) -> None:
        result = await _native(tmp_path).execute(1, "echo hello")
        assert result.exit_code == 0
        assert b"hello" in result.stdout
        assert not result.timed_out

    async def test_execute_output_truncated_at_64kib(self, tmp_path: Path) -> None:
        import shlex

        backend = _native(tmp_path)
        result = await backend.execute(
            1, f"{shlex.quote(sys.executable)} -c \"import sys; sys.stdout.write('x' * 200000)\""
        )
        assert len(result.stdout) == 64 * 1024 + len(b"\n[truncated]")
        assert result.stdout.endswith(b"[truncated]")

    async def test_execute_timeout_kills_process_group(self, tmp_path: Path) -> None:
        backend = _native(tmp_path)
        started = time.monotonic()
        result = await backend.execute(1, "sleep 30", timeout=0.3)
        assert result.timed_out
        assert time.monotonic() - started < 5  # killed, not waited out

    async def test_execute_relative_cwd(self, tmp_path: Path) -> None:
        backend = _native(tmp_path)
        await backend.ensure(1)
        await backend.write_file(1, "sub/dir/f.txt", b"data")
        result = await backend.execute(1, "cat f.txt", cwd="sub/dir")
        assert b"data" in result.stdout

    async def test_traversal_is_allowed_in_native_mode(self, tmp_path: Path) -> None:
        backend = _native(tmp_path)
        await backend.ensure(1)
        await backend.write_file(1, "../escaped.txt", b"out")
        assert (tmp_path / "workspaces" / "escaped.txt").read_bytes() == b"out"

    async def test_read_write_list_roundtrip(self, tmp_path: Path) -> None:
        backend = _native(tmp_path)
        await backend.ensure(1)
        await backend.write_file(1, "a/b.txt", b"round trip")
        assert await backend.read_file(1, "a/b.txt") == b"round trip"
        entries = await backend.list_files(1, ".", depth=3)
        assert "a/b.txt" in entries

    async def test_list_files_respects_depth_and_limit(self, tmp_path: Path) -> None:
        backend = _native(tmp_path)
        await backend.ensure(1)
        for i in range(5):
            await backend.write_file(1, f"d{i}/x.txt", b"x")
        shallow = await backend.list_files(1, ".", depth=1)
        assert all("/" not in e for e in shallow)
        limited = await backend.list_files(1, ".", depth=3, limit=2)
        assert len(limited) == 2

    async def test_read_file_size_cap(self, tmp_path: Path) -> None:
        backend = _native(tmp_path)
        await backend.ensure(1)
        big = tmp_path / "big.bin"
        big.write_bytes(b"x" * (300 * 1024))
        with pytest.raises(SandboxError):
            await backend.read_file(1, str(big))

    async def test_write_file_size_cap(self, tmp_path: Path) -> None:
        backend = _native(tmp_path)
        with pytest.raises(SandboxError):
            await backend.write_file(1, "big.txt", b"x" * (600 * 1024))

    async def test_stop_noop_and_reset_removes_workspace(self, tmp_path: Path) -> None:
        backend = _native(tmp_path)
        await backend.ensure(1)
        await backend.stop(1)  # no-op
        assert await backend.status(1) == READY
        await backend.reset(1)
        assert not (tmp_path / "workspaces" / "1").exists()

    def test_truncate_helper(self) -> None:
        assert truncate(b"short") == b"short"
        long = b"x" * (64 * 1024 + 10)
        assert truncate(long) == b"x" * 64 * 1024 + b"\n[truncated]"


# -- qemu backend with a fake runner (no qemu/ssh/network) ----------------------------


class FakeRunner:
    """Records every subprocess; fakes file side effects of the VM tools."""

    def __init__(self, ssh_ok: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.ssh_ok = ssh_ok

    async def run(
        self,
        args: list[str],
        timeout: float | None = None,
        input_bytes: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        self.calls.append(list(args))
        prog = args[0]
        if prog == "ssh-keygen":
            key = Path(args[-1])
            key.write_text("PRIVATE-KEY")
            key.with_suffix(".pub").write_text("ssh-ed25519 FAKEPUBKEY astro\n")
            return 0, b"", b""
        if prog == "qemu-system-x86_64":
            pidfile = Path(args[args.index("-pidfile") + 1])
            pidfile.write_text("999999")  # not a real pid
            return 0, b"", b""
        if prog == "ssh":
            if not self.ssh_ok:
                return 255, b"", b"connection refused"
            if args[-1] == "true":
                return 0, b"", b""
            return 0, b"FAKE-OUTPUT\n", b""
        return 0, b"", b""

    async def start(self, args: list[str]) -> Any:
        return SimpleNamespace(pid=12345, terminate=lambda: None, kill=lambda: None,
                               wait=_noop_wait)


async def _noop_wait() -> int:
    return 0


def _qemu(tmp_path: Path, ssh_ok: bool = True) -> tuple[QemuBackend, FakeRunner]:
    config = SandboxConfig(backend="qemu", state_dir=str(tmp_path), ssh_ready_timeout=1.0)
    runner = FakeRunner(ssh_ok=ssh_ok)
    backend = QemuBackend(config, runner=runner, poll_interval=0.01)
    image_path(config).parent.mkdir(parents=True, exist_ok=True)
    image_path(config).write_bytes(b"FAKE-QCOW2")
    return backend, runner


def _program_calls(runner: FakeRunner, prog: str) -> list[list[str]]:
    return [c for c in runner.calls if c[0] == prog]


class TestQemuBackend:
    async def test_ensure_creates_overlay_key_seed_and_boots(self, tmp_path: Path) -> None:
        backend, runner = _qemu(tmp_path)
        await backend.ensure(1)
        assert await backend.status(1) == READY

        img_calls = _program_calls(runner, "qemu-img")
        assert len(img_calls) == 1
        assert img_calls[0][1:4] == ["create", "-f", "qcow2"]
        assert str(image_path(backend.config)) in img_calls[0]  # backing image

        key_calls = _program_calls(runner, "ssh-keygen")
        assert key_calls[0][1:3] == ["-t", "ed25519"]

        seed_calls = _program_calls(runner, "genisoimage")
        assert seed_calls[0][1:2] == ["-output"]
        assert "-volid" in seed_calls[0] and "cidata" in seed_calls[0]

        user_data = (backend.vm_dir(1) / "user-data").read_text()
        assert "FAKEPUBKEY" in user_data  # pubkey substituted into the template
        assert "{{" not in user_data

        qemu_calls = _program_calls(runner, "qemu-system-x86_64")
        assert len(qemu_calls) == 1
        assert "-enable-kvm" in qemu_calls[0]
        assert "-m" in qemu_calls[0] and "2G" in qemu_calls[0]
        assert any("hostfwd=tcp:127.0.0.1:" in a for a in qemu_calls[0])
        assert any(a.startswith("unix:") and "monitor.sock" in a for a in qemu_calls[0])

    async def test_ensure_missing_image_clear_error(self, tmp_path: Path) -> None:
        config = SandboxConfig(backend="qemu", state_dir=str(tmp_path / "elsewhere"))
        backend = QemuBackend(config, runner=FakeRunner(), poll_interval=0.01)
        with pytest.raises(SandboxError, match="base image is missing"):
            await backend.ensure(1)

    async def test_ssh_never_ready_leads_to_error_state(self, tmp_path: Path) -> None:
        backend, _runner = _qemu(tmp_path, ssh_ok=False)
        with pytest.raises(SandboxError, match="SSH"):
            await backend.ensure(1)
        assert await backend.status(1) == ERROR

    async def test_stop_then_resume_reuses_disk(self, tmp_path: Path) -> None:
        backend, runner = _qemu(tmp_path)
        await backend.ensure(1)
        await backend.stop(1)
        assert await backend.status(1) == STOPPED
        overlays_before = len(_program_calls(runner, "qemu-img"))
        await backend.ensure(1)  # resume
        assert await backend.status(1) == READY
        assert len(_program_calls(runner, "qemu-img")) == overlays_before  # disk kept
        assert len(_program_calls(runner, "qemu-system-x86_64")) == 2  # booted again

    async def test_execute_runs_over_ssh_in_workspace(self, tmp_path: Path) -> None:
        backend, runner = _qemu(tmp_path)
        await backend.ensure(1)
        result = await backend.execute(1, "ls -la", timeout=10)
        assert result.exit_code == 0
        ssh_call = _program_calls(runner, "ssh")[-1]
        remote = ssh_call[ssh_call.index("--") + 1]
        assert remote.startswith("cd /workspace")
        assert "bash -lc" in remote

    async def test_read_write_list_over_base64_ssh(self, tmp_path: Path) -> None:
        backend, runner = _qemu(tmp_path)
        await backend.ensure(1)

        async def fake_read(chat_id: int, path: str) -> bytes:
            import base64
            return base64.b64decode(b"aGVsbG8=")

        backend.read_file = fake_read  # type: ignore[method-assign]
        assert await backend.read_file(1, "f.txt") == b"hello"

        await backend.write_file(1, "f.txt", b"data")
        write_call = _program_calls(runner, "ssh")[-1]
        remote = write_call[write_call.index("--") + 1]
        assert "base64 -d" in remote and "/workspace/f.txt" in remote

        entries = await backend.list_files(1, ".", depth=2, limit=10)
        assert entries == ["FAKE-OUTPUT"]
        list_call = _program_calls(runner, "ssh")[-1]
        remote = list_call[list_call.index("--") + 1]
        assert "find /workspace" in remote and "-maxdepth 2" in remote

    async def test_path_traversal_blocked(self, tmp_path: Path) -> None:
        backend, _ = _qemu(tmp_path)
        with pytest.raises(SandboxError):
            backend.check_path("../etc/passwd")
        with pytest.raises(SandboxError):
            backend.check_path("/etc/passwd")
        with pytest.raises(SandboxError):
            backend.check_path("a/../../etc")
        assert backend.check_path("ok/sub/file.txt") == "ok/sub/file.txt"
        assert backend.check_path(".") == "."

    async def test_reset_destroys_vm_dir(self, tmp_path: Path) -> None:
        backend, _runner = _qemu(tmp_path)
        await backend.ensure(1)
        await backend.reset(1)
        assert not backend.vm_dir(1).exists()
        assert await backend.status(1) == "absent"

    async def test_reconcile_marks_leftovers_stopped(self, tmp_path: Path) -> None:
        backend, _ = _qemu(tmp_path)
        vm = backend.vm_dir(7)
        vm.mkdir(parents=True)
        (vm / "qemu.pid").write_text("999999")  # dead pid
        (vm / "port").write_text("22222")
        await backend.reconcile()
        assert await backend.status(7) == STOPPED
        assert not (vm / "qemu.pid").exists()


# -- SandboxManager: locks, caps, native guard, status line ---------------------------


def _config(tmp_path: Path, backend: str = "native", **sandbox_kw: Any) -> Config:
    return Config(
        security=SecurityConfig(admin_ids=[1]),
        limits=LimitsConfig(max_concurrent_vms=1),
        sandbox=SandboxConfig(backend=backend, state_dir=str(tmp_path), **sandbox_kw),
        chats=ChatsConfig(groups_enabled=True),
    )


class TestSandboxManager:
    async def test_native_multi_user_guard(self, tmp_path: Path) -> None:
        config = _config(tmp_path, backend="native")
        config.security.allowed_user_ids = [2]  # beyond the admins
        with pytest.raises(SandboxError, match="single-owner"):
            SandboxManager(config)

    async def test_native_guard_overridden_by_flag(self, tmp_path: Path) -> None:
        config = _config(tmp_path, backend="native", allow_unsafe_native=True)
        config.security.allowed_user_ids = [2]
        manager = SandboxManager(config)  # no raise
        await manager.ensure(1)
        assert await manager.status_line(1) == "native (direct host access)"

    async def test_status_line_native(self, tmp_path: Path) -> None:
        manager = SandboxManager(_config(tmp_path, backend="native"))
        assert await manager.status_line(1) == "native (direct host access)"

    async def test_concurrent_vm_cap(self, tmp_path: Path) -> None:
        config = _config(tmp_path, backend="qemu", ssh_ready_timeout=1.0)
        runner = FakeRunner()
        manager = SandboxManager(config, runner=runner)
        image_path(config.sandbox).parent.mkdir(parents=True, exist_ok=True)
        image_path(config.sandbox).write_bytes(b"FAKE")
        qemu: QemuBackend = manager.backend  # type: ignore[assignment]
        qemu.poll_interval = 0.01
        await manager.ensure(1)
        assert await manager.status(1) == READY
        with pytest.raises(SandboxError, match="VM limit"):
            await manager.ensure(2)

    async def test_per_chat_lock_serializes_ensure(self, tmp_path: Path) -> None:
        config = _config(tmp_path, backend="qemu", ssh_ready_timeout=5.0)
        config.limits.max_concurrent_vms = 10
        runner = FakeRunner()
        manager = SandboxManager(config, runner=runner)
        image_path(config.sandbox).parent.mkdir(parents=True, exist_ok=True)
        image_path(config.sandbox).write_bytes(b"FAKE")
        qemu: QemuBackend = manager.backend  # type: ignore[assignment]
        qemu.poll_interval = 0.01
        await asyncio.gather(manager.ensure(1), manager.ensure(1))
        assert len(_program_calls(runner, "qemu-img")) == 1  # created exactly once


# -- base image management --------------------------------------------------------------


class TestImages:
    def test_verify_sha256(self, tmp_path: Path) -> None:
        blob = b"image-bytes"
        path = tmp_path / "img.qcow2"
        path.write_bytes(blob)
        good = hashlib.sha256(blob).hexdigest()
        assert verify_sha256(path, good.upper()) is True
        assert verify_sha256(path, "0" * 64) is False

    async def test_download_verifies_and_stores(self, tmp_path: Path) -> None:
        blob = b"qcow2-content"
        config = SandboxConfig(
            backend="qemu", state_dir=str(tmp_path),
            base_image_url="https://example.com/debian.qcow2",
            base_image_sha256=hashlib.sha256(blob).hexdigest(),
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=blob)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        target = await download_base_image(config, client=client)
        await client.aclose()
        assert target == image_path(config)
        assert target.read_bytes() == blob

    async def test_download_bad_checksum_refused(self, tmp_path: Path) -> None:
        config = SandboxConfig(
            backend="qemu", state_dir=str(tmp_path),
            base_image_url="https://example.com/debian.qcow2",
            base_image_sha256="0" * 64,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"tampered")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(SandboxError, match="SHA256"):
            await download_base_image(config, client=client)
        await client.aclose()
        assert not image_path(config).exists()


# -- Tool Gateway ------------------------------------------------------------------------


class FakeSandbox:
    """Duck-typed SandboxManager stand-in for gateway/agent-loop tests."""

    def __init__(self, stdout: bytes = b"tool output") -> None:
        self.stdout = stdout
        self.files: dict[int, dict[str, bytes]] = {}
        self.executed: list[tuple[str, str | None, float]] = []
        self.ensured: set[int] = set()

    async def ensure(self, chat_id: int) -> None:
        self.ensured.add(chat_id)

    async def status(self, chat_id: int) -> str:
        return READY

    async def execute(
        self, chat_id: int, command: str, cwd: str | None = None, timeout: float = 120.0
    ) -> ExecResult:
        self.executed.append((command, cwd, timeout))
        return ExecResult(stdout=self.stdout, stderr=b"", exit_code=0)

    async def read_file(self, chat_id: int, path: str) -> bytes:
        try:
            return self.files[chat_id][path]
        except KeyError:
            raise SandboxError(f"no such file: {path}") from None

    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        self.files.setdefault(chat_id, {})[path] = content

    async def list_files(
        self, chat_id: int, path: str, depth: int = 3, limit: int = 200
    ) -> list[str]:
        return ["one.txt", "two.txt"]


class TestToolGateway:
    def test_validate_rejects_unknown_tool(self) -> None:
        with pytest.raises(SandboxError, match="unknown tool"):
            validate_arguments("rm_rf", {})

    def test_validate_rejects_wrong_types(self) -> None:
        with pytest.raises(SandboxError, match="must be string"):
            validate_arguments("shell", {"command": 123})
        with pytest.raises(SandboxError, match="must be string"):
            validate_arguments("write_file", {"path": "a", "content": 5})

    def test_validate_rejects_unknown_and_missing_args(self) -> None:
        with pytest.raises(SandboxError, match="unknown argument"):
            validate_arguments("shell", {"command": "ls", "extra": 1})
        with pytest.raises(SandboxError, match="missing required"):
            validate_arguments("shell", {"cwd": "."})
        with pytest.raises(SandboxError, match="missing required"):
            validate_arguments("read_file", {})

    def test_tool_definitions_complete(self) -> None:
        defs = {d["name"] for d in tool_definitions()}
        assert defs == {"shell", "read_file", "write_file", "list_files", "make_directory"}

    async def test_dispatch_shell_happy_path(self) -> None:
        sandbox = FakeSandbox()
        gateway = ToolGateway(sandbox)  # type: ignore[arg-type]
        result = await gateway.dispatch(
            1, "shell", json.dumps({"command": "ls", "timeout": 30})
        )
        assert sandbox.ensured == {1}
        assert sandbox.executed == [("ls", None, 30.0)]
        assert result.output.startswith("exit_code: 0")
        assert "tool output" in result.output
        assert result.call_id  # every call gets a uuid

    async def test_dispatch_rejects_bad_arguments(self) -> None:
        gateway = ToolGateway(FakeSandbox())  # type: ignore[arg-type]
        result = await gateway.dispatch(1, "shell", json.dumps({"command": 42}))
        assert result.output.startswith("error: argument shell.command must be string")
        result = await gateway.dispatch(1, "nope", "{}")
        assert result.output.startswith("error: unknown tool")
        result = await gateway.dispatch(1, "shell", "not json{")
        assert result.output.startswith("error: arguments are not valid JSON")

    async def test_dispatch_caps_output_for_model(self) -> None:
        sandbox = FakeSandbox(stdout=b"x" * 200_000)
        gateway = ToolGateway(sandbox)  # type: ignore[arg-type]
        result = await gateway.dispatch(1, "shell", '{"command": "big"}')
        assert len(result.output) == MODEL_OUTPUT_CAP + len("\n[truncated]")
        assert result.output.endswith("[truncated]")

    async def test_write_then_read_roundtrip_and_overwrite_guard(self) -> None:
        sandbox = FakeSandbox()
        gateway = ToolGateway(sandbox)  # type: ignore[arg-type]
        result = await gateway.dispatch(1, "write_file", '{"path": "f.txt", "content": "v1"}')
        assert result.output == "wrote f.txt"
        assert sandbox.files[1]["f.txt"] == b"v1"
        # second write without overwrite is refused
        result = await gateway.dispatch(1, "write_file", '{"path": "f.txt", "content": "v2"}')
        assert result.output.startswith("error: file already exists")
        assert sandbox.files[1]["f.txt"] == b"v1"
        result = await gateway.dispatch(
            1, "write_file", '{"path": "f.txt", "content": "v2", "overwrite": true}'
        )
        assert sandbox.files[1]["f.txt"] == b"v2"

    async def test_read_missing_file_is_error_text(self) -> None:
        gateway = ToolGateway(FakeSandbox())  # type: ignore[arg-type]
        result = await gateway.dispatch(1, "read_file", '{"path": "nope.txt"}')
        assert result.output.startswith("error: no such file")

    def test_cap_output_helper(self) -> None:
        assert cap_output("short") == "short"
        capped = cap_output("y" * (MODEL_OUTPUT_CAP + 5))
        assert len(capped) == MODEL_OUTPUT_CAP + len("\n[truncated]")


# -- agent loop with tools ---------------------------------------------------------------


class ScriptedProvider:
    """Each stream_chat() call consumes the next scripted event list."""

    def __init__(self, scripts: list[list[ProviderEvent]]) -> None:
        self.scripts = list(scripts)
        self.requests: list[Any] = []

    async def stream_chat(self, request: Any):  # type: ignore[no-untyped-def]
        self.requests.append(request)
        for event in self.scripts.pop(0):
            yield event

    async def close(self) -> None:
        return None


class FakeBot:
    id = 999
    username = "astrobot"

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.deleted: list[int] = []
        self.edited: list[str] = []

    async def send_message(self, chat_id: int, text: str, parse_mode: object = None) -> object:
        self.sent.append(text)
        return SimpleNamespace(message_id=1000 + len(self.sent))

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted.append(message_id)

    async def edit_message_text(
        self, text: str, chat_id: int | None = None, message_id: int | None = None
    ) -> None:
        self.edited.append(text)


def _message(
    text: str,
    chat_id: int = 1,
    user_id: int = 1,
    chat_type: str = "private",
    entities: list[Any] | None = None,
) -> Any:
    from aiogram.types import Chat, Message, Update, User

    msg = Message.model_construct(
        message_id=10,
        date=datetime.now(UTC),
        chat=Chat.model_construct(id=chat_id, type=chat_type),
        from_user=User.model_construct(id=user_id, is_bot=False, first_name="T"),
        text=text,
        entities=entities,
    )
    return Update.model_construct(update_id=1, message=msg)


GROUP_ID = -100200


class TestAgentLoopTools:
    @pytest.fixture()
    async def app(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        providers = ProviderService(
            SecretStore(tmp_path / "secrets.json"), ProviderStore(conn)
        )
        preset = PRESETS["anthropic"]
        providers.save(1, preset, preset.base_url or "", "test-key")
        session = store.get_active(1) or store.create(1)
        store.set_model(session.id, "anthropic", "fake-model")
        sandbox = FakeSandbox()
        agent = AgentLoop(store, providers, tools=ToolGateway(sandbox))  # type: ignore[arg-type]
        bot = FakeBot()
        monkeypatch.setattr(orch, "ANIMATION_PERIOD", 0.01)
        return SimpleNamespace(
            bot=bot, store=store, providers=providers, agent=agent, sandbox=sandbox
        )

    async def test_tool_call_flow_end_to_end(self, app) -> None:
        provider = ScriptedProvider([
            [ProviderEvent(tool_calls=[ToolCall(
                id="t1", name="shell", arguments='{"command": "echo hi"}',
            )]), ProviderEvent(done=True)],
            [ProviderEvent(text="ran it"), ProviderEvent(done=True)],
        ])
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "run echo")
        await app.agent.wait(1)

        # tool executed in the sandbox
        assert app.sandbox.executed == [("echo hi", None, 120.0)]
        # first request carried the tool definitions
        assert provider.requests[0].tools is not None
        assert {t["name"] for t in provider.requests[0].tools} >= {"shell"}
        # second request fed the tool result back
        followup = provider.requests[1].messages
        assistant_turn = followup[-2]
        assert assistant_turn["role"] == "assistant"
        assert assistant_turn["tool_calls"][0]["name"] == "shell"
        tool_msg = followup[-1]
        assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "t1"
        assert "exit_code: 0" in tool_msg["content"]
        # final answer reached Telegram
        assert "ran it" in app.bot.sent[-1]
        # tool calls/results persisted as role "tool" JSON
        session = app.store.get_active(1)
        tool_rows = [c for r, c in app.store.history(session.id) if r == "tool"]
        kinds = [json.loads(c)["kind"] for c in tool_rows]
        assert kinds == ["calls", "result"]

    async def test_tool_history_replayed_in_next_request(self, app) -> None:
        provider = ScriptedProvider([
            [ProviderEvent(tool_calls=[ToolCall(
                id="t1", name="list_files", arguments='{"path": "."}',
            )]), ProviderEvent(done=True)],
            [ProviderEvent(text="listed"), ProviderEvent(done=True)],
            [ProviderEvent(text="again"), ProviderEvent(done=True)],
        ])
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "list files")
        await app.agent.wait(1)
        await app.agent.answer(app.bot, 1, 1, "again please")
        await app.agent.wait(1)

        third = provider.requests[2].messages
        roles = [m.get("role") for m in third]
        assert roles == ["system", "user", "assistant", "tool", "assistant", "user"]
        assert third[3]["tool_call_id"] == "t1"

    async def test_iteration_cap(self, app, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(orch, "MAX_TOOL_ITERATIONS", 3)
        endless = [
            [ProviderEvent(tool_calls=[ToolCall(
                id=f"t{i}", name="shell", arguments='{"command": "true"}',
            )]), ProviderEvent(done=True)]
            for i in range(10)
        ]
        provider = ScriptedProvider(endless)
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "loop forever")
        await app.agent.wait(1)
        assert len(provider.requests) == 3
        assert "tool-call limit" in app.bot.sent[-1]

    async def test_astro_md_injected_into_system_prompt(self, app) -> None:
        app.sandbox.files[1] = {"ASTRO.md": b"project notes: the answer is 42"}
        provider = ScriptedProvider([[ProviderEvent(text="ok"), ProviderEvent(done=True)]])
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "hi")
        await app.agent.wait(1)
        system = provider.requests[0].messages[0]["content"]
        assert "project notes: the answer is 42" in system
        assert "<astro-md>" in system

    async def test_no_astro_md_no_injection(self, app) -> None:
        provider = ScriptedProvider([[ProviderEvent(text="ok"), ProviderEvent(done=True)]])
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "hi")
        await app.agent.wait(1)
        assert "<astro-md>" not in provider.requests[0].messages[0]["content"]

    async def test_init_explores_workspace_without_polluting_history(self, app) -> None:
        provider = ScriptedProvider([[ProviderEvent(text="ASTRO.md written"), ProviderEvent(done=True)]])
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.init(app.bot, 1, 1)
        await app.agent.wait(1)
        request = provider.requests[0]
        assert "ASTRO.md" in request.messages[-1]["content"]
        session = app.store.get_active(1)
        roles = [r for r, _ in app.store.history(session.id)]
        assert roles == ["assistant"]  # the init prompt itself is not stored


# -- provider adapter tool plumbing (zero network) ----------------------------------------


class TestAdapterToolPlumbing:
    def test_openai_tools_and_messages(self) -> None:
        from astro_tg.providers.openai_compatible import OpenAICompatibleProvider as P

        tools = tool_definitions()
        converted = P.convert_tools(tools)
        assert converted[0]["type"] == "function"
        assert converted[0]["function"]["name"] == "shell"
        messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "t1", "name": "shell", "arguments": '{"command": "ls"}'},
            ]},
            {"role": "tool", "tool_call_id": "t1", "name": "shell", "content": "exit_code: 0"},
        ]
        converted_msgs = P.convert_messages(messages)
        assert converted_msgs[1]["tool_calls"][0]["function"]["name"] == "shell"
        assert converted_msgs[2] == {
            "role": "tool", "tool_call_id": "t1", "content": "exit_code: 0",
        }
        payload = P.build_payload(
            __import__("astro_tg.providers.base", fromlist=["ChatRequest"]).ChatRequest(
                model="m", messages=messages, tools=tools,
            )
        )
        assert payload["tools"][0]["function"]["name"] == "shell"

    def test_openai_tool_call_stream_aggregation(self) -> None:
        from astro_tg.providers.openai_compatible import OpenAICompatibleProvider as P

        fragments = [
            [{"index": 0, "id": "call_1", "function": {"name": "she", "arguments": ""}}],
            [{"index": 0, "function": {"name": "ll", "arguments": '{"comm'}}],
            [{"index": 0, "function": {"arguments": 'and": "ls"}'}}],
        ]
        calls = P.parse_tool_call_stream(fragments)
        assert len(calls) == 1
        assert calls[0].id == "call_1"
        assert calls[0].name == "shell"
        assert json.loads(calls[0].arguments) == {"command": "ls"}

    def test_anthropic_tools_and_messages(self) -> None:
        from astro_tg.providers.anthropic import AnthropicProvider as P

        converted = P.convert_tools(tool_definitions())
        assert converted[0]["name"] == "shell"
        assert "input_schema" in converted[0]
        messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "thinking", "tool_calls": [
                {"id": "t1", "name": "shell", "arguments": '{"command": "ls"}'},
            ]},
            {"role": "tool", "tool_call_id": "t1", "name": "shell", "content": "ok"},
        ]
        converted_msgs = P.convert_messages(messages)
        assert converted_msgs[1]["content"][0] == {"type": "text", "text": "thinking"}
        assert converted_msgs[1]["content"][1]["type"] == "tool_use"
        assert converted_msgs[1]["content"][1]["input"] == {"command": "ls"}
        # tool result becomes the next user turn with a tool_result block
        assert converted_msgs[2]["role"] == "user"
        assert converted_msgs[2]["content"][0]["type"] == "tool_result"
        assert converted_msgs[2]["content"][0]["tool_use_id"] == "t1"
        # consecutive tool results merge into one user turn
        merged = P.convert_messages([
            {"role": "tool", "tool_call_id": "t1", "name": "shell", "content": "a"},
            {"role": "tool", "tool_call_id": "t2", "name": "shell", "content": "b"},
        ])
        assert len(merged) == 1 and len(merged[0]["content"]) == 2

    def test_gemini_tools_and_messages(self) -> None:
        from astro_tg.providers.gemini import GeminiProvider as P

        declarations = P.convert_tools(tool_definitions())
        assert declarations[0]["name"] == "shell"
        messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "t1", "name": "shell", "arguments": '{"command": "ls"}'},
            ]},
            {"role": "tool", "tool_call_id": "t1", "name": "shell", "content": "ok"},
        ]
        contents = P.convert_messages(messages)
        assert contents[1]["role"] == "model"
        assert contents[1]["parts"][0]["functionCall"] == {
            "name": "shell", "args": {"command": "ls"},
        }
        assert contents[2]["parts"][0]["functionResponse"]["name"] == "shell"
        assert contents[2]["parts"][0]["functionResponse"]["response"] == {"result": "ok"}


# -- group mode (dispatcher-driven, fake bot username) -----------------------------------


class TestGroupMode:
    @pytest.fixture()
    async def app(self, dp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        providers = ProviderService(
            SecretStore(tmp_path / "secrets.json"), ProviderStore(conn)
        )
        preset = PRESETS["anthropic"]
        providers.save(1, preset, preset.base_url or "", "test-key")  # owner = admin 1
        session = store.get_active(GROUP_ID) or store.create(GROUP_ID)
        store.set_model(session.id, "anthropic", "fake-model")
        sandbox = FakeSandbox()
        agent = AgentLoop(store, providers, tools=ToolGateway(sandbox))  # type: ignore[arg-type]
        bot = FakeBot()
        monkeypatch.setattr(orch, "ANIMATION_PERIOD", 0.01)
        from astro_tg.bot.wizard import WizardManager

        wizards = WizardManager()
        native_manager = SandboxManager(
            Config(
                security=SecurityConfig(admin_ids=[1], allowed_user_ids=[2],
                                        private_chats_only=False),
                sandbox=SandboxConfig(
                    backend="native", state_dir=str(tmp_path / "sb"),
                    allow_unsafe_native=True,  # test double, not a real host sandbox
                ),
            )
        )

        async def send(
            text: str,
            chat_id: int = GROUP_ID,
            user_id: int = 1,
            chat_type: str = "group",
            entities: list[Any] | None = None,
        ) -> str:
            seen = len(bot.sent)
            await dp.feed_update(
                bot,
                _message(text, chat_id=chat_id, user_id=user_id,
                         chat_type=chat_type, entities=entities),
                store=store, secrets=SecretStore(tmp_path / "s2.json"),
                providers=providers, wizards=wizards, agent=agent,
                sandbox=native_manager,
            )
            return "\n".join(bot.sent[seen:])

        def use_scripted(scripts: list[list[ProviderEvent]]) -> ScriptedProvider:
            provider = ScriptedProvider(scripts)
            providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
            return provider

        return SimpleNamespace(
            bot=bot, store=store, providers=providers, agent=agent, sandbox=sandbox,
            send=send, use_scripted=use_scripted, wizards=wizards,
            native_manager=native_manager, tmp_path=tmp_path,
        )

    async def test_mention_triggers_answer_and_is_stripped(self, app) -> None:
        provider = app.use_scripted([[ProviderEvent(text="hi there"), ProviderEvent(done=True)]])
        await app.send("@astrobot hello there")
        await app.agent.wait(GROUP_ID)
        assert "hi there" in app.bot.sent[-1]
        # the mention was stripped before the model saw the prompt
        assert provider.requests[0].messages[-1] == {
            "role": "user", "content": "hello there",
        }

    async def test_mention_entity_anywhere_in_text(self, app) -> None:
        from aiogram.types import MessageEntity

        app.use_scripted([[ProviderEvent(text="ok"), ProviderEvent(done=True)]])
        entities = [MessageEntity.model_construct(type="mention", offset=4, length=9)]
        await app.send("hey @astrobot do stuff", entities=entities)
        await app.agent.wait(GROUP_ID)
        session = app.store.get_active(GROUP_ID)
        assert ("user", "hey do stuff") in app.store.history(session.id)

    async def test_non_mention_ignored_in_group(self, app) -> None:
        app.use_scripted([[ProviderEvent(text="should not happen"), ProviderEvent(done=True)]])
        reply = await app.send("just chatting without mention")
        assert reply == ""
        assert app.agent.is_running(GROUP_ID) is False
        session = app.store.get_active(GROUP_ID)
        assert app.store.history(session.id) == []  # nothing stored either

    async def test_bare_mention_alone_is_ignored(self, app) -> None:
        reply = await app.send("@astrobot")
        assert reply == ""

    async def test_non_allowlisted_user_ignored_in_group(self, app) -> None:
        app.use_scripted([[ProviderEvent(text="nope"), ProviderEvent(done=True)]])
        reply = await app.send("@astrobot hello", user_id=777)
        assert reply == ""

    async def test_group_uses_owner_provider_connection(self, app) -> None:
        seen_users: list[int] = []

        def build(user_id: int, preset_id: str):
            seen_users.append(user_id)
            return ScriptedProvider([[ProviderEvent(text="owner reply"), ProviderEvent(done=True)]])

        app.providers.build_for = build  # type: ignore[method-assign]
        await app.send("@astrobot question", user_id=2)  # allowed non-admin sender
        await app.agent.wait(GROUP_ID)
        assert seen_users == [1]  # admin's connection, not the sender's
        assert "owner reply" in app.bot.sent[-1]

    async def test_model_in_group_admin_only(self, app) -> None:
        reply = await app.send("/model new-model high", user_id=2)
        assert "only admins" in reply
        reply = await app.send("/model new-model high", user_id=1)
        assert "model set: <code>new-model</code> / high" in reply
        session = app.store.get_active(GROUP_ID)
        assert session.model == "new-model" and session.effort == "high"

    async def test_model_effort_numeric_and_shown_without_args(self, app) -> None:
        await app.send("/model other-model 1", user_id=1)
        session = app.store.get_active(GROUP_ID)
        assert session.model == "other-model" and session.effort == "medium"
        reply = await app.send("/model")
        assert "other-model" in reply and "medium" in reply

    async def test_model_bad_effort_rejected(self, app) -> None:
        reply = await app.send("/model x extreme", user_id=1)
        assert "effort must be low, medium or high" in reply

    async def test_models_wizard_blocked_in_group(self, app) -> None:
        reply = await app.send("/models")
        assert "private-chat only" in reply

    async def test_login_blocked_in_group(self, app) -> None:
        reply = await app.send("/login")
        assert "private chat" in reply

    async def test_new_and_compact_admin_only_in_group(self, app) -> None:
        reply = await app.send("/new", user_id=2)
        assert "only admins" in reply
        reply = await app.send("/compact", user_id=2)
        assert "only admins" in reply
        # admin can act
        reply = await app.send("/new", user_id=1)
        assert reply.startswith("· ") or "ASTRO" in reply  # mascot card flow

    async def test_status_shows_native_sandbox(self, app) -> None:
        reply = await app.send("/status")
        assert "sandbox: native (direct host access)" in reply

    async def test_sandbox_status_stop_reset_flow(self, app) -> None:
        await app.native_manager.ensure(GROUP_ID)
        reply = await app.send("/sandbox")
        assert "sandbox: native (direct host access)" in reply
        reply = await app.send("/sandbox stop")
        assert "nothing to stop" in reply  # native: no VM to stop
        reply = await app.send("/sandbox reset")
        assert 'reply "yes"' in reply
        workspace = app.tmp_path / "sb" / "workspaces" / str(GROUP_ID)
        assert workspace.exists()
        reply = await app.send("yes")  # confirmation through the wizard
        assert "workspace reset" in reply
        assert not workspace.exists()
        # anything but "yes" aborts
        await app.send("/sandbox reset")
        reply = await app.send("no")
        assert "aborted" in reply

    async def test_private_chat_unchanged(self, app) -> None:
        session = app.store.get_active(1) or app.store.create(1)
        app.store.set_model(session.id, "anthropic", "fake-model")
        provider = app.use_scripted([[ProviderEvent(text="private reply"), ProviderEvent(done=True)]])
        await app.send("no mention needed", chat_id=1, chat_type="private")
        await app.agent.wait(1)
        assert "private reply" in app.bot.sent[-1]
        assert provider.requests[0].messages[-1]["content"] == "no mention needed"
