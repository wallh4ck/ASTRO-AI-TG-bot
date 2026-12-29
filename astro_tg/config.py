"""Configuration loading and validation (TOML, separate secrets)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATHS = (
    "/etc/astro-tg/astro-tg.toml",
    str(Path.home() / "Library/Application Support/ASTRO TG/astro-tg.toml"),
    "astro-tg.toml",
)


@dataclass
class SecurityConfig:
    """Access control settings."""

    admin_ids: list[int] = field(default_factory=list)
    allowed_user_ids: list[int] = field(default_factory=list)
    private_chats_only: bool = True

    def is_allowed(self, user_id: int) -> bool:
        return user_id in self.allowed_user_ids or user_id in self.admin_ids

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admin_ids


@dataclass
class LimitsConfig:
    """Global resource and rate limits."""

    rate_limit_per_minute: int = 30
    max_concurrent_agent_loops: int = 8
    max_concurrent_vms: int = 4


# Debian 12 genericcloud amd64 cloud image (PLAN §5.5) — pinned URL + SHA256.
DEFAULT_BASE_IMAGE_URL = (
    "https://cloud.debian.org/images/cloud/bookworm/latest/"
    "debian-12-genericcloud-amd64.qcow2"
)
DEFAULT_BASE_IMAGE_SHA256 = (
    "please set sandbox.base_image_sha256 to the published Debian 12 checksum"
)


@dataclass
class SandboxConfig:
    """Sandbox backend selection and VM resources (PLAN §5)."""

    backend: str = "qemu"  # "qemu" | "native" | "lima" (macOS)
    allow_unsafe_native: bool = False
    # Lima VM type: "vz" (Apple Virtualization) or "qemu" fallback.
    lima_vmtype: str = "vz"
    state_dir: str = "state"
    base_image_url: str = DEFAULT_BASE_IMAGE_URL
    base_image_sha256: str = DEFAULT_BASE_IMAGE_SHA256
    vm_memory: str = "2G"
    vm_smp: int = 2
    idle_timeout: float = 1800.0  # seconds; VMs idle longer are stopped, disk kept
    seed_tool: str = "genisoimage"  # NoCloud seed ISO builder
    ssh_ready_timeout: float = 120.0
    kvm: bool = True  # -enable-kvm; TCG fallback with a warning


@dataclass
class ChatsConfig:
    """Where the bot participates (PLAN §6.5)."""

    groups_enabled: bool = True


@dataclass
class Config:
    """Top-level application configuration (no secrets here)."""

    security: SecurityConfig = field(default_factory=SecurityConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    chats: ChatsConfig = field(default_factory=ChatsConfig)
    database_path: str = "astro-tg.db"
    secrets_path: str = "secrets.json"
    log_level: str = "INFO"
    # Path of the TOML file this config was loaded from (set by load_config);
    # used by the native sandbox blacklist and the shell denylist.
    config_path: str = ""

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.security.admin_ids:
            errors.append("at least one admin telegram id must be configured (security.admin_ids)")
        if self.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            errors.append(f"invalid log_level: {self.log_level!r}")
        if self.sandbox.backend not in ("qemu", "native", "lima"):
            errors.append(
                f"sandbox.backend must be 'qemu', 'native' or 'lima', "
                f"not {self.sandbox.backend!r}"
            )
        return errors


def load_config(path: Path) -> Config:
    """Load TOML config from *path*; missing file is an error."""
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    security = SecurityConfig(
        admin_ids=[int(x) for x in raw.get("security", {}).get("admin_ids", [])],
        allowed_user_ids=[int(x) for x in raw.get("security", {}).get("allowed_user_ids", [])],
        private_chats_only=raw.get("security", {}).get("private_chats_only", True),
    )
    limits_raw = raw.get("limits", {})
    limits = LimitsConfig(
        rate_limit_per_minute=int(limits_raw.get("rate_limit_per_minute", 30)),
        max_concurrent_agent_loops=int(limits_raw.get("max_concurrent_agent_loops", 8)),
        max_concurrent_vms=int(limits_raw.get("max_concurrent_vms", 4)),
    )
    sandbox_raw = raw.get("sandbox", {})
    sandbox = SandboxConfig(
        backend=str(sandbox_raw.get("backend", "qemu")),
        allow_unsafe_native=bool(sandbox_raw.get("allow_unsafe_native", False)),
        lima_vmtype=str(sandbox_raw.get("lima_vmtype", "vz")),
        state_dir=str(sandbox_raw.get("state_dir", "state")),
        base_image_url=str(sandbox_raw.get("base_image_url", DEFAULT_BASE_IMAGE_URL)),
        base_image_sha256=str(sandbox_raw.get("base_image_sha256", DEFAULT_BASE_IMAGE_SHA256)),
        vm_memory=str(sandbox_raw.get("vm_memory", "2G")),
        vm_smp=int(sandbox_raw.get("vm_smp", 2)),
        idle_timeout=float(sandbox_raw.get("idle_timeout", 1800.0)),
        seed_tool=str(sandbox_raw.get("seed_tool", "genisoimage")),
        ssh_ready_timeout=float(sandbox_raw.get("ssh_ready_timeout", 120.0)),
        kvm=bool(sandbox_raw.get("kvm", True)),
    )
    chats_raw = raw.get("chats", {})
    chats = ChatsConfig(groups_enabled=bool(chats_raw.get("groups_enabled", True)))
    config = Config(
        security=security,
        limits=limits,
        sandbox=sandbox,
        chats=chats,
        database_path=raw.get("database_path", "astro-tg.db"),
        secrets_path=raw.get("secrets_path", "secrets.json"),
        log_level=raw.get("log_level", "INFO").upper(),
    )
    config.config_path = str(path)
    return config


def find_config_path(explicit: str | None = None) -> Path | None:
    """Return the first existing config path, or None."""
    candidates = [Path(explicit)] if explicit else [Path(p) for p in DEFAULT_CONFIG_PATHS]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None
