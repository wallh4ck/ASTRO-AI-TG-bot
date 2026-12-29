"""Installer wizard (PLAN §10): prompts, config/secrets writing, service setup.

Everything that mutates the system goes through SystemOps (injectable in
tests). The bot token is held in InstallSpec.token and never printed or
logged; after validation only the bot's @username is shown.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astro_tg.installer.preflight import (
    Platform,
    disk_check,
    kvm_available,
    preflight,
)
from astro_tg.installer.prompt import UI
from astro_tg.installer.service import (
    LAUNCHD_LABEL,
    render_launchd,
    render_openrc,
    render_systemd,
)
from astro_tg.installer.token import TokenError, validate_token
from astro_tg.storage.secrets import SecretStore

SERVICE_USER = "astro-tg"
SERVICE_NAME = "astro-tg"
CONFIG_FILENAME = "astro-tg.toml"

NATIVE_WARNING = """\
WARNING: NATIVE BACKEND (direct host access)
+----------------------------------------------------------------------+
| The model will run shell commands and read/write files DIRECTLY      |
| on this machine - no VM, no isolation.                               |
| A prompt injection or a plain mistake can perform ARBITRARY actions  |
| on this host.                                                        |
| Native mode is single-user only and strongly discouraged unless      |
| you fully accept this risk.                                          |
+----------------------------------------------------------------------+
To proceed you must type exactly: I UNDERSTAND"""

I_UNDERSTAND = "I UNDERSTAND"
DELETE_EVERYTHING = "DELETE EVERYTHING"

TokenChecker = Callable[[str], Any]  # awaitable -> {"username": ...}


class InstallerAbort(Exception):
    """User aborted or the wizard refused to continue."""


@dataclass
class InstallArgs:
    token: str = ""
    backend: str = ""
    admin_id: int = 0
    extra_users: list[int] = field(default_factory=list)
    prefix: str = ""
    config_dir: str = ""
    state_dir: str = ""
    non_interactive: bool = False
    uninstall: bool = False
    purge: bool = False
    allow_unsafe_native: bool = False
    confirm_native: bool = False


@dataclass
class InstallSpec:
    backend: str
    admin_ids: list[int]
    extra_users: list[int]
    prefix: Path
    config_dir: Path
    state_dir: Path
    token: str  # secret: never printed/logged
    setup_code: str | None = None
    vm_memory: str = "2G"
    vm_smp: int = 2
    idle_timeout: float = 1800.0
    allow_unsafe_native: bool = False

    @property
    def pairing(self) -> bool:
        return self.setup_code is not None


# -- default paths (PLAN §8) ------------------------------------------------


def default_prefix(platform: Platform) -> Path:
    if platform.os == "macos":
        return Path.home() / "Library" / "Application Support" / "ASTRO TG"
    return Path("/opt/astro-tg")


def default_config_dir(platform: Platform, prefix: Path) -> Path:
    if platform.os == "macos":
        return prefix
    return Path("/etc/astro-tg")


def default_state_dir(platform: Platform, prefix: Path) -> Path:
    if platform.os == "macos":
        return prefix / "state"
    return Path("/var/lib/astro-tg")


def default_log_dir(platform: Platform, prefix: Path) -> Path:
    if platform.os == "macos":
        return prefix / "logs"
    return Path("/var/log/astro-tg")


def default_service_dir(platform: Platform) -> Path:
    if platform.init == "openrc":
        return Path("/etc/init.d")
    if platform.init == "systemd":
        return Path("/etc/systemd/system")
    return Path.home() / "Library" / "LaunchAgents"


# -- config rendering and atomic writes --------------------------------------


def render_config_toml(spec: InstallSpec) -> str:
    admin_ids = ", ".join(str(i) for i in spec.admin_ids)
    extra = ", ".join(str(i) for i in spec.extra_users)
    return f"""# ASTRO TG configuration (written by the installer)

database_path = "{spec.state_dir / "astro-tg.db"}"
secrets_path = "{spec.config_dir / "secrets.json"}"
log_level = "INFO"

[security]
admin_ids = [{admin_ids}]
allowed_user_ids = [{extra}]
private_chats_only = true

[limits]
rate_limit_per_minute = 30
max_concurrent_agent_loops = 8
max_concurrent_vms = 4

[sandbox]
backend = "{spec.backend}"
allow_unsafe_native = {"true" if spec.allow_unsafe_native else "false"}
state_dir = "{spec.state_dir}"
vm_memory = "{spec.vm_memory}"
vm_smp = {spec.vm_smp}
idle_timeout = {spec.idle_timeout}

[chats]
groups_enabled = true
"""


def atomic_write(path: Path, text: str, mode: int) -> None:
    """Write via temp file + rename so Ctrl-C never leaves a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_layout(spec: InstallSpec, log_dir: Path) -> dict[str, Path]:
    """Create directories with safe modes and write config + secrets."""
    spec.config_dir.mkdir(parents=True, exist_ok=True)
    spec.state_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    spec.config_dir.chmod(0o750)
    spec.state_dir.chmod(0o700)
    log_dir.chmod(0o750)

    config_path = spec.config_dir / CONFIG_FILENAME
    atomic_write(config_path, render_config_toml(spec), 0o640)

    secret_store = SecretStore(spec.config_dir / "secrets.json")
    secret_store.set("telegram_bot_token", spec.token)
    if spec.setup_code:
        secret_store.set("setup_code", spec.setup_code)
    return {"config": config_path, "secrets": spec.config_dir / "secrets.json"}


# -- system operations (injectable) ------------------------------------------


class SystemOps:
    """Real system operations; unit tests substitute a recording fake."""

    def run(self, argv: list[str], check: bool = True) -> int:
        proc = subprocess.run(argv, check=False)
        if check and proc.returncode != 0:
            raise RuntimeError(f"command failed ({proc.returncode}): {shlex.join(argv)}")
        return proc.returncode

    def status(self, argv: list[str]) -> bool:
        return subprocess.run(argv, check=False).returncode == 0

    def user_exists(self, name: str) -> bool:
        return subprocess.run(["id", name], check=False, capture_output=True).returncode == 0

    def create_user(self, name: str, platform: Platform) -> None:
        if platform.os == "alpine":
            self.run(["adduser", "-D", "-H", "-s", "/sbin/nologin", name])
        else:
            self.run([
                "useradd", "--system", "--no-create-home",
                "--shell", "/usr/sbin/nologin", name,
            ])

    def chown(self, path: Path, user: str) -> None:
        self.run(["chown", "-R", f"{user}:{user}", str(path)])


# -- the wizard ---------------------------------------------------------------


class Installer:
    def __init__(
        self,
        ui: UI,
        platform: Platform,
        ops: SystemOps,
        args: InstallArgs,
        token_checker: TokenChecker = validate_token,
        source_dir: Path | None = None,
        service_dir: Path | None = None,
        health_wait: float = 15.0,
        log_dir: Path | None = None,
    ) -> None:
        self.ui = ui
        self.platform = platform
        self.ops = ops
        self.args = args
        self.token_checker = token_checker
        self.source_dir = source_dir or Path(__file__).resolve().parents[2]
        self.service_dir = service_dir or default_service_dir(platform)
        self.health_wait = health_wait
        self._log_dir = log_dir
        self.prefix = Path(args.prefix) if args.prefix else default_prefix(platform)

    def log_dir(self, prefix: Path | None = None) -> Path:
        if self._log_dir is not None:
            return self._log_dir
        return default_log_dir(self.platform, prefix or self.prefix)

    # -- entry point ---------------------------------------------------------

    def run(self) -> int:
        if self.args.uninstall:
            try:
                return self.uninstall()
            except InstallerAbort as exc:
                self.ui.say(f"\naborted: {exc}")
                return 1
        config_path = self.config_path()
        if config_path.exists():
            return self.existing_config(config_path)
        try:
            spec = self.collect_spec()
            return self.perform_install(spec)
        except InstallerAbort as exc:
            self.ui.say(f"\naborted: {exc}")
            return 1

    def config_path(self) -> Path:
        cfg_dir = Path(self.args.config_dir) if self.args.config_dir else (
            default_config_dir(self.platform, self.prefix)
        )
        return cfg_dir / CONFIG_FILENAME

    def existing_config(self, config_path: Path) -> int:
        """Re-run semantics: upgrade keeps config/secrets/state untouched."""
        self.ui.say(f"existing configuration found: {config_path}")
        self.ui.say("u - upgrade (reinstall application code only, keep config/secrets/state)")
        self.ui.say("r - reconfigure (run the full wizard again; nothing is deleted)")
        self.ui.say("a - abort")
        choice = "u"
        if self.ui.interactive:
            choice = self.ui.ask("choose", default="u").lower()
        if choice.startswith("a"):
            self.ui.say("nothing changed.")
            return 0
        if choice.startswith("r"):
            try:
                spec = self.collect_spec()
                return self.perform_install(spec)
            except InstallerAbort as exc:
                self.ui.say(f"\naborted: {exc}")
                return 1
        try:
            return self.upgrade()
        except InstallerAbort as exc:
            self.ui.say(f"\naborted: {exc}")
            return 1

    def upgrade(self) -> int:
        self.require_root()
        self.ui.say("upgrading: reinstalling application code only...")
        self.create_venv()
        self.restart_service()
        self.health_check()
        self.ui.say("upgrade complete.")
        return 0

    # -- spec collection -----------------------------------------------------

    def collect_spec(self) -> InstallSpec:
        self.greeting()
        token = self.ask_token()
        admin_ids, setup_code = self.ask_admin()
        extra_users = self.ask_extra_users()
        backend, allow_unsafe = self.ask_backend(extra_users)
        vm = self.ask_vm_resources(backend)
        prefix, config_dir, state_dir = self.ask_paths()
        self.ui.say(
            "provider setup is skipped here on purpose: run /login in the bot chat later "
            "(API keys belong in a private chat, not in a terminal)."
        )
        return InstallSpec(
            backend=backend,
            admin_ids=admin_ids,
            extra_users=extra_users,
            prefix=prefix,
            config_dir=config_dir,
            state_dir=state_dir,
            token=token,
            setup_code=setup_code,
            allow_unsafe_native=allow_unsafe,
            **vm,
        )

    def greeting(self) -> None:
        p = self.platform
        self.ui.say("✦ ASTRO TG installer")
        self.ui.say(
            f"platform: os={p.os} arch={p.arch} init={p.init} python={sys.version.split()[0]}"
        )
        bad = disk_check("/")
        if bad:
            self.ui.say(f"WARNING: {bad.reason}")
        if p.init == "openrc":
            self.ui.say("init: OpenRC (Alpine-style service at /etc/init.d/astro-tg)")
        elif p.init == "systemd":
            self.ui.say("init: systemd (unit at /etc/systemd/system/astro-tg.service)")
        else:
            self.ui.say(f"init: launchd (LaunchAgent {LAUNCHD_LABEL}.plist)")

    def ask_token(self) -> str:
        while True:
            if self.ui.interactive:
                token = self.ui.ask_secret(
                    "Telegram bot token (from @BotFather; empty to abort)"
                )
            elif self.args.token:
                token = self.args.token
            else:
                raise InstallerAbort("--token is required in --non-interactive mode")
            if not token:
                raise InstallerAbort("no token entered")
            try:
                info = asyncio.run(self.token_checker(token))
            except TokenError as exc:
                self.ui.say(f"token rejected: {exc}")
                if not self.ui.interactive:
                    raise InstallerAbort("invalid token in --non-interactive mode") from None
                continue
            self.ui.say(f"token OK - the bot is @{info['username']}")
            return token

    def ask_admin(self) -> tuple[list[int], str | None]:
        if self.args.admin_id:
            return [self.args.admin_id], None
        if not self.ui.interactive:
            # non-interactive without --admin-id: first-run pairing
            self.ui.say("no --admin-id given: using first-run pairing (/start <code>)")
            return [], self.generate_setup_code()
        raw = self.ui.ask(
            "admin Telegram user id (numeric; press Enter to use first-run pairing instead)"
        )
        if raw:
            try:
                return [int(raw)], None
            except ValueError:
                raise InstallerAbort(f"not a numeric telegram id: {raw!r}") from None
        code = self.generate_setup_code()
        self.ui.say(
            "first-run pairing: after installation, send the bot "
            f"/start {code} in a private Telegram chat to become the admin."
        )
        return [], code

    @staticmethod
    def generate_setup_code() -> str:
        import secrets as _secrets

        return f"{_secrets.randbelow(10**6):06d}"

    def ask_extra_users(self) -> list[int]:
        if self.args.extra_users:
            return list(self.args.extra_users)
        if not self.ui.interactive:
            return []
        raw = self.ui.ask("extra allowed user ids (comma-separated; empty = single-user)")
        if not raw:
            return []
        try:
            return [int(x) for x in raw.replace(" ", "").split(",") if x]
        except ValueError:
            raise InstallerAbort(f"not numeric user ids: {raw!r}") from None

    def ask_backend(self, extra_users: list[int]) -> tuple[str, bool]:
        options = [("qemu", "qemu - isolated VM (recommended on Linux)")]
        if self.platform.os == "macos":
            options.append(("lima", "lima - macOS VM (recommended on macOS)"))
        options.append(("native", "native - direct host access (NO isolation)"))
        if self.args.backend:
            backend = self.args.backend
            if backend not in {v for v, _ in options}:
                raise InstallerAbort(f"unsupported backend for this platform: {backend!r}")
        else:
            if not self.ui.interactive:
                raise InstallerAbort("--backend is required in --non-interactive mode")
            for i, (_, label) in enumerate(options, 1):
                self.ui.say(f"  {i}) {label}")
            raw = self.ui.ask("sandbox backend", default="1")
            try:
                backend = options[int(raw) - 1][0]
            except (ValueError, IndexError):
                raise InstallerAbort(f"invalid choice: {raw!r}") from None
        if backend == "qemu" and self.platform.os != "macos" and not kvm_available():
            self.ui.say(
                "note: /dev/kvm not found - VMs will run in slow TCG emulation "
                "(no hardware acceleration on this machine)"
            )
        if backend != "native":
            return backend, False
        # native gate
        self.ui.say(NATIVE_WARNING)
        if self.ui.interactive:
            answer = self.ui.ask("confirm")
            if answer != I_UNDERSTAND:
                raise InstallerAbort(
                    f'native backend requires typing exactly "{I_UNDERSTAND}"'
                )
        elif not self.args.confirm_native:
            raise InstallerAbort(
                "native backend requires --confirm-native in --non-interactive mode"
            )
        if extra_users and not self.args.allow_unsafe_native:
            raise InstallerAbort(
                "native backend is single-user only: remove the extra allowed users "
                "or pass --allow-unsafe-native deliberately"
            )
        return "native", self.args.allow_unsafe_native

    def ask_vm_resources(self, backend: str) -> dict[str, Any]:
        if backend == "native":
            return {}
        if not self.ui.interactive:
            return {}
        memory = self.ui.ask("VM memory", default="2G")
        smp = int(self.ui.ask("VM vcpus", default="2"))
        idle = float(self.ui.ask("VM idle timeout, minutes", default="30"))
        return {"vm_memory": memory, "vm_smp": smp, "idle_timeout": idle * 60}

    def ask_paths(self) -> tuple[Path, Path, Path]:
        prefix = self.prefix
        config_dir = (
            Path(self.args.config_dir) if self.args.config_dir
            else default_config_dir(self.platform, prefix)
        )
        state_dir = (
            Path(self.args.state_dir) if self.args.state_dir
            else default_state_dir(self.platform, prefix)
        )
        if self.ui.interactive:
            prefix = Path(self.ui.ask("install prefix", default=str(prefix)))
            config_dir = Path(self.ui.ask("config directory", default=str(config_dir)))
            state_dir = Path(self.ui.ask("state directory", default=str(state_dir)))
        return prefix, config_dir, state_dir

    # -- install -------------------------------------------------------------

    def require_root(self) -> None:
        """Linux installs need root (service user, /etc, /opt, /var/lib writes)."""
        if self.platform.os != "macos" and os.geteuid() != 0:
            raise InstallerAbort(
                "the installer must run as root on Linux - re-run with sudo "
                "(uninstall/upgrade included)"
            )

    def perform_install(self, spec: InstallSpec) -> int:
        self.require_root()
        log_dir = self.log_dir(spec.prefix)
        self.check_dependencies(spec)
        paths = write_layout(spec, log_dir)
        self.ui.say(f"config written: {paths['config']}")
        self.ui.say(f"secrets written: {paths['secrets']} (0600)")
        if self.platform.os != "macos":
            self.ensure_service_user()
            for d in (spec.config_dir, spec.state_dir, log_dir):
                self.ops.chown(d, SERVICE_USER)
        self.create_venv(prefix=spec.prefix)
        self.install_service(spec, log_dir)
        self.health_check(spec)
        self.next_steps(spec)
        return 0

    def check_dependencies(self, spec: InstallSpec) -> None:
        missing = preflight(self.platform, spec.backend)
        if not missing:
            return
        for dep in missing:
            self.ui.say(f"missing: {dep.name} - {dep.reason}")
            self.ui.say(f"  install with: {dep.install_cmd}")
        if not self.ui.interactive:
            raise InstallerAbort(
                "install the packages above and re-run (never auto-installed silently)"
            )
        for dep in missing:
            if self.ui.confirm(f"run '{dep.install_cmd}' now", default=False):
                self.ops.run(shlex.split(dep.install_cmd))
            else:
                raise InstallerAbort(f"{dep.name} still missing")

    def ensure_service_user(self) -> None:
        if self.ops.user_exists(SERVICE_USER):
            return
        self.ui.say(f"creating system user {SERVICE_USER} (no login shell, not root)...")
        self.ops.create_user(SERVICE_USER, self.platform)
        self.ui.say(
            "note: the bot runs as this unprivileged user; with backend=native the model "
            f"executes commands on the host as {SERVICE_USER}, still without root."
        )

    def create_venv(self, prefix: Path | None = None) -> None:
        prefix = prefix or self.prefix
        venv = prefix / ".venv"
        self.ui.say(f"creating virtualenv: {venv}")
        self.ops.run([sys.executable, "-m", "venv", str(venv)])
        pip = str(venv / "bin" / "pip")
        self.ui.say(f"installing astro-tg from {self.source_dir}")
        self.ops.run([pip, "install", str(self.source_dir)])

    # -- service -------------------------------------------------------------

    def install_service(self, spec: InstallSpec, log_dir: Path) -> None:
        command = str(spec.prefix / ".venv" / "bin" / "astro-tg")
        config_path = str(spec.config_dir / CONFIG_FILENAME)
        log_path = str(log_dir / "astro-tg.log")
        init = self.platform.init
        if init == "openrc":
            content = render_openrc(command, config_path, SERVICE_USER, log_path)
            path = self.service_dir / SERVICE_NAME
            atomic_write(path, content, 0o755)
            self.ui.say(f"OpenRC service written: {path}")
            self.ops.run(["rc-update", "add", SERVICE_NAME, "default"])
            self.ops.run(["rc-service", SERVICE_NAME, "restart"])
        elif init == "systemd":
            content = render_systemd(command, config_path, SERVICE_USER, log_path)
            path = self.service_dir / f"{SERVICE_NAME}.service"
            atomic_write(path, content, 0o644)
            self.ui.say(f"systemd unit written: {path}")
            self.ops.run(["systemctl", "daemon-reload"])
            self.ops.run(["systemctl", "enable", "--now", SERVICE_NAME])
        else:
            content = render_launchd(command, config_path, log_path)
            path = self.service_dir / f"{LAUNCHD_LABEL}.plist"
            atomic_write(path, content, 0o644)
            self.ui.say(f"LaunchAgent written: {path}")
            uid = os.getuid()
            plist = str(path)
            self.ops.run(["launchctl", "bootout", f"gui/{uid}", plist], check=False)
            self.ops.run(["launchctl", "bootstrap", f"gui/{uid}", plist])

    def restart_service(self) -> None:
        init = self.platform.init
        if init == "openrc":
            self.ops.run(["rc-service", SERVICE_NAME, "restart"])
        elif init == "systemd":
            self.ops.run(["systemctl", "restart", SERVICE_NAME])
        else:
            uid = os.getuid()
            plist = str(self.service_dir / f"{LAUNCHD_LABEL}.plist")
            self.ops.run(["launchctl", "bootout", f"gui/{uid}", plist], check=False)
            self.ops.run(["launchctl", "kickstart", f"gui/{uid}/{LAUNCHD_LABEL}"])

    def service_status(self) -> bool:
        init = self.platform.init
        if init == "openrc":
            return self.ops.status(["rc-service", SERVICE_NAME, "status"])
        if init == "systemd":
            return self.ops.status(["systemctl", "is-active", SERVICE_NAME])
        return self.ops.status(
            ["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"]
        )

    def health_check(self, spec: InstallSpec | None = None) -> None:
        self.ui.say("health check:")
        active = self.service_status()
        self.ui.say(f"  service running: {'yes' if active else 'NO'}")
        state_dir = spec.state_dir if spec else default_state_dir(self.platform, self.prefix)
        deadline = time.monotonic() + self.health_wait
        db = state_dir / "astro-tg.db"
        while time.monotonic() < deadline and not db.exists():
            time.sleep(0.2)
        self.ui.say(f"  database file: {'created' if db.exists() else 'not found yet'}")
        if not active:
            self.ui.say("  WARNING: service not active - check the service status and logs")

    def next_steps(self, spec: InstallSpec) -> None:
        self.ui.say("\n✦ installation complete. next steps:")
        if spec.pairing:
            self.ui.say(
                f"  1. open a private chat with the bot and send: /start {spec.setup_code}"
            )
            self.ui.say("     (this one-time code claims you as the admin and is deleted after)")
            self.ui.say("  2. connect a provider: /login")
        else:
            self.ui.say("  1. message the bot in a private Telegram chat")
            self.ui.say("  2. connect a provider: /login")
        self.ui.say("  3. pick a model: /models")
        self.ui.say("  service logs: "
                    f"{self.log_dir(spec.prefix) / 'astro-tg.log'}")

    # -- uninstall ------------------------------------------------------------

    def uninstall(self) -> int:
        self.require_root()
        self.ui.say("✦ ASTRO TG uninstall")
        init = self.platform.init
        if init == "openrc":
            self.ops.run(["rc-service", SERVICE_NAME, "stop"], check=False)
            self.ops.run(["rc-update", "del", SERVICE_NAME, "default"], check=False)
            service_file = self.service_dir / SERVICE_NAME
        elif init == "systemd":
            self.ops.run(["systemctl", "disable", "--now", SERVICE_NAME], check=False)
            service_file = self.service_dir / f"{SERVICE_NAME}.service"
        else:
            uid = os.getuid()
            self.ops.run(
                ["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"], check=False
            )
            service_file = self.service_dir / f"{LAUNCHD_LABEL}.plist"
        if service_file.exists():
            service_file.unlink()
            self.ui.say(f"service file removed: {service_file}")
        if self.prefix.exists():
            shutil.rmtree(self.prefix)
            self.ui.say(f"application directory removed: {self.prefix}")
        config_dir = (
            Path(self.args.config_dir) if self.args.config_dir
            else default_config_dir(self.platform, self.prefix)
        )
        state_dir = (
            Path(self.args.state_dir) if self.args.state_dir
            else default_state_dir(self.platform, self.prefix)
        )
        log_dir = self.log_dir()
        purge = self.args.purge
        if not purge and self.ui.interactive:
            answer = self.ui.ask(
                f'type "{DELETE_EVERYTHING}" to also delete config, secrets and state '
                "(anything else keeps them)"
            )
            purge = answer == DELETE_EVERYTHING
        if purge:
            for d in (config_dir, state_dir, log_dir):
                if d.exists():
                    shutil.rmtree(d)
                    self.ui.say(f"removed: {d}")
        else:
            self.ui.say("config, secrets and state were KEPT (they still contain your data):")
            for d in (config_dir, state_dir, log_dir):
                self.ui.say(f"  {d}")
        self.ui.say("uninstall complete.")
        return 0
