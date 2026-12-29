"""Platform detection and dependency preflight (PLAN §10).

Pure detection code — nothing here mutates the system.
"""

from __future__ import annotations

import platform as pyplatform
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

MIN_DISK_GB = 2.0
MIN_PYTHON = (3, 12)


@dataclass
class Platform:
    os: str  # "alpine" | "debian" (Debian/Ubuntu) | "macos" | "linux" (other)
    arch: str  # x86_64 | aarch64
    init: str  # openrc | systemd | launchd


@dataclass
class MissingDep:
    name: str
    reason: str
    install_cmd: str  # exact command for this platform


def detect_platform() -> Platform:
    system = pyplatform.system()
    arch = pyplatform.machine()
    if arch == "arm64":
        arch = "aarch64"
    if system == "Darwin":
        return Platform(os="macos", arch=arch, init="launchd")

    os_id = "linux"
    release = Path("/etc/os-release")
    if release.is_file():
        for line in release.read_text(encoding="utf-8").splitlines():
            if line.startswith("ID="):
                os_id = line.split("=", 1)[1].strip().strip('"').lower()
                break
    os_name = {"alpine": "alpine", "debian": "debian", "ubuntu": "debian"}.get(os_id, "linux")

    if Path("/run/systemd/system").is_dir():
        init = "systemd"
    elif shutil.which("rc-service") or Path("/sbin/openrc-run").exists():
        init = "openrc"
    elif shutil.which("systemctl"):
        init = "systemd"
    else:
        init = "openrc" if os_name == "alpine" else "systemd"
    return Platform(os=os_name, arch=arch, init=init)


def python_ok() -> bool:
    return sys.version_info >= MIN_PYTHON


def disk_free_gb(path: Path | str = "/") -> float:
    usage = shutil.disk_usage(str(path))
    return usage.free / (1000**3)


def disk_check(path: Path | str = "/") -> MissingDep | None:
    free = disk_free_gb(path)
    if free < MIN_DISK_GB:
        return MissingDep(
            name="disk space",
            reason=f"only {free:.1f} GB free at {path} ({MIN_DISK_GB:.0f} GB required)",
            install_cmd="(free up disk space)",
        )
    return None


def kvm_available() -> bool:
    return Path("/dev/kvm").exists()


def _pkg_cmd(platform: Platform, alpine: str, debian: str, macos: str) -> str:
    if platform.os == "alpine":
        return f"apk add {alpine}"
    if platform.os == "macos":
        return f"brew install {macos}"
    return f"apt install {debian}"


def preflight(platform: Platform, backend: str) -> list[MissingDep]:
    """Backend-specific binary checks; each missing piece carries the exact
    install command for this platform (native needs nothing beyond python)."""
    missing: list[MissingDep] = []

    def need(binary: str, reason: str, alpine: str, debian: str, macos: str) -> None:
        if shutil.which(binary) is None:
            missing.append(
                MissingDep(
                    name=binary,
                    reason=reason,
                    install_cmd=_pkg_cmd(platform, alpine, debian, macos),
                )
            )

    # Python check: judge the RUNNING interpreter, not a "python3" on PATH
    # (Alpine images often ship a python3 that is not 3.12).
    if not python_ok():
        missing.append(
            MissingDep(
                name="python 3.12+",
                reason=(
                    "python 3.12+ is required "
                    f"(this interpreter is {sys.version_info[0]}.{sys.version_info[1]})"
                ),
                install_cmd=_pkg_cmd(platform, "python3", "python3", "python@3.12"),
            )
        )
    if backend == "qemu":
        need("qemu-img", "qcow2 overlay disks", "qemu-img", "qemu-utils", "qemu")
        if platform.arch == "aarch64":
            qemu_system = "qemu-system-aarch64"
            packages = ("qemu-system-aarch64", "qemu-system-arm", "qemu")
        else:
            qemu_system = "qemu-system-x86_64"
            packages = ("qemu-system-x86_64", "qemu-system-x86", "qemu")
        need(qemu_system, "the VM hypervisor itself", *packages)
        need("ssh-keygen", "per-chat VM SSH keypairs", "openssh-keygen",
             "openssh-client", "openssh")
        need("genisoimage", "NoCloud seed ISO", "genisoimage", "genisoimage", "genisoimage")
        need("ssh", "SSH client for the VM bridge", "openssh-client", "openssh-client", "openssh")
    elif backend == "lima":
        need("limactl", "Lima VM manager", "lima", "lima", "lima")
        need("ssh", "SSH client for the VM bridge", "openssh-client", "openssh-client", "openssh")
    return missing
