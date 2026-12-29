"""Phase 6/7 unit tests: agent-loop hardening + the Lima (macOS) backend.

The Lima backend is tested with a fake subprocess runner — no limactl, no
VM, no network. The cancel tests spawn REAL local subprocesses (`sleep`)
to prove that /cancel kills the running tool process.
"""

from __future__ import annotations

import asyncio
import base64
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astro_tg.agent import orchestrator as orch
from astro_tg.agent.orchestrator import AgentLoop
from astro_tg.config import Config, LimitsConfig, SandboxConfig, SecurityConfig
from astro_tg.providers.base import ProviderEvent, ToolCall
from astro_tg.providers.registry import PRESETS
from astro_tg.providers.service import ProviderService
from astro_tg.sandbox.base import READY, STOPPED, ExecResult, SandboxError
from astro_tg.sandbox.lima import LimaBackend
from astro_tg.sandbox.manager import SandboxManager
from astro_tg.sandbox.native import NativeBackend
from astro_tg.sandbox.ssh_tools import RemoteToolsMixin, check_path
from astro_tg.storage.database import MIGRATIONS
from astro_tg.storage.providers import ProviderStore
from astro_tg.storage.secrets import SecretStore
from astro_tg.storage.sessions import SessionStore
from astro_tg.tools.gateway import ToolGateway

# -- Lima backend with a fake runner (no limactl/VM/network) ----------------------------


class FakeLimaRunner:
    """Records every limactl invocation; fakes the guest side."""

    def __init__(self, list_json: str = "", shell_ok: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.list_json = list_json
        self.shell_ok = shell_ok

    async def run(
        self,
        args: list[str],
        timeout: float | None = None,
        input_bytes: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        self.calls.append(list(args))
        if args[0] != "limactl":
            return 0, b"", b""
        sub = args[1]
        if sub == "list":
            return 0, self.list_json.encode(), b""
        if sub == "shell":
            if not self.shell_ok:
                return 1, b"", b"instance not reachable"
            remote = args[args.index("--") + 1:]
            if remote == ["true"]:
                return 0, b"", b""
            command = remote[-1] if remote[:2] == ["bash", "-c"] else ""
            if command.startswith("head -c"):
                return 0, base64.b64encode(b"hello"), b""
            return 0, b"FAKE-OUTPUT\n", b""
        return 0, b"", b""  # start / stop / delete succeed

    async def start(self, args: list[str]) -> Any:
        return SimpleNamespace(pid=12345, terminate=lambda: None, kill=lambda: None,
                               wait=_noop_wait)


async def _noop_wait() -> int:
    return 0


def _lima(tmp_path: Path, **kw: Any) -> tuple[LimaBackend, FakeLimaRunner]:
    config = SandboxConfig(
        backend="lima", state_dir=str(tmp_path), ssh_ready_timeout=1.0,
        vm_memory="2G", vm_smp=2, lima_vmtype="vz",
    )
    runner = FakeLimaRunner(**kw)
    return LimaBackend(config, runner=runner, poll_interval=0.01), runner


def _limactl_calls(runner: FakeLimaRunner, sub: str) -> list[list[str]]:
    return [c for c in runner.calls if len(c) > 1 and c[0] == "limactl" and c[1] == sub]


class TestLimaBackend:
    async def test_template_has_no_mounts_and_placeholders_filled(
        self, tmp_path: Path
    ) -> None:
        backend, _ = _lima(tmp_path)
        await backend.ensure(1)
        text = backend.template_path(1).read_text()
        # CRITICAL (PLAN §5.1): no host directories are mounted into the guest
        body = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        mounts = [ln for ln in body if "mount" in ln.lower()]
        assert mounts == ["mounts: []"]
        # placeholders substituted from SandboxConfig
        assert "vmType: vz" in text
        assert "cpus: 2" in text
        assert "memory: 2GiB" in text
        assert "{{" not in text
        # same provisioning as the qemu NoCloud seed
        assert "/workspace" in text

    async def test_ensure_starts_instance_and_waits_for_shell(
        self, tmp_path: Path
    ) -> None:
        backend, runner = _lima(tmp_path)
        await backend.ensure(1)
        assert await backend.status(1) == READY
        start_calls = _limactl_calls(runner, "start")
        assert len(start_calls) == 1
        assert "--name" in start_calls[0] and "astro-1" in start_calls[0]
        assert str(backend.template_path(1)) in start_calls[0]
        # ssh-readiness loop: a `limactl shell ... -- true` probe was issued
        shell_calls = _limactl_calls(runner, "shell")
        assert any(c[c.index("--") + 1:] == ["true"] for c in shell_calls)

    async def test_shell_never_ready_leads_to_error_state(self, tmp_path: Path) -> None:
        backend, _ = _lima(tmp_path, shell_ok=False)
        with pytest.raises(SandboxError, match="reachable"):
            await backend.ensure(1)
        assert await backend.status(1) == "error"

    async def test_resume_issues_start_without_template(self, tmp_path: Path) -> None:
        backend, runner = _lima(tmp_path)
        await backend.ensure(1)
        await backend.stop(1)
        await backend.ensure(1)  # resume
        start_calls = _limactl_calls(runner, "start")
        assert len(start_calls) == 2
        assert "astro-1" in start_calls[1] and "--name" not in start_calls[1]
        assert await backend.status(1) == READY

    async def test_execute_uses_limactl_shell_in_workspace(self, tmp_path: Path) -> None:
        backend, runner = _lima(tmp_path)
        await backend.ensure(1)
        result = await backend.execute(1, "ls -la", timeout=10)
        assert result.exit_code == 0
        call = _limactl_calls(runner, "shell")[-1]
        assert "--user" in call and "astro" in call
        remote = call[call.index("--") + 3]  # after '-- bash -c'
        assert remote.startswith("cd /workspace")
        assert "bash -lc" in remote

    async def test_read_write_list_over_base64(self, tmp_path: Path) -> None:
        backend, runner = _lima(tmp_path)
        await backend.ensure(1)
        assert await backend.read_file(1, "f.txt") == b"hello"
        await backend.write_file(1, "sub/f.txt", b"data")
        write_call = _limactl_calls(runner, "shell")[-1]
        remote = write_call[write_call.index("--") + 3]
        assert "base64 -d" in remote and "/workspace/sub/f.txt" in remote
        entries = await backend.list_files(1, ".", depth=2, limit=10)
        assert entries == ["FAKE-OUTPUT"]
        list_call = _limactl_calls(runner, "shell")[-1]
        remote = list_call[list_call.index("--") + 3]
        assert "find /workspace" in remote and "-maxdepth 2" in remote

    async def test_path_policy_identical_to_qemu(self, tmp_path: Path) -> None:
        backend, _ = _lima(tmp_path)
        with pytest.raises(SandboxError):
            backend.check_path("../etc/passwd")
        with pytest.raises(SandboxError):
            backend.check_path("/etc/passwd")
        assert backend.check_path("ok/file.txt") == "ok/file.txt"

    async def test_stop_and_reset_commands(self, tmp_path: Path) -> None:
        backend, runner = _lima(tmp_path)
        await backend.ensure(1)
        await backend.stop(1)
        assert await backend.status(1) == STOPPED
        assert _limactl_calls(runner, "stop") == [["limactl", "stop", "astro-1"]]
        await backend.reset(1)
        assert _limactl_calls(runner, "delete") == [
            ["limactl", "delete", "--force", "astro-1"]
        ]
        assert not backend.vm_dir(1).exists()
        assert await backend.status(1) == "absent"

    async def test_reconcile_marks_known_instances_stopped(self, tmp_path: Path) -> None:
        backend, _runner = _lima(tmp_path, list_json=(
            '{"name": "astro-7", "status": "Running"}\n'
            '{"name": "docker", "status": "Running"}\n'
        ))
        (backend.vm_dir(7)).mkdir(parents=True)
        await backend.reconcile()
        assert await backend.status(7) == STOPPED  # never assumed running
        # the foreign instance is ignored entirely
        assert await backend.status(8) == "absent"


# -- SandboxManager: lima selection, limactl guard, status line -------------------------


class TestSandboxManagerLima:
    async def test_lima_requires_limactl(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import astro_tg.sandbox.manager as manager_mod

        monkeypatch.setattr(manager_mod.shutil, "which", lambda name: None)
        config = Config(
            security=SecurityConfig(admin_ids=[1]),
            sandbox=SandboxConfig(backend="lima", state_dir=str(tmp_path)),
        )
        with pytest.raises(SandboxError, match="limactl"):
            SandboxManager(config)

    async def test_lima_status_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import astro_tg.sandbox.manager as manager_mod

        monkeypatch.setattr(manager_mod.shutil, "which", lambda name: "/usr/bin/limactl")
        config = Config(
            security=SecurityConfig(admin_ids=[1]),
            limits=LimitsConfig(max_concurrent_vms=2),
            sandbox=SandboxConfig(backend="lima", state_dir=str(tmp_path), ssh_ready_timeout=1.0),
        )
        manager = SandboxManager(config, runner=FakeLimaRunner())
        assert await manager.status_line(1) == "vm (lima, absent)"
        await manager.ensure(1)
        assert await manager.status_line(1) == "vm (lima, ready)"
        assert await manager.status(1) == READY


# -- shared ssh_tools transport ---------------------------------------------------------


class EchoBackend(RemoteToolsMixin):
    """Minimal mixin consumer: records every remote command."""

    def __init__(self) -> None:
        self.remotes: list[tuple[str, bytes | None]] = []

    async def status(self, chat_id: int) -> str:
        return READY

    async def ensure(self, chat_id: int) -> None:
        return None

    async def _remote(
        self, chat_id: int, remote_command: str,
        timeout: float | None = None, input_bytes: bytes | None = None,
    ) -> tuple[int, bytes, bytes]:
        self.remotes.append((remote_command, input_bytes))
        if remote_command.startswith("head -c"):
            return 0, base64.b64encode(b"payload"), b""
        return 0, b"", b""


class TestSshToolsTransport:
    async def test_command_construction_for_all_tools(self) -> None:
        backend = EchoBackend()
        await backend.execute(1, "ls", cwd="sub")
        assert backend.remotes[-1][0] == "cd /workspace/sub && exec bash -lc ls"
        assert await backend.read_file(1, "f.txt") == b"payload"
        assert backend.remotes[-1][0] == "head -c 262145 /workspace/f.txt | base64"
        await backend.write_file(1, "f.txt", b"data")
        remote, encoded = backend.remotes[-1]
        assert remote == "mkdir -p /workspace && base64 -d > /workspace/f.txt"
        assert base64.b64decode(encoded or b"") == b"data"
        await backend.list_files(1, ".", depth=2, limit=5)
        assert "find /workspace -maxdepth 2" in backend.remotes[-1][0]

    def test_traversal_rejected_before_any_transport(self) -> None:
        with pytest.raises(SandboxError, match="not workspace-relative"):
            check_path("../escape")
        with pytest.raises(SandboxError):
            check_path("/abs")
        assert check_path(".") == "."
        assert check_path("a/b") == "a/b"


# -- /cancel kills the running tool process ---------------------------------------------


def _sleeping_processes() -> list[str]:
    out = subprocess.run(
        ["ps", "-axo", "command="], capture_output=True, text=True, timeout=10,
        check=False,
    ).stdout
    return [line for line in out.splitlines() if "sleep 30" in line]


class TestCancelKillsProcess:
    async def test_real_runner_cancel_kills_subprocess(self) -> None:
        from astro_tg.sandbox.ssh_tools import RealRunner

        task = asyncio.create_task(RealRunner().run(["sleep", "30"]))
        await asyncio.sleep(0.3)
        assert _sleeping_processes()  # the tool process is alive
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.3)
        assert not _sleeping_processes()  # killed, not orphaned

    async def test_native_cancel_kills_process_group(self, tmp_path: Path) -> None:
        backend = NativeBackend(SandboxConfig(backend="native", state_dir=str(tmp_path)))
        task = asyncio.create_task(backend.execute(1, "sleep 30", timeout=60))
        await asyncio.sleep(0.3)
        assert _sleeping_processes()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.3)
        assert not _sleeping_processes()

    async def test_cancel_reaches_the_sandbox_execute(self, tmp_path: Path) -> None:
        class SlowSandbox:
            def __init__(self) -> None:
                self.cancelled = False

            async def ensure(self, chat_id: int) -> None:
                return None

            async def read_file(self, chat_id: int, path: str) -> bytes:
                raise SandboxError(f"no such file: {path}")

            async def execute(
                self, chat_id: int, command: str, cwd: str | None = None,
                timeout: float = 120.0,
            ) -> ExecResult:
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    self.cancelled = True  # a real backend kills the process here
                    raise
                return ExecResult(stdout=b"", stderr=b"", exit_code=0)  # pragma: no cover

        app = _agent_app(tmp_path, SlowSandbox())
        provider = ScriptedProvider([
            [ProviderEvent(tool_calls=[ToolCall(
                id="t1", name="shell", arguments='{"command": "sleep 30"}',
            )]), ProviderEvent(done=True)],
        ])
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "long job")
        await asyncio.sleep(0.2)
        assert app.agent.is_running(1)
        assert app.agent.cancel(1)
        await asyncio.sleep(0.2)  # let the cancelled task process the abort
        assert not app.agent.is_running(1)
        assert app.sandbox.cancelled is True  # propagated into SandboxManager.execute
        # /cancel's "cancelled" reply comes from the command handler; the loop
        # itself just drops the placeholder and stops silently


# -- agent loop hardening ---------------------------------------------------------------


class ScriptedProvider:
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
    """Also callable, because `message.reply()` invokes `bot(SendMessage(...))`."""

    id = 999
    username = "astrobot"

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id: int, text: str, parse_mode: object = None) -> object:
        self.sent.append(text)
        return SimpleNamespace(message_id=1000 + len(self.sent))

    async def __call__(self, method: Any, *args: Any, **kwargs: Any) -> object:
        self.sent.append(str(getattr(method, "text", "")))
        return SimpleNamespace(message_id=1000 + len(self.sent))

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        return None

    async def edit_message_text(
        self, text: str, chat_id: int | None = None, message_id: int | None = None
    ) -> None:
        return None


class FakeSandbox:
    def __init__(self) -> None:
        self.executed: list[str] = []

    async def ensure(self, chat_id: int) -> None:
        return None

    async def read_file(self, chat_id: int, path: str) -> bytes:
        raise SandboxError(f"no such file: {path}")

    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        return None

    async def list_files(
        self, chat_id: int, path: str, depth: int = 3, limit: int = 200
    ) -> list[str]:
        return ["one.txt"]

    async def execute(
        self, chat_id: int, command: str, cwd: str | None = None, timeout: float = 120.0
    ) -> ExecResult:
        self.executed.append(command)
        return ExecResult(stdout=b"done", stderr=b"", exit_code=0)


def _agent_app(tmp_path: Path, sandbox: Any = None) -> SimpleNamespace:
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
    sandbox = sandbox or FakeSandbox()
    agent = AgentLoop(store, providers, tools=ToolGateway(sandbox))  # type: ignore[arg-type]
    return SimpleNamespace(
        bot=FakeBot(), store=store, providers=providers, agent=agent, sandbox=sandbox,
    )


class TestLoopHardening:
    @pytest.fixture(autouse=True)
    def _fast_animation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(orch, "ANIMATION_PERIOD", 0.01)

    async def test_tool_cap_friendly_message(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(orch, "MAX_TOOL_ITERATIONS", 2)
        app = _agent_app(tmp_path)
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
        final = app.bot.sent[-1]
        assert "stopped: reached the tool-call limit" in final
        assert "more specific request" in final

    async def test_midloop_provider_failure_reports_tools_no_autoretry(
        self, tmp_path: Path
    ) -> None:
        app = _agent_app(tmp_path)
        provider = ScriptedProvider([
            [ProviderEvent(tool_calls=[
                ToolCall(id="t1", name="shell", arguments='{"command": "ls"}'),
                ToolCall(id="t2", name="write_file",
                         arguments='{"path": "f.txt", "content": "x"}'),
            ]), ProviderEvent(done=True)],
            [ProviderEvent(error="stream exploded mid-loop")],
        ])
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "do things")
        await app.agent.wait(1)

        # exactly two provider calls: the failure was NOT retried
        assert len(provider.requests) == 2
        note = app.bot.sent[-1]
        assert "generation failed" in note
        assert "tools already executed" in note
        assert "shell" in note and "write_file" in note
        assert "/retry" in note
        # the tools really did run and are persisted in history
        session = app.store.get_active(1)
        assert app.store.session_tool_calls(session.id) == 2

    async def test_compact_summary_includes_tool_activity(self, tmp_path: Path) -> None:
        app = _agent_app(tmp_path)
        work = ScriptedProvider([
            [ProviderEvent(tool_calls=[ToolCall(
                id="t1", name="shell", arguments='{"command": "echo hi"}',
            )]), ProviderEvent(done=True)],
            [ProviderEvent(text="done working"), ProviderEvent(done=True)],
        ])
        app.providers.build_for = lambda user_id, preset_id: work  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "work")
        await app.agent.wait(1)

        compactor = ScriptedProvider([[ProviderEvent(text="summary of the work")]])
        app.providers.build_for = lambda user_id, preset_id: compactor  # type: ignore[method-assign]
        await app.agent.compact(app.bot, 1, 1)

        messages = compactor.requests[0].messages
        contents = [m["content"] for m in messages if m.get("content")]
        assert any("tool calls requested: shell" in c for c in contents)
        assert any("tool shell output:" in c and "done" in c for c in contents)
        session = app.store.get_active(1)
        summary = [c for r, c in app.store.history(session.id, active_only=True)
                   if r == "summary"]
        assert summary == ["summary of the work"]

    async def test_usage_counts_tool_calls(self, dp, tmp_path: Path) -> None:
        from aiogram.types import Chat, Message, Update, User

        app = _agent_app(tmp_path)
        provider = ScriptedProvider([
            [ProviderEvent(tool_calls=[ToolCall(
                id="t1", name="shell", arguments='{"command": "ls"}',
            )]), ProviderEvent(done=True)],
            [ProviderEvent(text="done"), ProviderEvent(done=True)],
        ])
        app.providers.build_for = lambda user_id, preset_id: provider  # type: ignore[method-assign]
        await app.agent.answer(app.bot, 1, 1, "run ls")
        await app.agent.wait(1)

        session = app.store.get_active(1)
        assert app.store.session_tool_calls(session.id) == 1
        assert app.store.chat_tool_calls(1) == 1

        from astro_tg.bot.wizard import WizardManager

        msg = Message.model_construct(
            message_id=11, date=datetime.now(UTC),
            chat=Chat.model_construct(id=1, type="private"),
            from_user=User.model_construct(id=1, is_bot=False, first_name="T"),
            text="/usage",
        )
        seen = len(app.bot.sent)
        await dp.feed_update(
            app.bot, Update.model_construct(update_id=2, message=msg),
            store=app.store, secrets=SecretStore(tmp_path / "s.json"),
            providers=app.providers, wizards=WizardManager(), agent=app.agent,
            sandbox=SandboxManager(
                Config(security=SecurityConfig(admin_ids=[1]),
                       sandbox=SandboxConfig(backend="native", state_dir=str(tmp_path / "sb"),
                                             allow_unsafe_native=True))
            ),
        )
        reply = "\n".join(app.bot.sent[seen:])
        assert "tool calls: 1 (session) / 1 (this chat)" in reply


# -- group mode: /sessions and /resume are admin-only -----------------------------------


GROUP_ID = -100200


def _message(
    text: str, chat_id: int = GROUP_ID, user_id: int = 1, chat_type: str = "group"
) -> Any:
    from aiogram.types import Chat, Message, Update, User

    msg = Message.model_construct(
        message_id=10, date=datetime.now(UTC),
        chat=Chat.model_construct(id=chat_id, type=chat_type),
        from_user=User.model_construct(id=user_id, is_bot=False, first_name="T"),
        text=text,
    )
    return Update.model_construct(update_id=1, message=msg)


class TestGroupSessionCommandsAdminOnly:
    @pytest.fixture()
    async def app(self, dp, tmp_path: Path):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        providers = ProviderService(
            SecretStore(tmp_path / "secrets.json"), ProviderStore(conn)
        )
        store.get_active(GROUP_ID) or store.create(GROUP_ID)
        store.archive(GROUP_ID)  # one archived session to resume/list
        store.create(GROUP_ID)
        agent = AgentLoop(store, providers)
        from astro_tg.bot.wizard import WizardManager

        wizards = WizardManager()
        bot = FakeBot()
        sandbox = SandboxManager(
            Config(
                security=SecurityConfig(admin_ids=[1], allowed_user_ids=[2],
                                        private_chats_only=False),
                sandbox=SandboxConfig(backend="native", state_dir=str(tmp_path / "sb"),
                                      allow_unsafe_native=True),
            )
        )

        async def send(text: str, user_id: int = 1) -> str:
            seen = len(bot.sent)
            await dp.feed_update(
                bot, _message(text, user_id=user_id),
                store=store, secrets=SecretStore(tmp_path / "s2.json"),
                providers=providers, wizards=wizards, agent=agent, sandbox=sandbox,
            )
            return "\n".join(bot.sent[seen:])

        return SimpleNamespace(send=send, store=store)

    async def test_sessions_admin_only_in_group(self, app) -> None:
        reply = await app.send("/sessions", user_id=2)
        assert "only admins" in reply
        reply = await app.send("/sessions", user_id=1)
        assert "saved sessions" in reply

    async def test_resume_admin_only_in_group(self, app) -> None:
        reply = await app.send("/resume whatever", user_id=2)
        assert "only admins" in reply
        # admin gets the normal flow (no matching session here)
        reply = await app.send("/resume no-such-session", user_id=1)
        assert "no saved session matching" in reply

    async def test_private_resume_works_for_any_user(self, dp, tmp_path: Path) -> None:
        # private chats have no admin restriction: allowed non-admin can /resume
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        store.get_active(1) or store.create(1)
        old = store.archive(1)
        store.create(1)
        bot = FakeBot()
        providers = ProviderService(
            SecretStore(tmp_path / "s.json"), ProviderStore(conn)
        )
        agent = AgentLoop(store, providers)
        from astro_tg.bot.wizard import WizardManager

        sandbox = SandboxManager(
            Config(security=SecurityConfig(admin_ids=[1], allowed_user_ids=[2],
                                           private_chats_only=False),
                   sandbox=SandboxConfig(backend="native", state_dir=str(tmp_path / "sb"),
                                         allow_unsafe_native=True))
        )
        msg = _message(f"/resume {old.short_id}", chat_id=1, user_id=2, chat_type="private")
        seen = len(bot.sent)
        await dp.feed_update(
            bot, msg, store=store, secrets=SecretStore(tmp_path / "s3.json"),
            providers=providers, wizards=WizardManager(), agent=agent, sandbox=sandbox,
        )
        reply = "\n".join(bot.sent[seen:])
        assert "resumed session" in reply
