"""Phase 8 unit tests: installer wizard, service files, first-run claim.

Everything runs against a fake SystemOps, scripted stdin and a fake token
checker: no network, no service installation, no system mutation.
"""

from __future__ import annotations

import io
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from astro_tg.config import Config, SandboxConfig, SecurityConfig
from astro_tg.installer import wizard as wiz
from astro_tg.installer.preflight import Platform, detect_platform
from astro_tg.installer.prompt import UI
from astro_tg.installer.service import (
    LAUNCHD_LABEL,
    render_launchd,
    render_openrc,
    render_systemd,
)
from astro_tg.installer.token import TokenError, validate_token
from astro_tg.installer.wizard import (
    DELETE_EVERYTHING,
    I_UNDERSTAND,
    InstallArgs,
    Installer,
    SystemOps,
    atomic_write,
    render_config_toml,
)
from astro_tg.storage.database import MIGRATIONS
from astro_tg.storage.secrets import SecretStore
from astro_tg.storage.sessions import SessionStore

ALPINE = Platform(os="alpine", arch="x86_64", init="openrc")
MACOS = Platform(os="macos", arch="aarch64", init="launchd")
DEBIAN = Platform(os="debian", arch="x86_64", init="systemd")


@pytest.fixture(autouse=True)
def _fake_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wizard refuses non-root on Linux; tests pretend to be root."""
    monkeypatch.setattr(wiz.os, "geteuid", lambda: 0)

TOKEN = "111111:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


# -- fakes -------------------------------------------------------------------


class FakeOps(SystemOps):
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.status_result = True

    def run(self, argv: list[str], check: bool = True) -> int:
        self.calls.append(list(argv))
        return 0

    def status(self, argv: list[str]) -> bool:
        self.calls.append(list(argv))
        return self.status_result

    def user_exists(self, name: str) -> bool:
        return False

    def chown(self, path: Path, user: str) -> None:
        self.calls.append(["chown", "-R", f"{user}:{user}", str(path)])


async def ok_checker(token: str) -> dict:
    return {"id": 1, "username": "astro_test_bot", "first_name": "Astro"}


class FlakyChecker:
    """Rejects the first token, accepts anything after (tests the re-ask loop)."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def __call__(self, token: str) -> dict:
        self.seen.append(token)
        if len(self.seen) == 1:
            raise TokenError("telegram rejected this token")
        return {"id": 1, "username": "astro_test_bot", "first_name": "Astro"}


def make_installer(
    tmp_path: Path,
    answers: list[str],
    platform: Platform = ALPINE,
    args: InstallArgs | None = None,
    token_checker=ok_checker,
) -> tuple[Installer, io.StringIO]:
    stdin = io.StringIO("".join(a + "\n" for a in answers))
    out = io.StringIO()
    ui = UI(stdin=stdin, stdout=out)
    # default all writable paths into tmp_path: tests never touch /etc or /opt
    args = args or InstallArgs(
        prefix=str(tmp_path / "p"), config_dir=str(tmp_path / "etc"),
        state_dir=str(tmp_path / "var"),
    )
    inst = Installer(
        ui,
        platform,
        FakeOps(),
        args,
        token_checker=token_checker,
        source_dir=tmp_path / "repo",
        service_dir=tmp_path / "init",
        health_wait=0,
        log_dir=tmp_path / "log",
    )
    return inst, out


# -- token validation with a fake httpx transport ---------------------------


class TestTokenValidation:
    async def test_ok(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path.endswith("/getMe")
            assert TOKEN in str(request.url)  # token in the URL, never in output
            return httpx.Response(200, json={
                "ok": True,
                "result": {"id": 42, "username": "astro_test_bot", "first_name": "Astro"},
            })

        info = await validate_token(TOKEN, transport=httpx.MockTransport(handler))
        assert info["username"] == "astro_test_bot"

    async def test_rejected_401(self) -> None:
        transport = httpx.MockTransport(lambda req: httpx.Response(401, json={"ok": False}))
        with pytest.raises(TokenError) as exc:
            await validate_token(TOKEN, transport=transport)
        assert TOKEN not in str(exc.value)

    async def test_not_ok_payload(self) -> None:
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": False}))
        with pytest.raises(TokenError):
            await validate_token(TOKEN, transport=transport)

    async def test_malformed(self) -> None:
        with pytest.raises(TokenError):
            await validate_token("no-colon-here")

    async def test_network_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no network")

        with pytest.raises(TokenError) as exc:
            await validate_token(TOKEN, transport=httpx.MockTransport(handler))
        assert "could not reach" in str(exc.value)


# -- service file rendering --------------------------------------------------


class TestServiceFiles:
    def test_openrc(self) -> None:
        content = render_openrc("/opt/astro-tg/.venv/bin/astro-tg",
                                "/etc/astro-tg/astro-tg.toml", "astro-tg",
                                "/var/log/astro-tg/astro-tg.log")
        assert content.startswith("#!/sbin/openrc-run")
        assert 'command="/opt/astro-tg/.venv/bin/astro-tg"' in content
        assert 'command_args="run --config /etc/astro-tg/astro-tg.toml"' in content
        assert 'command_user="astro-tg"' in content
        assert 'supervisor="supervise-daemon"' in content
        assert "need net" in content
        assert "PYTHONUNBUFFERED=1" in content
        assert "umask 0077" in content
        assert "checkpath" in content

    def test_systemd(self) -> None:
        content = render_systemd("/opt/astro-tg/.venv/bin/astro-tg",
                                 "/etc/astro-tg/astro-tg.toml", "astro-tg",
                                 "/var/log/astro-tg/astro-tg.log")
        assert "User=astro-tg" in content
        assert "After=network-online.target" in content
        assert "UMask=0077" in content
        assert "Environment=PYTHONUNBUFFERED=1" in content
        assert "ExecStart=/opt/astro-tg/.venv/bin/astro-tg run --config /etc/astro-tg/astro-tg.toml" in content
        assert "WantedBy=multi-user.target" in content

    def test_launchd(self) -> None:
        content = render_launchd("/opt/prefix/.venv/bin/astro-tg",
                                 "/etc/astro-tg/astro-tg.toml",
                                 "/tmp/log/astro-tg.log")
        assert f"<string>{LAUNCHD_LABEL}</string>" in content
        assert "<key>RunAtLoad</key>" in content
        assert "<true/>" in content
        assert "/opt/prefix/.venv/bin/astro-tg" in content
        assert "/etc/astro-tg/astro-tg.toml" in content

    def test_packaging_copies_match_defaults(self) -> None:
        repo = Path(__file__).parents[2]
        openrc = (repo / "packaging/openrc/astro-tg").read_text()
        assert openrc == render_openrc(
            "/opt/astro-tg/.venv/bin/astro-tg", "/etc/astro-tg/astro-tg.toml",
            "astro-tg", "/var/log/astro-tg/astro-tg.log",
        )
        systemd = (repo / "packaging/systemd/astro-tg.service").read_text()
        assert systemd == render_systemd(
            "/opt/astro-tg/.venv/bin/astro-tg", "/etc/astro-tg/astro-tg.toml",
            "astro-tg", "/var/log/astro-tg/astro-tg.log",
        )


# -- config / secrets generation ---------------------------------------------


class TestLayout:
    def test_atomic_write_permissions(self, tmp_path: Path) -> None:
        p = tmp_path / "sub" / "file.toml"
        atomic_write(p, "hello", 0o640)
        assert p.read_text() == "hello"
        assert oct(p.stat().st_mode & 0o777) == "0o640"
        # no temp files left behind
        assert [q.name for q in (tmp_path / "sub").iterdir()] == ["file.toml"]

    def test_render_config_roundtrip(self, tmp_path: Path) -> None:
        from astro_tg.config import load_config

        spec = wiz.InstallSpec(
            backend="qemu", admin_ids=[42], extra_users=[7],
            prefix=tmp_path / "p", config_dir=tmp_path / "c", state_dir=tmp_path / "s",
            token=TOKEN,
        )
        cfg_path = tmp_path / "astro-tg.toml"
        atomic_write(cfg_path, render_config_toml(spec), 0o640)
        cfg = load_config(cfg_path)
        assert cfg.security.admin_ids == [42]
        assert cfg.security.allowed_user_ids == [7]
        assert cfg.sandbox.backend == "qemu"
        assert cfg.database_path == str(tmp_path / "s" / "astro-tg.db")
        assert cfg.secrets_path == str(tmp_path / "c" / "secrets.json")
        assert cfg.validate() == []

    def test_write_layout_modes(self, tmp_path: Path) -> None:
        spec = wiz.InstallSpec(
            backend="native", admin_ids=[], extra_users=[],
            prefix=tmp_path / "p", config_dir=tmp_path / "etc", state_dir=tmp_path / "var",
            token=TOKEN, setup_code="123456", allow_unsafe_native=True,
        )
        paths = wiz.write_layout(spec, tmp_path / "log")
        assert oct((tmp_path / "etc").stat().st_mode & 0o777) == "0o750"
        assert oct((tmp_path / "var").stat().st_mode & 0o777) == "0o700"
        assert oct((tmp_path / "log").stat().st_mode & 0o777) == "0o750"
        assert oct(paths["secrets"].stat().st_mode & 0o777) == "0o600"
        secrets = SecretStore(paths["secrets"])
        assert secrets.require("telegram_bot_token") == TOKEN
        assert secrets.require("setup_code") == "123456"
        # pairing config: no admin ids, but native override flag recorded
        text = paths["config"].read_text()
        assert "admin_ids = []" in text
        assert 'backend = "native"' in text
        assert "allow_unsafe_native = true" in text


# -- wizard flows ------------------------------------------------------------


class TestWizard:
    def test_platform_detection_sane(self) -> None:
        p = detect_platform()
        assert p.os in ("alpine", "debian", "macos", "linux")
        assert p.arch in ("x86_64", "aarch64")
        assert p.init in ("openrc", "systemd", "launchd")

    def test_native_install_full_flow(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        inst, out = make_installer(tmp_path, [
            TOKEN,        # bot token
            "42",         # admin id (direct)
            "",           # extra users: single-user
            "2",          # backend: 1) qemu 2) native (alpine has no lima)
            I_UNDERSTAND, # native risk gate
            "", "", "",   # prefix, config dir, state dir (defaults)
        ])
        assert inst.run() == 0
        text = out.getvalue()
        assert "@astro_test_bot" in text
        assert TOKEN not in text  # token never echoed into installer output
        assert "I UNDERSTAND" in text  # warning block shown
        # files
        assert (tmp_path / "init" / "astro-tg").is_file()
        assert "run --config" in (tmp_path / "init" / "astro-tg").read_text()
        # ops: user creation, chown, venv, service enable/start
        joined = [" ".join(c) for c in inst.ops.calls]
        assert any("adduser" in c and "-D" in c for c in joined)
        assert any(c.startswith("chown -R astro-tg") for c in joined)
        assert any("venv" in c for c in joined)
        assert "rc-update add astro-tg default" in joined
        assert "rc-service astro-tg restart" in joined
        assert "installation complete" in text

    def test_native_gate_wrong_confirmation_aborts(self, tmp_path: Path) -> None:
        inst, out = make_installer(tmp_path, [
            TOKEN, "42", "", "2", "yes i do",
        ])
        assert inst.run() == 1
        assert "aborted" in out.getvalue()
        assert not (tmp_path / "init").exists()

    def test_native_multi_user_refused(self, tmp_path: Path) -> None:
        inst, out = make_installer(tmp_path, [
            TOKEN, "42", "7, 8", "2", I_UNDERSTAND,
        ])
        assert inst.run() == 1
        assert "single-user" in out.getvalue()

    def test_native_multi_user_allowed_with_explicit_flag(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        args = InstallArgs(allow_unsafe_native=True,
                           prefix=str(tmp_path / "p"), config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, _ = make_installer(tmp_path, [
            TOKEN, "42", "7", "2", I_UNDERSTAND, "", "", "",
        ], args=args)
        assert inst.run() == 0
        text = (tmp_path / "etc" / "astro-tg.toml").read_text()
        assert 'backend = "native"' in text
        assert "allow_unsafe_native = true" in text

    def test_pairing_flow_stores_setup_code(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        args = InstallArgs(prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, out = make_installer(tmp_path, [
            TOKEN, "", "", "1",  # pairing (empty admin id), no extra users, qemu
            "", "", "",          # vm memory, vcpus, idle timeout defaults
            "", "", "",          # prefix, config, state defaults
        ], args=args)
        assert inst.run() == 0
        text = out.getvalue()
        assert "first-run pairing" in text
        assert "/start " in text  # next steps mention the code (never the token)
        secrets = SecretStore(tmp_path / "etc" / "secrets.json")
        code = secrets.require("setup_code")
        assert len(code) == 6 and code.isdigit()
        assert secrets.require("telegram_bot_token") == TOKEN
        assert "admin_ids = []" in (tmp_path / "etc" / "astro-tg.toml").read_text()

    def test_invalid_token_reasked_then_accepted(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        checker = FlakyChecker()
        inst, out = make_installer(tmp_path, [
            "bad-token-first", TOKEN, "42", "", "1", "", "", "", "", "", "",
        ], token_checker=checker)
        assert inst.run() == 0
        assert "token rejected" in out.getvalue()
        assert "token OK" in out.getvalue()

    def test_qemu_kvm_note(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        monkeypatch.setattr(wiz, "kvm_available", lambda: False)
        inst, out = make_installer(tmp_path, [
            TOKEN, "42", "", "1", "", "", "", "", "", "",
        ])
        inst.run()
        assert "TCG" in out.getvalue()

    def test_missing_deps_offer_never_silent(self, tmp_path: Path) -> None:
        from astro_tg.installer.preflight import MissingDep

        monkeypatch_deps = [MissingDep("qemu-img", "qcow2 overlay disks",
                                       "apk add qemu-img")]
        import astro_tg.installer.wizard as w

        orig = w.preflight
        w.preflight = lambda platform, backend: monkeypatch_deps
        try:
            inst, out = make_installer(tmp_path, [
                TOKEN, "42", "", "1", "", "", "", "", "", "", "n",
            ])
            assert inst.run() == 1
            assert "apk add qemu-img" in out.getvalue()
            assert "still missing" in out.getvalue()
        finally:
            w.preflight = orig

    def test_missing_deps_confirmed_run(self, tmp_path: Path) -> None:
        from astro_tg.installer.preflight import MissingDep

        monkeypatch_deps = [MissingDep("qemu-img", "qcow2 overlay disks",
                                       "apk add qemu-img")]
        import astro_tg.installer.wizard as w

        orig = w.preflight
        w.preflight = lambda platform, backend: monkeypatch_deps
        try:
            inst, _ = make_installer(tmp_path, [
                TOKEN, "42", "", "1", "", "", "", "", "", "", "y",
            ])
            assert inst.run() == 0
            assert ["apk", "add", "qemu-img"] in inst.ops.calls
        finally:
            w.preflight = orig

    def test_non_interactive_native_requires_confirmation(self, tmp_path: Path) -> None:
        args = InstallArgs(token=TOKEN, backend="native", admin_id=42,
                           non_interactive=True,
                           prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        stdin, out = io.StringIO(""), io.StringIO()
        ui = UI(stdin=stdin, stdout=out, interactive=False)
        inst = Installer(ui, ALPINE, FakeOps(), args, token_checker=ok_checker,
                         source_dir=tmp_path, service_dir=tmp_path / "init",
                         health_wait=0, log_dir=tmp_path / "log")
        assert inst.run() == 1
        assert "--confirm-native" in out.getvalue()

    def test_non_interactive_full_install(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        args = InstallArgs(token=TOKEN, backend="qemu", admin_id=42,
                           non_interactive=True, confirm_native=True,
                           prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        stdin, out = io.StringIO(""), io.StringIO()
        ui = UI(stdin=stdin, stdout=out, interactive=False)
        ops = FakeOps()
        inst = Installer(ui, ALPINE, ops, args, token_checker=ok_checker,
                         source_dir=tmp_path, service_dir=tmp_path / "init",
                         health_wait=0, log_dir=tmp_path / "log")
        assert inst.run() == 0
        assert (tmp_path / "etc" / "astro-tg.toml").is_file()
        assert "admin_ids = [42]" in (tmp_path / "etc" / "astro-tg.toml").read_text()

    def test_macos_lima_option_offered(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        inst, out = make_installer(tmp_path, [
            TOKEN, "42", "", "2",  # 1) qemu 2) lima on macOS
            "", "", "", "", "", "",
        ], platform=MACOS)
        assert inst.run() == 0
        assert "lima - macOS VM" in out.getvalue()
        # launchd plist written instead of an init script
        assert (tmp_path / "init" / f"{LAUNCHD_LABEL}.plist").is_file()
        joined = [" ".join(c) for c in inst.ops.calls]
        assert any(c.startswith("launchctl bootstrap") for c in joined)
        assert not any("adduser" in c for c in joined)  # no system user on macOS

    def test_systemd_install(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        inst, _ = make_installer(tmp_path, [
            TOKEN, "42", "", "1", "", "", "", "", "", "",
        ], platform=DEBIAN)
        assert inst.run() == 0
        unit = (tmp_path / "init" / "astro-tg.service").read_text()
        assert "User=astro-tg" in unit
        joined = [" ".join(c) for c in inst.ops.calls]
        assert "systemctl daemon-reload" in joined
        assert "systemctl enable --now astro-tg" in joined
        assert any("useradd" in c for c in joined)


class TestReRun:
    def _install(self, tmp_path: Path, monkeypatch) -> Installer:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        args = InstallArgs(prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, _ = make_installer(tmp_path, [
            TOKEN, "42", "", "1", "", "", "", "", "", "",
        ], args=args)
        assert inst.run() == 0
        return inst

    def test_upgrade_keeps_everything(self, tmp_path: Path, monkeypatch) -> None:
        self._install(tmp_path, monkeypatch)
        before = (tmp_path / "etc" / "astro-tg.toml").read_text()
        secrets_before = (tmp_path / "etc" / "secrets.json").read_text()

        # second run on the same dirs: choose "u" (upgrade)
        args = InstallArgs(prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, out = make_installer(tmp_path, ["u"], args=args)
        assert inst.run() == 0
        assert "upgrade" in out.getvalue()
        assert (tmp_path / "etc" / "astro-tg.toml").read_text() == before
        assert (tmp_path / "etc" / "secrets.json").read_text() == secrets_before
        joined = [" ".join(c) for c in inst.ops.calls]
        assert any("venv" in c for c in joined)  # code reinstalled
        assert "rc-service astro-tg restart" in joined
        # never deleted anything
        assert not any("rm" in c or "del" in c for c in joined)

    def test_abort_keeps_everything(self, tmp_path: Path, monkeypatch) -> None:
        self._install(tmp_path, monkeypatch)
        args = InstallArgs(prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, _out = make_installer(tmp_path, ["a"], args=args)
        assert inst.run() == 0
        assert (tmp_path / "etc" / "astro-tg.toml").is_file()
        assert inst.ops.calls == []  # nothing executed at all


class TestUninstall:
    def _installed(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(wiz, "preflight", lambda platform, backend: [])
        args = InstallArgs(prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, _ = make_installer(tmp_path, [
            TOKEN, "42", "", "1", "", "", "", "", "", "",
        ], args=args)
        assert inst.run() == 0

    def test_default_keeps_config_and_state(self, tmp_path: Path, monkeypatch) -> None:
        self._installed(tmp_path, monkeypatch)
        args = InstallArgs(uninstall=True, prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, out = make_installer(tmp_path, [""], args=args)  # refuse purge
        assert inst.run() == 0
        text = out.getvalue()
        assert "KEPT" in text
        assert (tmp_path / "etc" / "astro-tg.toml").is_file()
        assert (tmp_path / "etc" / "secrets.json").is_file()
        joined = [" ".join(c) for c in inst.ops.calls]
        assert "rc-service astro-tg stop" in joined
        assert "rc-update del astro-tg default" in joined
        assert not (tmp_path / "init" / "astro-tg").exists()  # service file removed

    def test_purge_with_confirmation(self, tmp_path: Path, monkeypatch) -> None:
        self._installed(tmp_path, monkeypatch)
        args = InstallArgs(uninstall=True, prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, _out = make_installer(tmp_path, [DELETE_EVERYTHING], args=args)
        assert inst.run() == 0
        assert not (tmp_path / "etc" / "astro-tg.toml").exists()
        assert not (tmp_path / "etc" / "secrets.json").exists()
        assert not (tmp_path / "var").exists()

    def test_wrong_purge_word_keeps_data(self, tmp_path: Path, monkeypatch) -> None:
        self._installed(tmp_path, monkeypatch)
        args = InstallArgs(uninstall=True, prefix=str(tmp_path / "p"),
                           config_dir=str(tmp_path / "etc"),
                           state_dir=str(tmp_path / "var"))
        inst, _ = make_installer(tmp_path, ["delete everything"], args=args)
        inst.run()
        assert (tmp_path / "etc" / "secrets.json").is_file()


# -- first-run claim via the shared dispatcher -------------------------------


def _fresh_store() -> SessionStore:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for script in MIGRATIONS:
        conn.executescript(script)
    return SessionStore(conn)


def _msg(text: str, user_id: int = 42, chat_id: int = 42):
    from aiogram.enums import ChatType
    from aiogram.types import Chat, User
    from aiogram.types import Message as AiogramMessage

    return AiogramMessage.model_construct(
        message_id=1, date=datetime.now(UTC),
        chat=Chat.model_construct(id=chat_id, type=ChatType.PRIVATE),
        from_user=User.model_construct(id=user_id, is_bot=False, first_name="T"),
        text=text,
    )


def _update(message):
    from aiogram.types import Update

    return Update.model_construct(update_id=1, message=message)


class FakeBot:
    id = 999
    username = "astrobot"

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id: int, text: str, parse_mode: object = None) -> object:
        self.sent.append(text)
        return SimpleNamespace(message_id=1000 + len(self.sent))

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        return None


@pytest.fixture()
def fake_bot() -> FakeBot:
    return FakeBot()


def _setup_config() -> Config:
    return Config(security=SecurityConfig(admin_ids=[]),  # setup mode: nobody yet
                  sandbox=SandboxConfig(backend="native"))


async def _feed(dp, bot: FakeBot, text: str, store: SessionStore, secrets: SecretStore,
                config: Config) -> None:
    await dp.feed_update(
        bot, _update(_msg(text)),
        store=store, secrets=secrets, config=config,
    )


class TestClaim:
    async def test_claim_success(self, dp, tmp_path: Path, fake_bot: FakeBot) -> None:
        store, secrets = _fresh_store(), SecretStore(tmp_path / "s.json")
        secrets.set("setup_code", "123456")
        await _feed(dp, fake_bot, "/start 123456", store, secrets, _setup_config())
        assert "admin claimed" in fake_bot.sent[-1]
        row = store.db.execute("SELECT is_admin FROM users WHERE telegram_id=42").fetchone()
        assert row is not None and row[0] == 1
        assert secrets.get("setup_code") is None  # one-time code consumed

    async def test_claim_wrong_code(self, dp, tmp_path: Path, fake_bot: FakeBot) -> None:
        store, secrets = _fresh_store(), SecretStore(tmp_path / "s.json")
        secrets.set("setup_code", "123456")
        await _feed(dp, fake_bot, "/start 999999", store, secrets, _setup_config())
        assert "invalid setup code" in fake_bot.sent[-1]
        assert secrets.get("setup_code") == "123456"
        assert store.db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0

    async def test_start_without_code_shows_hint(self, dp, tmp_path, fake_bot) -> None:
        store, secrets = _fresh_store(), SecretStore(tmp_path / "s.json")
        secrets.set("setup_code", "123456")
        await _feed(dp, fake_bot, "/start", store, secrets, _setup_config())
        assert "setup not finished" in fake_bot.sent[-1]

    async def test_other_commands_gated_in_setup_mode(self, dp, tmp_path, fake_bot) -> None:
        store, secrets = _fresh_store(), SecretStore(tmp_path / "s.json")
        secrets.set("setup_code", "123456")
        await _feed(dp, fake_bot, "/help", store, secrets, _setup_config())
        assert fake_bot.sent[-1] == (
            "setup not finished — run the installer or send /start &lt;code&gt;"
        )
        # plain text is gated too
        await _feed(dp, fake_bot, "hello there", store, secrets, _setup_config())
        assert fake_bot.sent[-1].startswith("setup not finished")

    async def test_claimed_admin_gets_access(self, dp, tmp_path, fake_bot) -> None:
        store, secrets = _fresh_store(), SecretStore(tmp_path / "s.json")
        secrets.set("setup_code", "123456")
        await _feed(dp, fake_bot, "/start 123456", store, secrets, _setup_config())
        n = len(fake_bot.sent)
        await _feed(dp, fake_bot, "/help", store, secrets, _setup_config())
        assert len(fake_bot.sent) > n
        assert not fake_bot.sent[-1].startswith("setup not finished")

    async def test_claim_disabled_when_admin_ids_configured(
        self, dp, tmp_path, fake_bot
    ) -> None:
        from astro_tg.config import LimitsConfig

        store, secrets = _fresh_store(), SecretStore(tmp_path / "s.json")
        secrets.set("setup_code", "123456")
        config = Config(
            security=SecurityConfig(admin_ids=[42]),
            limits=LimitsConfig(rate_limit_per_minute=100_000),
        )
        await _feed(dp, fake_bot, "/start 123456", store, secrets, config)
        # normal intro, not the claim flow; the code is NOT consumed
        assert "admin claimed" not in fake_bot.sent[-1]
        assert secrets.get("setup_code") == "123456"
