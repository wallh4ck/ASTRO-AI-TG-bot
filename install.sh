#!/bin/sh
# ASTRO TG installer bootstrap (POSIX shell, no business logic here).
# Detects OS/arch/init, checks the basics, then execs the Python wizard:
#   python3 -m astro_tg.installer "$@"
# If the system python3 is older than 3.12 (common on Alpine), offers to
# install uv (https://astral.sh) and runs the wizard under uv's python 3.12.
set -u

# ---- run from the repo root so the astro_tg package is importable --------
cd "$(dirname "$0")" || exit 1

# ---- platform detection ---------------------------------------------------
OS="$(uname -s)"
ARCH="$(uname -m)"
[ "$ARCH" = "arm64" ] && ARCH="aarch64"

case "$OS" in
    Linux) OS_KIND=linux ;;
    Darwin) OS_KIND=macos ;;
    *) echo "unsupported OS: $OS (supported: Alpine, Debian/Ubuntu, macOS)"; exit 1 ;;
esac

case "$ARCH" in
    x86_64|aarch64) ;;
    *) echo "unsupported architecture: $ARCH"; exit 1 ;;
esac

# ---- helpers ---------------------------------------------------------------
need() { command -v "$1" >/dev/null 2>&1; }

py_version() {  # major.minor of $1, or 0.0
    "$1" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")' 2>/dev/null \
        || echo "0.0"
}

version_ge() {  # version_ge actual min
    [ "$(printf '%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]
}

confirm_run() {  # confirm_run "message" "command..."
    printf '%s\nRun it now? [y/N] ' "$1"
    read -r answer
    case "$answer" in
        y|Y|yes|YES) shift && "$@" ;;
        *) return 1 ;;
    esac
}

# ---- preflight: disk -------------------------------------------------------
MIN_GB=2
if command -v df >/dev/null 2>&1; then
    FREE_MB=$(df -Pm . | awk 'NR==2 {print $4}')
    if [ "${FREE_MB:-999999}" -lt $((MIN_GB * 1024)) ]; then
        echo "not enough disk space: ${FREE_MB}MB free, ${MIN_GB}GB required"
        exit 1
    fi
fi

# ---- preflight: python 3.12+ (uv fallback) ---------------------------------
PY=""
if need python3; then
    if version_ge "$(py_version python3)" "3.12"; then
        PY=python3
    fi
fi

if [ -z "$PY" ]; then
    if need uv; then
        PY="uv run --python 3.12 python"
    else
        echo "python 3.12+ not found (this is common on Alpine)."
        echo "The recommended fix is uv, which provides python 3.12:"
        echo "  curl -LsSf https://astral.sh/uv/install.sh | sh"
        if confirm_run "install uv via the official installer script?" \
                sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'; then
            # uv installs into ~/.local/bin (also ~/.cargo/bin on older versions)
            UV_BIN="$HOME/.local/bin"
            if [ ! -x "$HOME/.local/bin/uv" ] && [ -x "$HOME/.cargo/bin/uv" ]; then
                UV_BIN="$HOME/.cargo/bin"
            fi
            PATH="$UV_BIN:$PATH"
            export PATH
            PY="uv run --python 3.12 python"
        else
            echo "install python 3.12 (or uv) manually and re-run install.sh"
            exit 1
        fi
    fi
fi

# ---- preflight: openssh-client (needed by qemu/lima backends later) --------
if [ "$OS_KIND" = "linux" ] && ! need ssh && ! need scp; then
    echo "note: ssh client not found; if you pick the qemu backend the wizard"
    echo "will ask to install it (apk add openssh-client / apt install openssh-client)"
fi

# ---- go ---------------------------------------------------------------------
echo "ASTRO TG installer bootstrap"
echo "  os=$OS_KIND arch=$ARCH python=$PY"
case "$PY" in
    uv*)
        # uv-managed interpreters default to a per-user dir (~root) that the
        # astro-tg service user cannot execute. Install them system-wide so
        # the venv (and the service running it) works for that user; the
        # wizard also writes this into the service file env for re-runs.
        if [ "$(id -u)" = "0" ]; then
            UV_PYTHON_DIR=/opt/astro-tg/python
            if mkdir -p "$UV_PYTHON_DIR" && chmod 755 "$UV_PYTHON_DIR"; then
                export UV_PYTHON_INSTALL_DIR="$UV_PYTHON_DIR"
            fi
        fi
        exec $PY -m astro_tg.installer "$@" ;;
    *) exec "$PY" -m astro_tg.installer "$@" ;;
esac
