#!/bin/sh
# ASTRO TG uninstall bootstrap: thin wrapper around the Python wizard.
set -u
cd "$(dirname "$0")" || exit 1

need() { command -v "$1" >/dev/null 2>&1; }

PY=""
if need python3 && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
    PY=python3
elif need uv; then
    PY="uv run --python 3.12 python"
else
    echo "python 3.12+ or uv is required to uninstall (same requirement as install.sh)"
    exit 1
fi

case "$PY" in
    uv*) exec $PY -m astro_tg.installer --uninstall "$@" ;;
    *) exec "$PY" -m astro_tg.installer --uninstall "$@" ;;
esac
