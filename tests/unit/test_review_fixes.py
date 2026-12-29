"""Regression tests for the security-review fixes (one per numbered finding).

Each test names the finding it guards (P0-1 .. P3-18).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import stat as statmod
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astro_tg.agent.orchestrator import TOO_BUSY, AgentLoop
from astro_tg.bot.access import is_admin, owner_id
from astro_tg.bot.cleanup import MAX_MESSAGE_LEN, _split, split_with_footer
from astro_tg.bot.mascot import session_start_message
from astro_tg.config import Config, LimitsConfig, SandboxConfig, SecurityConfig
from astro_tg.installer.preflight import Platform, preflight
from astro_tg.installer.service import render_openrc
from astro_tg.installer.wizard import InstallArgs, Installer, render_config_toml
from astro_tg.logging import RedactingFilter, RedactingFormatter, redact
from astro_tg.providers.anthropic import AnthropicProvider
from astro_tg.providers.base import ChatRequest, ProviderConfig, ProviderEvent
from astro_tg.providers.gemini import GeminiProvider
from astro_tg.providers.openai_compatible import OpenAICompatibleProvider
from astro_tg.sandbox.base import ExecResult, SandboxError
from astro_tg.sandbox.manager import SandboxManager
from astro_tg.sandbox.native import NativeBackend
from astro_tg.sandbox.qemu import QemuBackend
from astro_tg.storage.database import MIGRATIONS, Database
from astro_tg.storage.secrets import SecretStore
from astro_tg.storage.sessions import Session, SessionStore
from astro_tg.tools.gateway import ToolGateway

BOT_TOKEN = "123456789:AAEwOVi7tXkh2xRWxWe4fKZ_abcdefgHIJKLM"


def _config(tmp_path: Path, **kw: Any) -> Config:
    return Config(
        security=SecurityConfig(admin_ids=[1], private_chats_only=False),
        limits=LimitsConfig(rate_limit_per_minute=100_000, **kw.get("limits", {})),
        sandbox=SandboxConfig(
            backend="native", allow_unsafe_native=True, state_dir=str(tmp_path / "state")
        ),
        database_path=str(tmp_path / "astro-tg.db"),
        secrets_path=str(tmp_path / "etc" / "secrets.json"),
        config_path=str(tmp_path / "etc" / "astro-tg.toml"),
    )


# -- P0-1: CLI accepts the `run` subcommand ---------------------------------------------


class TestCliRun:
    def test_run_subcommand_accepted(self) -> None:
        # parse-only: a config-less parse error still proves the subcommand
        # is accepted (unknown choices exit with code 2 and a usage error)
        import contextlib
        import io

        from astro_tg.__main__ import main

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert main(["run"]) == 2  # no config in cwd/tmp default paths
        assert "invalid choice" not in err.getvalue()

    def test_unknown_subcommand_rejected(self) -> None:
        from astro_tg.__main__ import main

        with pytest.raises(SystemExit):
            main(["dance"])


# -- P0-2: SIGTERM reaches aiogram's own signal handling -------------------------------


class TestShutdown:
    async def test_start_polling_uses_aiogram_signal_handling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from astro_tg.bot import dispatcher as disp
        from astro_tg.storage.database import Database

        captured: dict[str, Any] = {}

        async def fake_polling(*args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        async def fake_get_me(self: object) -> Any:
            return SimpleNamespace(username="astro_bot")

        def fake_build_dispatcher(*_: Any, **_kw: Any) -> Any:
            # no routers here: this test must not attach the shared routers
            # (the session-scoped dp fixture owns them)
            from aiogram import Dispatcher

            return Dispatcher()

        monkeypatch.setattr(disp, "build_dispatcher", fake_build_dispatcher)
        monkeypatch.setattr(disp.Dispatcher, "start_polling", fake_polling)
        monkeypatch.setattr(disp.Bot, "get_me", fake_get_me)

        db = Database(Path(":memory:"))
        config = _config(tmp_path)
        store = SecretStore(Path(tempfile_dir()) / "s.json")
        store.set("telegram_bot_token", BOT_TOKEN)
        await disp.run(config, store, db)
        assert captured.get("handle_signals") is True
        assert "_stop_event" not in captured


def tempfile_dir() -> str:
    import tempfile

    return tempfile.mkdtemp()


# -- P1-3: native backend cannot reach secrets/config/database --------------------------


class TestNativeSecretsBlacklist:
    async def test_secret_paths_rejected(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        backend = NativeBackend(config.sandbox, app_config=config)
        for raw in (
            config.secrets_path,
            config.database_path,
            config.config_path,
            str(tmp_path / "etc" / "other-file-in-config-dir"),
        ):
            with pytest.raises(SandboxError, match="not allowed"):
                await backend.read_file(1, raw)
            with pytest.raises(SandboxError, match="not allowed"):
                await backend.write_file(1, raw, b"x")

    async def test_symlink_bypass_rejected(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        backend = NativeBackend(config.sandbox, app_config=config)
        await backend.ensure(1)
        secret = Path(config.secrets_path)
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("{}")
        link = backend.workspace(1) / "innocent.txt"
        link.symlink_to(secret)
        with pytest.raises(SandboxError, match="not allowed"):
            await backend.read_file(1, "innocent.txt")

    async def test_scrubbed_environment(self, tmp_path: Path, monkeypatch: Any) -> None:
        import os

        monkeypatch.setenv("ASTRO_TEST_LEAK", "super-secret-var")
        config = _config(tmp_path)
        backend = NativeBackend(config.sandbox, app_config=config)
        result = await backend.execute(
            1, 'echo "HOME=$HOME LEAK=${ASTRO_TEST_LEAK:-unset} PATH_SET=$PATH" && pwd'
        )
        text = result.stdout.decode()
        assert "super-secret-var" not in text
        assert "LEAK=unset" in text
        assert f"HOME={backend.workspace(1)}" in text
        # the tool subprocess runs INSIDE the workspace, never in the host cwd
        assert str(backend.workspace(1)) in text
        assert str(Path(os.getcwd())) not in text

    async def test_shell_denylist_on_command_text(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        manager = SandboxManager(config)
        gateway = ToolGateway(manager)
        result = await gateway.dispatch(
            1, "shell", '{"command": "cat ' + config.secrets_path + '"}'
        )
        assert "not allowed" in result.output


# -- P1-4: redaction covers tracebacks and new key formats ------------------------------


class TestRedaction:
    def test_new_patterns(self) -> None:
        assert "AIza" not in redact("k=AIzaSyA1234567890abcdefghij1234567890abcd")
        assert "xai-" not in redact("k=xai-abcdefghijklmnopqrstuvwx")
        assert redact("h=x-goog-api-key: ABCDEF1234567890abcdef").count("REDACTED") == 1
        assert "ABCDEF" not in redact("x-api-key: ABCDEF1234567890abcdef")
        assert "AAEwOVi7" not in redact(BOT_TOKEN)  # bot-prefixed form
        raw = "987654321:AAEwOVi7tXkh2xRWxWe4fKZ_abcdefgHIJKLM"  # no bot prefix
        assert "AAEwOVi7" not in redact(raw)

    def test_formatter_redacts_traceback_and_dict_args(self) -> None:
        fmt = RedactingFormatter("%(message)s")
        try:
            raise ValueError(f"token was {BOT_TOKEN}")
        except ValueError:
            record = logging.LogRecord(
                "t", logging.ERROR, __file__, 1, "failed: %(key)s (x%(n)s)",
                {"key": BOT_TOKEN, "n": 1}, sys.exc_info()
            )
        out = fmt.format(record)
        assert "AAEwOVi7" not in out
        assert "[REDACTED]" in out
        assert "Traceback" in out  # exc_text still present, just redacted


# -- P1-5: HTML-safety of user-facing strings -------------------------------------------


class TestHtmlSafety:
    def test_mascot_escapes_model(self) -> None:
        msg = session_start_message("ab12", 'fake<model>&"x"', "low")
        assert "<code>fake&lt;model&gt;&amp;&quot;x&quot;</code>" in msg

    def test_help_and_usage_hints_contain_no_raw_placeholders(self) -> None:
        from astro_tg.bot.commands.help import HELP

        assert "<id>" not in HELP and "&lt;id&gt;" in HELP

    def test_split_never_cuts_an_entity(self) -> None:
        # one 4096-char line whose only &amp; straddles the boundary
        head = "x" * 4093
        text = head + "&amp;" + "y" * 50
        chunks = _split(text)
        assert "".join(chunks) == text  # nothing lost
        assert len(chunks) == 2
        # the cut moved before the '&' instead of slicing through &amp;
        assert chunks[0] == head
        assert chunks[1] == "&amp;" + "y" * 50
        # no chunk ends mid-entity
        assert not any(c.endswith(("&", "&am")) for c in chunks)


# -- P2-6: /compact keeps the session usable --------------------------------------------


class TestCompactFixes:
    async def test_summary_folds_into_system_prompt(self, tmp_path: Path) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        session = store.create(1)
        store.add_message(session.id, "user", "q1")
        store.add_message(session.id, "summary", "the summary")
        store.add_message(session.id, "user", "q2")
        agent = AgentLoop(store, providers=None)  # type: ignore[arg-type]
        messages = await agent._request_messages(session, 1)
        assert all(m["role"] != "summary" for m in messages)
        assert "Previous conversation summary:\nthe summary" in messages[0]["content"]
        assert [m["content"] for m in messages[1:]] == ["q1", "q2"]

    def test_anthropic_merges_consecutive_user_text_turns(self) -> None:
        messages = [
            {"role": "user", "content": "first"},
            {"role": "user", "content": "second"},
        ]
        out = AnthropicProvider.convert_messages(messages)
        assert len(out) == 1
        assert out[0]["content"] == [
            {"type": "text", "text": "first"},
            {"type": "text", "text": "second"},
        ]

    def test_gemini_merges_consecutive_same_role_turns(self) -> None:
        messages = [
            {"role": "user", "content": "a"},
            {"role": "user", "content": "b"},
            {"role": "assistant", "content": "c"},
        ]
        out = GeminiProvider.convert_messages(messages)
        assert [c["role"] for c in out] == ["user", "model"]
        assert out[0]["parts"] == [{"text": "a"}, {"text": "b"}]


# -- P2-7: group mentions work with a real aiogram Bot ----------------------------------


class FakeMentionBot:
    """A bot WITHOUT a .username attribute, like a real aiogram Bot."""

    id = 42

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id: int, text: str, **_: Any) -> Any:
        self.sent.append(text)
        return SimpleNamespace(message_id=len(self.sent))

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        return None

    async def edit_message_text(self, text: str, **_: Any) -> None:
        return None


def _group_update(text: str, chat_id: int = -100, user_id: int = 1) -> Any:
    return _update(text, chat_id, user_id, "supergroup")


def _update_private(text: str, chat_id: int = 1, user_id: int = 1) -> Any:
    return _update(text, chat_id, user_id, "private")


def _update(text: str, chat_id: int, user_id: int, chat_type: str) -> Any:
    from aiogram.types import Chat, Message, Update, User

    msg = Message.model_construct(
        message_id=10,
        date=datetime.now(UTC),
        chat=Chat.model_construct(id=chat_id, type=chat_type),
        from_user=User.model_construct(id=user_id, is_bot=False, first_name="T"),
        text=text,
    )
    return Update.model_construct(update_id=1, message=msg)


class TestGroupMentions:
    async def test_mention_path_without_bot_username_attr(self, dp: Any, tmp_path: Path) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        agent = AgentLoop(store, providers=None)  # type: ignore[arg-type]
        bot = FakeMentionBot()
        answered: list[tuple[int, str]] = []

        async def fake_answer(
            b: object, chat_id: int, user_id: int, text: str, record: bool = True
        ) -> None:
            answered.append((chat_id, text))

        agent.answer = fake_answer  # type: ignore[method-assign]
        from astro_tg.bot.wizard import WizardManager

        await dp.feed_update(
            bot, _group_update("@astro_bot do the thing"),
            store=store, agent=agent, wizards=WizardManager(),
            bot_username="astro_bot",
        )
        assert answered == [(-100, "do the thing")]


# -- P2-8: DB-claimed admins count everywhere -------------------------------------------


class TestDbAdmins:
    def _store(self) -> SessionStore:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        return SessionStore(conn)

    def test_is_admin_via_users_table(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        config.security.admin_ids = []  # pairing-only setup
        store = self._store()
        with store.db:
            store.db.execute("INSERT INTO users (telegram_id, is_admin) VALUES (7, 1)")
        assert is_admin(config, store, 7)
        assert not is_admin(config, store, 8)

    def test_owner_id_prefers_config_then_db(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        store = self._store()
        assert owner_id(config, store) == 1
        config.security.admin_ids = []
        with store.db:
            store.db.execute("INSERT INTO users (telegram_id, is_admin) VALUES (9, 1)")
        assert owner_id(config, store) == 9


# -- P2-9: registry race -----------------------------------------------------------------


class TestRegistryRace:
    async def test_done_callback_only_pops_its_own_entry(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        agent = AgentLoop(SessionStore(conn), providers=None)  # type: ignore[arg-type]

        async def quick() -> None:
            await asyncio.sleep(0)

        async def slow() -> None:
            await asyncio.sleep(5)

        first = agent.start(1, quick())
        second = agent.start(1, slow())  # replaces the registry entry
        await asyncio.gather(first)
        await asyncio.sleep(0.05)
        assert agent._tasks.get(1) is second  # the old task did not evict it
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)


# -- P2-10: session commands stop a running generation first ----------------------------


class TestSessionCommandsDuringGeneration:
    async def test_new_cancels_active_generation(self, dp: Any, tmp_path: Path) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        agent = AgentLoop(store, providers=None)  # type: ignore[arg-type]

        from astro_tg.config import Config

        started = asyncio.Event()
        finished = asyncio.Event()

        async def endless() -> None:
            started.set()
            try:
                await asyncio.sleep(30)
            finally:
                finished.set()  # proves the task really ran to its end

        task = agent.start(1, endless())
        await started.wait()
        assert agent.is_running(1)

        bot = FakeMentionBot()
        from astro_tg.bot.wizard import WizardManager

        update = _update_private("/new", chat_id=1, user_id=1)
        await dp.feed_update(
            bot, update, store=store, agent=agent, wizards=WizardManager(),
            config=Config(security=SecurityConfig(admin_ids=[1])),
        )
        # no sleep: _stop_generation must have AWAITED the dying task
        assert finished.is_set()
        assert task.done()
        assert not agent.is_running(1)

    async def test_cancel_and_wait_awaits_generation_and_animation(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        agent = AgentLoop(SessionStore(conn), providers=None)  # type: ignore[arg-type]

        gen_done = asyncio.Event()
        anim_done = asyncio.Event()

        async def endless() -> None:
            try:
                await asyncio.sleep(30)
            finally:
                gen_done.set()

        async def endless_animation() -> None:
            try:
                await asyncio.sleep(30)
            finally:
                anim_done.set()

        agent.start(1, endless())
        agent._animations[1] = asyncio.ensure_future(endless_animation())
        await asyncio.sleep(0)

        assert await agent.cancel_and_wait(1) is True
        assert gen_done.is_set()  # the generation task COMPLETED, not just scheduled
        assert anim_done.is_set()
        assert not agent.is_running(1)
        assert 1 not in agent._tasks and 1 not in agent._animations
        assert await agent.cancel_and_wait(1) is False  # nothing left

    async def test_compact_now_refuses_while_generation_running(
        self, tmp_path: Path
    ) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        agent = AgentLoop(store, providers=None)  # type: ignore[arg-type]

        started = asyncio.Event()

        async def endless() -> None:
            started.set()
            await asyncio.sleep(30)

        task = agent.start(1, endless())
        await started.wait()

        bot = FakeMentionBot()
        await agent.compact_now(bot, 1, 1)
        assert agent._tasks.get(1) is task  # entry NOT overwritten by /compact
        assert any("already working" in text for text in bot.sent)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# -- P2-11: max_concurrent_agent_loops enforced ------------------------------------------


class TestConcurrencyLimit:
    async def test_busy_reply_beyond_limit(self, tmp_path: Path, monkeypatch: Any) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        session = store.create(2)
        store.set_model(session.id, "anthropic", "fake-model")
        config = _config(tmp_path)
        config.limits.max_concurrent_agent_loops = 1
        agent = AgentLoop(store, providers=None, config=config)  # type: ignore[arg-type]

        async def endless() -> None:
            await asyncio.sleep(30)

        task = agent.start(1, endless())
        await asyncio.sleep(0)

        replies: list[str] = []

        async def fake_send(bot: object, st: object, chat_id: int, text: str) -> None:
            replies.append(text)

        import astro_tg.agent.orchestrator as orch

        monkeypatch.setattr(orch, "send_tracked", fake_send)
        await agent.answer(SimpleNamespace(), 2, 2, "hello")
        assert replies == [TOO_BUSY]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# -- P3-12: write_file no longer clobbers big files ---------------------------------------


class TestExistsCheck:
    async def test_write_refuses_to_clobber_oversized_file(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        manager = SandboxManager(config)
        backend = manager.backend
        assert isinstance(backend, NativeBackend)
        await backend.ensure(1)
        from astro_tg.sandbox.native import READ_CAP, WRITE_CAP

        big = b"z" * (READ_CAP + 1024)  # exists, but too big to read
        await backend.write_file(1, "big.bin", big)
        gateway = ToolGateway(manager)
        result = await gateway.dispatch(
            1, "write_file", '{"path": "big.bin", "content": "clobber", "overwrite": false}'
        )
        assert "already exists" in result.output
        assert len(big) <= WRITE_CAP

    async def test_native_read_rejects_non_regular_files(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        backend = NativeBackend(config.sandbox, app_config=config)
        await backend.ensure(1)
        (backend.workspace(1) / "sub").mkdir()
        with pytest.raises(SandboxError, match="not a regular file"):
            await backend.read_file(1, "sub")

    async def test_native_exists(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        backend = NativeBackend(config.sandbox, app_config=config)
        await backend.ensure(1)
        await backend.write_file(1, "f.txt", b"x")
        assert await backend.exists(1, "f.txt")
        assert not await backend.exists(1, "nope.txt")


# -- P3-13: make_directory surfaces remote errors -----------------------------------------


class FakeFailingSandbox:
    config = None
    backend = None

    def __init__(self) -> None:
        self.commands: list[str] = []

    async def ensure(self, chat_id: int) -> None:
        return None

    async def execute(
        self, chat_id: int, command: str, cwd: str | None = None, timeout: float = 120.0
    ) -> ExecResult:
        self.commands.append(command)
        return ExecResult(stdout=b"", stderr=b"mkdir: permission denied", exit_code=1)

    async def read_file(self, chat_id: int, path: str) -> bytes:
        raise SandboxError("nope")

    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        return None

    async def make_directory(self, chat_id: int, path: str) -> None:
        self.commands.append(f"mkdir {path}")
        raise SandboxError("mkdir failed: permission denied")

    async def list_files(
        self, chat_id: int, path: str, depth: int = 3, limit: int = 200
    ) -> list[str]:
        return []


class TestMakeDirectory:
    async def test_error_surfaced_and_dashes_used(self) -> None:
        sandbox = FakeFailingSandbox()
        gateway = ToolGateway(sandbox)  # type: ignore[arg-type]
        result = await gateway.dispatch(1, "make_directory", '{"path": "new dir"}')
        assert result.output.startswith("error: mkdir failed")
        assert "permission denied" in result.output
        # the mkdir went through the backend method, not a string-built execute()
        assert sandbox.commands == ["mkdir new dir"]

    async def test_native_make_directory_creates_and_respects_blacklist(
        self, tmp_path: Path
    ) -> None:
        config = _config(tmp_path)
        backend = NativeBackend(config.sandbox, app_config=config)
        await backend.make_directory(1, "sub/dir")
        assert (backend.workspace(1) / "sub" / "dir").is_dir()
        with pytest.raises(SandboxError, match="not allowed"):
            await backend.make_directory(1, config.secrets_path)

    async def test_remote_make_directory_checks_path_and_exit_code(self) -> None:
        from astro_tg.sandbox.ssh_tools import RemoteToolsMixin

        class FakeRemote(RemoteToolsMixin):
            def __init__(self, code: int, err: bytes) -> None:
                self.code, self.err = code, err
                self.commands: list[str] = []

            async def _remote(
                self, chat_id: int, remote_command: str,
                timeout: float | None = None, input_bytes: bytes | None = None,
            ) -> tuple[int, bytes, bytes]:
                self.commands.append(remote_command)
                return self.code, b"", self.err

        ok = FakeRemote(0, b"")
        await ok.make_directory(1, "new dir")
        assert ok.commands == ["mkdir -p -- '/workspace/new dir'"]

        bad = FakeRemote(1, b"mkdir: permission denied")
        with pytest.raises(SandboxError, match="mkdir failed"):
            await bad.make_directory(1, "new dir")

        with pytest.raises(SandboxError, match="workspace-relative"):
            await ok.make_directory(1, "../escape")


# -- P3-14: QEMU hardening -----------------------------------------------------------------


class TestQemuHardening:
    async def test_reset_terminates_before_rmtree(self, tmp_path: Path) -> None:
        backend = QemuBackend(SandboxConfig(state_dir=str(tmp_path)))
        terminated: list[int] = []

        async def fake_terminate(chat_id: int) -> None:
            terminated.append(chat_id)

        backend._terminate = fake_terminate  # type: ignore[method-assign]
        backend.vm_dir(1).mkdir(parents=True)
        (backend.vm_dir(1) / "overlay.qcow2").write_text("x")
        await backend.reset(1)
        assert terminated == [1]
        assert not backend.vm_dir(1).exists()

    def test_free_port_is_bindable(self) -> None:
        import socket

        port = QemuBackend._free_port()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))  # must not raise

    def test_pid_is_qemu_reads_proc_cmdline(self) -> None:
        if not Path("/proc").is_dir():
            pytest.skip("no /proc on this platform — check degrades to 'assume ours'")
        assert QemuBackend._pid_is_qemu(999999) is False  # no such pid → False

    def test_preflight_qemu_needs_system_binary_and_keygen(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "astro_tg.installer.preflight.shutil.which", lambda name: None
        )
        platform = Platform(os="alpine", arch="x86_64", init="openrc")
        missing = {d.name for d in preflight(platform, "qemu")}
        assert "qemu-system-x86_64" in missing
        assert "ssh-keygen" in missing

    def test_preflight_python_check_uses_running_interpreter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "version_info", (3, 11, 0))
        platform = Platform(os="alpine", arch="x86_64", init="openrc")
        names = {d.name for d in preflight(platform, "native")}
        monkeypatch.setattr(sys, "version_info", (3, 12, 0))
        names_ok = {d.name for d in preflight(platform, "native")}
        assert "python 3.12+" in names
        assert "python 3.12+" not in names_ok


# -- P3-15: installer root check, state_dir, uv env ----------------------------------------


class TestInstallerFixes:
    def _installer(self, tmp_path: Path) -> Installer:
        import io

        from astro_tg.installer.prompt import UI

        ui = UI(stdin=io.StringIO(), stdout=io.StringIO(), interactive=False)
        args = InstallArgs(non_interactive=True, purge=True)
        return Installer(ui, Platform(os="debian", arch="x86_64", init="systemd"),
                         SimpleOps(), args, service_dir=tmp_path, log_dir=tmp_path)

    def test_state_dir_not_nested_under_sandboxes(self, tmp_path: Path) -> None:
        from astro_tg.installer.wizard import InstallSpec

        spec = InstallSpec(
            backend="qemu", admin_ids=[1], extra_users=[], prefix=Path("/opt/astro-tg"),
            config_dir=Path("/etc/astro-tg"), state_dir=Path("/var/lib/astro-tg"),
            token=BOT_TOKEN,
        )
        toml = render_config_toml(spec)
        assert 'state_dir = "/var/lib/astro-tg"' in toml
        assert "sandboxes" not in toml

    def test_non_root_aborts_on_linux(self, tmp_path: Path, monkeypatch: Any) -> None:
        import astro_tg.installer.wizard as wiz

        inst = self._installer(tmp_path)
        inst.args.uninstall = True
        monkeypatch.setattr(wiz.os, "geteuid", lambda: 1000)
        assert inst.run() == 1

    def test_openrc_env_carries_uv_python_dir(self) -> None:
        content = render_openrc("/opt/astro-tg/.venv/bin/astro-tg",
                                "/etc/astro-tg/astro-tg.toml", "astro-tg",
                                "/var/log/astro-tg/astro-tg.log")
        assert "--env UV_PYTHON_INSTALL_DIR=/opt/astro-tg/python" in content


class SimpleOps:
    def run(self, argv: list[str], check: bool = True) -> int:
        return 0

    def status(self, argv: list[str]) -> bool:
        return True

    def user_exists(self, name: str) -> bool:
        return True

    def create_user(self, name: str, platform: Any) -> None:
        return None

    def chown(self, path: Path, user: str) -> None:
        return None


# -- P3-16: migration backup via sqlite online backup --------------------------------------


class TestMigrationBackup:
    def test_backup_is_consistent_sqlite_and_private(self, tmp_path: Path) -> None:
        import astro_tg.storage.database as dbmod

        path = tmp_path / "bot.db"
        db = Database(path)
        with db.conn:
            db.conn.execute("INSERT INTO users (telegram_id, is_admin) VALUES (5, 1)")
        db.close()

        monkey_extra = MIGRATIONS + ["CREATE TABLE review_marker (id INTEGER);"]
        original = dbmod.MIGRATIONS
        dbmod.MIGRATIONS = monkey_extra
        try:
            Database(path)  # migration runs → backup of v4 data
        finally:
            dbmod.MIGRATIONS = original
        backup = path.with_suffix(f".db.v{len(MIGRATIONS)}.bak")
        assert backup.exists()
        assert statmod.S_IMODE(backup.stat().st_mode) == 0o600
        conn = sqlite3.connect(f"file:{backup}?mode=ro", uri=True)
        row = conn.execute("SELECT telegram_id FROM users WHERE is_admin=1").fetchone()
        conn.close()
        assert row == (5,)  # the online backup captured the data


# -- P3-17: provider payload + mid-stream error handling -----------------------------------


def _provider(cls: type, chat_path: str = "/x") -> Any:
    return cls(ProviderConfig(preset_id="p", base_url="https://x.test", chat_path=chat_path))


def _fake_sse(provider: Any, chunks: list[dict[str, Any]]) -> None:
    async def fake_stream_sse(
        url: str, body: dict[str, Any], headers: dict[str, str],
        params: dict[str, Any] | None = None,
    ):
        for chunk in chunks:
            yield chunk

    provider.stream_sse = fake_stream_sse  # type: ignore[method-assign]


class TestProviderFixes:
    def test_openai_omits_reasoning_effort_low(self) -> None:
        payload = OpenAICompatibleProvider.build_payload(
            ChatRequest(model="m", effort="low")
        )
        assert "reasoning_effort" not in payload

    def test_openai_retry_strips_reasoning_effort(self) -> None:
        payload = OpenAICompatibleProvider.build_payload(
            ChatRequest(model="m", effort="high"),
            include_usage=False, include_reasoning=False,
        )
        assert "stream_options" not in payload
        assert "reasoning_effort" not in payload

    def test_anthropic_max_tokens_covers_thinking_budget(self) -> None:
        payload = AnthropicProvider.build_payload(
            ChatRequest(model="m", effort="high",
                        messages=[{"role": "user", "content": "hi"}])
        )
        assert payload["max_tokens"] == 8192 + 4096

    async def test_anthropic_midstream_error_reaches_user(self) -> None:
        provider = _provider(AnthropicProvider)
        _fake_sse(provider, [
            {"type": "content_block_delta", "delta": {"text_delta": {"text": "par"}}},
            {"type": "error", "error": {"type": "overloaded", "message": "boom"}},
        ])
        events = [e async for e in provider.stream_chat(ChatRequest(model="m"))]
        assert any(e.error and "boom" in e.error for e in events)

    async def test_openai_midstream_error_reaches_user(self) -> None:
        provider = _provider(OpenAICompatibleProvider)
        _fake_sse(provider, [
            {"choices": [{"delta": {"content": "par"}}]},
            {"error": {"message": "quota exceeded"}},
        ])
        events = [e async for e in provider.stream_chat(ChatRequest(model="m"))]
        assert any(e.error and "quota exceeded" in e.error for e in events)

    async def test_gemini_midstream_error_reaches_user(self) -> None:
        provider = _provider(GeminiProvider, chat_path="/v1beta/models")
        _fake_sse(provider, [
            {"candidates": [{"content": {"parts": [{"text": "par"}]}}]},
            {"error": {"message": "safety block"}},
        ])
        events = [e async for e in provider.stream_chat(ChatRequest(model="m"))]
        assert any(e.error and "safety block" in e.error for e in events)


# -- P3-18: no untracked message.reply in the bot package ----------------------------------


class TestNoUntrackedReplies:
    def test_no_message_reply_left_in_bot_package(self) -> None:
        import subprocess

        out = subprocess.run(
            ["grep", "-rn", "message.reply", "astro_tg/bot"],
            capture_output=True, text=True, check=False,
        )
        assert out.stdout.strip() == ""


# -- Round 2 fix 2: write_file existence probe vs stopped VMs ----------------------------


class StoppedVmSandbox:
    """VM-backend stand-in: the existence probe only works once booted."""

    config = None
    backend = None

    def __init__(self) -> None:
        self.booted = False
        self.written: list[str] = []

    async def ensure(self, chat_id: int) -> None:
        self.booted = True

    async def exists(self, chat_id: int, path: str) -> bool:
        if not self.booted:
            raise SandboxError("ssh: connect to host 127.0.0.1: connection refused")
        return path == "keep.txt"

    async def write_file(self, chat_id: int, path: str, content: bytes) -> None:
        self.written.append(path)


class TestWriteFileStoppedVm:
    async def test_ensure_boots_vm_before_existence_probe(self) -> None:
        sandbox = StoppedVmSandbox()
        gateway = ToolGateway(sandbox)  # type: ignore[arg-type]
        result = await gateway.dispatch(
            1, "write_file", '{"path": "keep.txt", "content": "clobber"}'
        )
        assert sandbox.booted  # the probe ran against a BOOTED VM
        assert "already exists" in result.output
        assert sandbox.written == []  # nothing clobbered

    async def test_exists_transport_failure_is_an_error_not_missing(self) -> None:
        class DeadProbeSandbox(StoppedVmSandbox):
            async def exists(self, chat_id: int, path: str) -> bool:
                raise SandboxError("ssh: connection refused")

        sandbox = DeadProbeSandbox()
        gateway = ToolGateway(sandbox)  # type: ignore[arg-type]
        result = await gateway.dispatch(
            1, "write_file", '{"path": "keep.txt", "content": "clobber"}'
        )
        assert result.output.startswith("error:")  # not "wrote ..."
        assert "connection refused" in result.output
        assert sandbox.written == []

    async def test_remote_exists_exit_255_raises(self) -> None:
        from astro_tg.sandbox.ssh_tools import RemoteToolsMixin

        class FakeRemote(RemoteToolsMixin):
            def __init__(self, code: int) -> None:
                self.code = code

            async def _remote(
                self, chat_id: int, remote_command: str,
                timeout: float | None = None, input_bytes: bytes | None = None,
            ) -> tuple[int, bytes, bytes]:
                return self.code, b"", b"ssh: connection refused"

        with pytest.raises(SandboxError, match="ssh"):
            await FakeRemote(255).exists(1, "f.txt")
        assert await FakeRemote(1).exists(1, "f.txt") is False  # test -e: missing
        assert await FakeRemote(0).exists(1, "f.txt") is True


# -- Round 2 fix 3: native blacklist resolution + database family ------------------------


class TestNativeBlacklistRound2:
    async def test_relative_forbidden_paths_are_resolved(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        monkeypatch.chdir(tmp_path)
        config = Config(
            security=SecurityConfig(admin_ids=[1]),
            sandbox=SandboxConfig(
                backend="native", allow_unsafe_native=True, state_dir="state"
            ),
            database_path="dbdir/astro-tg.db",
            secrets_path="etc/secrets.json",
            config_path="etc/astro-tg.toml",
        )
        backend = NativeBackend(config.sandbox, app_config=config)
        for raw in ("etc/secrets.json", "etc/astro-tg.toml", "dbdir/astro-tg.db"):
            with pytest.raises(SandboxError, match="not allowed"):
                await backend.read_file(1, str(tmp_path / raw))

    async def test_database_family_blocked(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        backend = NativeBackend(config.sandbox, app_config=config)
        db = Path(config.database_path)
        db.parent.mkdir(parents=True, exist_ok=True)
        for name in (
            "astro-tg.db", "astro-tg.db-wal", "astro-tg.db-shm", "astro-tg.db.v4.bak",
        ):
            with pytest.raises(SandboxError, match="not allowed"):
                await backend.write_file(1, str(db.with_name(name)), b"x")
        # unrelated files in the same directory stay reachable (native mode)
        await backend.write_file(1, str(db.parent / "notes.txt"), b"x")
        assert (db.parent / "notes.txt").read_bytes() == b"x"


# -- Round 2 fix 4: second /compact must not send role "summary" --------------------------


class FakeCompactAdapter:
    def __init__(self, text: str = "the summary") -> None:
        self.requests: list[ChatRequest] = []
        self._text = text

    async def stream_chat(self, request: ChatRequest) -> Any:
        self.requests.append(request)
        yield ProviderEvent(text=self._text)
        yield ProviderEvent(done=True)

    async def close(self) -> None:
        return None


class FakeCompactProviders:
    def __init__(self) -> None:
        self.adapters: list[FakeCompactAdapter] = []

    def build_for(self, user_id: int, preset_id: str) -> FakeCompactAdapter:
        adapter = FakeCompactAdapter()
        self.adapters.append(adapter)
        return adapter


class TestCompactSummaryRole:
    async def test_second_compact_sends_summary_as_user_message(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        session = store.create(1)
        store.set_model(session.id, "fake-provider", "fake-model")
        store.add_message(session.id, "user", "question")
        providers = FakeCompactProviders()
        agent = AgentLoop(store, providers)  # type: ignore[arg-type]
        bot = FakeMentionBot()

        await agent.compact(bot, 1, 1)
        assert ("summary", "the summary") in store.history(session.id, active_only=True)
        await agent.compact(bot, 1, 1)  # second /compact: history has the summary

        assert len(providers.adapters) == 2
        second = providers.adapters[1].requests[0]
        assert all(m["role"] != "summary" for m in second.messages)
        assert any(
            m["role"] == "user"
            and str(m["content"]).startswith("Previous conversation summary:\n")
            for m in second.messages
        )


# -- Round 2 fix 5: group admin gates on /rename /effort /delete /sandbox -----------------


class FakeSandboxForCommand:
    config = SimpleNamespace(sandbox=SimpleNamespace(backend="native"))

    async def status_line(self, chat_id: int) -> str:
        return "native (direct host access)"

    async def stop(self, chat_id: int) -> None:
        return None

    async def ensure(self, chat_id: int) -> None:
        return None


class TestGroupAdminGatesRound2:
    async def test_rename_effort_delete_sandbox_admin_only_in_group(
        self, dp: Any
    ) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        agent = AgentLoop(store, providers=None)  # type: ignore[arg-type]
        bot = FakeMentionBot()
        from astro_tg.bot.wizard import WizardManager

        wizards = WizardManager()
        sandbox = FakeSandboxForCommand()

        async def send(text: str, user_id: int) -> str:
            seen = len(bot.sent)
            await dp.feed_update(
                bot, _group_update(text, user_id=user_id),
                store=store, agent=agent, wizards=wizards, sandbox=sandbox,
            )
            return "\n".join(bot.sent[seen:])

        # allowed non-admin (user 2) is gated in groups
        for cmd in ("/rename title", "/effort high", "/delete xx", "/sandbox", "/sandbox stop"):
            assert "only admins" in await send(cmd, 2), cmd
        # admins pass the gate
        assert "renamed" in await send("/rename title", 1)
        assert "high" in await send("/effort high", 1)
        assert "no saved session" in await send("/delete xx", 1)
        assert "sandbox: native" in await send("/sandbox", 1)
        # private chats: unchanged behavior
        seen = len(bot.sent)
        await dp.feed_update(
            bot, _update_private("/rename private title", chat_id=1, user_id=2),
            store=store, agent=agent, wizards=wizards, sandbox=sandbox,
        )
        assert "renamed" in "\n".join(bot.sent[seen:])


# -- Round 2 fix 6: exc_text cache + RedactingFilter --------------------------------------


class TestRedactionTwoHandlers:
    def test_plain_second_handler_sees_redacted_record(self) -> None:
        import io

        logger = logging.getLogger("astro.test.twohandlers")
        logger.setLevel(logging.ERROR)
        logger.propagate = False
        red_out, plain_out = io.StringIO(), io.StringIO()
        h_red = logging.StreamHandler(red_out)
        h_red.setFormatter(RedactingFormatter("%(message)s"))
        h_plain = logging.StreamHandler(plain_out)
        h_plain.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(h_red)
        logger.addHandler(h_plain)
        try:
            try:
                raise ValueError(f"token was {BOT_TOKEN}")
            except ValueError:
                logger.exception("failed with %s", BOT_TOKEN)
        finally:
            logger.removeHandler(h_red)
            logger.removeHandler(h_plain)
        for out in (red_out.getvalue(), plain_out.getvalue()):
            assert "AAEwOVi7" not in out  # both handlers redacted
            assert "[REDACTED]" in out
            assert "Traceback" in out  # exc_text still there, just redacted

    def test_redacting_filter_redacts_for_plain_formatter(self) -> None:
        import io

        logger = logging.getLogger("astro.test.filter")
        logger.setLevel(logging.ERROR)
        logger.propagate = False
        out = io.StringIO()
        handler = logging.StreamHandler(out)
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler.addFilter(RedactingFilter())
        logger.addHandler(handler)
        try:
            logger.error("key %s", BOT_TOKEN)
        finally:
            logger.removeHandler(handler)
        assert "AAEwOVi7" not in out.getvalue()
        assert "[REDACTED]" in out.getvalue()


# -- Round 2 fix 7: escapes + footer-aware message splitting ------------------------------


class TestFooterSplit:
    FOOTER = "\n<blockquote>Astro RnD / fake-model</blockquote>"

    def test_4090_char_body_two_chunks_footer_intact(self) -> None:
        body = "x" * 4090
        chunks = split_with_footer(body, self.FOOTER)
        assert len(chunks) == 2
        assert all(len(c) <= MAX_MESSAGE_LEN for c in chunks)
        assert "".join(chunks) == body + self.FOOTER  # nothing lost
        assert chunks[-1] == "x" + self.FOOTER  # footer whole, in the LAST chunk
        assert "<blockquote>" in chunks[-1] and "</blockquote>" in chunks[-1]

    def test_entity_never_cut_at_the_boundary(self) -> None:
        head = "x" * 4093
        body = head + "&amp;" + "y" * 50
        chunks = split_with_footer(body, self.FOOTER)
        assert len(chunks) == 2
        assert "".join(chunks) == body + self.FOOTER
        assert not any(c.endswith(("&", "&am")) for c in chunks[:-1])

    def test_agent_final_chunks_escape_and_split(self) -> None:
        session = Session(
            id=1, chat_id=1, short_id="ab12", title=None, status="active",
            provider="p", model='fake<model>&"x"',
        )
        agent = AgentLoop(store=None, providers=None)  # type: ignore[arg-type]
        chunks = agent._final_chunks("y" * 4090, session, None, 0.0)
        assert len(chunks) == 2
        assert all(len(c) <= MAX_MESSAGE_LEN for c in chunks)
        assert chunks[-1].endswith("</blockquote>")
        assert "fake&lt;model&gt;&amp;&quot;x&quot;" in chunks[-1]


class TestProviderNameEscapes:
    def test_render_page_escapes_provider_name(self) -> None:
        from astro_tg.bot.commands.models import render_page

        page = render_page([], 0, 'evil<name>&"x"')
        assert "evil&lt;name&gt;&amp;&quot;x&quot;" in page
        assert "<name>" not in page

    async def test_models_and_providers_lists_escape_display_names(
        self, dp: Any
    ) -> None:
        class FakeListingProviders:
            def list(self, user_id: int) -> list[Any]:
                return [
                    SimpleNamespace(
                        preset_id=f"p{i}", display_name=name, base_url="https://x.test"
                    )
                    for i, name in enumerate(['evil<co>&"x"', "plain co"])
                ]

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for script in MIGRATIONS:
            conn.executescript(script)
        store = SessionStore(conn)
        providers = FakeListingProviders()
        bot = FakeMentionBot()
        from astro_tg.bot.wizard import WizardManager

        escaped = "evil&lt;co&gt;&amp;&quot;x&quot;"

        seen = len(bot.sent)
        await dp.feed_update(
            bot, _update_private("/providers", chat_id=1, user_id=1),
            store=store, providers=providers,
        )
        assert escaped in "\n".join(bot.sent[seen:])
        assert "<co>" not in "\n".join(bot.sent[seen:])

        seen = len(bot.sent)
        await dp.feed_update(
            bot, _update_private("/models", chat_id=1, user_id=1),
            store=store, providers=providers, wizards=WizardManager(),
        )
        text = "\n".join(bot.sent[seen:])
        assert escaped in text
        assert "<co>" not in text


# -- Round 2 fix 8: qemu binary selected by host arch -------------------------------------


class TestQemuArch:
    def test_qemu_binary_matches_host_arch(self, monkeypatch: Any) -> None:
        import platform as pyplatform

        monkeypatch.setattr(pyplatform, "machine", lambda: "x86_64")
        assert QemuBackend._qemu_binary() == "qemu-system-x86_64"
        monkeypatch.setattr(pyplatform, "machine", lambda: "aarch64")
        assert QemuBackend._qemu_binary() == "qemu-system-aarch64"
        monkeypatch.setattr(pyplatform, "machine", lambda: "arm64")
        assert QemuBackend._qemu_binary() == "qemu-system-aarch64"

    def test_preflight_aarch64_install_hints(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "astro_tg.installer.preflight.shutil.which", lambda name: None
        )
        platform = Platform(os="alpine", arch="aarch64", init="openrc")
        missing = {d.name: d for d in preflight(platform, "qemu")}
        assert "qemu-system-aarch64" in missing
        assert missing["qemu-system-aarch64"].install_cmd == "apk add qemu-system-aarch64"
        assert "qemu-system-x86_64" not in missing


# -- Round 2 fix 9: umask before any file open + single bot-session ownership -------------


class TestStartupOrder:
    def test_umask_restrictive_before_secrets_and_database_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        import astro_tg.bot.dispatcher as disp
        import astro_tg.storage.database as dbmod
        from astro_tg import __main__ as cli

        cfg = tmp_path / "astro-tg.toml"
        cfg.write_text('[security]\nadmin_ids = [1]\nprivate_chats_only = false\n')
        seen: dict[str, Any] = {}

        class ProbeSecrets:
            def __init__(self, path: Path) -> None:
                seen["secrets_umask"] = os.umask(0o077)  # read (and re-set) the mask

            def get(self, key: str) -> str | None:
                return "t"

            def require(self, key: str) -> str:
                return "t"

            def set(self, key: str, value: str) -> None:
                return None

        class ProbeDB:
            def __init__(self, path: Path) -> None:
                seen["db_umask"] = os.umask(0o077)

            def close(self) -> None:
                return None

        async def fake_run(config: Any, secrets: Any, db: Any) -> None:
            seen["ran"] = True

        monkeypatch.setattr(cli, "SecretStore", ProbeSecrets)
        monkeypatch.setattr(dbmod, "Database", ProbeDB)
        monkeypatch.setattr(disp, "run", fake_run)
        monkeypatch.setattr(cli, "setup_logging", lambda level="INFO": None)

        assert cli.main(["run", "--config", str(cfg)]) == 0
        assert seen["secrets_umask"] == 0o077  # restrictive BEFORE secrets open
        assert seen["db_umask"] == 0o077  # ... and before the database open
        assert seen.get("ran") is True

    async def test_polling_leaves_bot_session_to_the_explicit_close(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from astro_tg.bot import dispatcher as disp

        captured: dict[str, Any] = {}
        created: list[Any] = []

        class FakeSession:
            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        class FakeBot:
            def __init__(self, token: str | None = None, default: Any = None) -> None:
                self.session = FakeSession()
                created.append(self)

            async def get_me(self) -> Any:
                return SimpleNamespace(username="astro_bot")

        async def fake_polling(*args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        def fake_build_dispatcher(*args: Any, **kwargs: Any) -> Any:
            from aiogram import Dispatcher

            return Dispatcher()

        monkeypatch.setattr(disp, "build_dispatcher", fake_build_dispatcher)
        monkeypatch.setattr(disp.Dispatcher, "start_polling", fake_polling)
        monkeypatch.setattr(disp, "Bot", FakeBot)

        db = Database(Path(":memory:"))
        config = _config(tmp_path)
        store = SecretStore(Path(tempfile_dir()) / "s.json")
        store.set("telegram_bot_token", BOT_TOKEN)
        await disp.run(config, store, db)

        assert captured.get("handle_signals") is True
        assert captured.get("close_bot_session") is False  # not closed by polling...
        assert created and all(b.session.closed for b in created)  # ...closed once, in finally
