"""Service-file rendering for OpenRC, systemd and launchd.

Pure functions: they return the file content as a string; writing, enabling
and starting are done by the wizard through SystemOps (injectable in tests).

OpenRC conventions follow Alpine's openrc-run style: supervise-daemon
supervisor, `depend() { need net; }`, env + umask set so the daemon process
inherits PYTHONUNBUFFERED=1 and umask 0077.
"""

from __future__ import annotations

LAUNCHD_LABEL = "org.astrotg.bot"

# uv-managed interpreters live here (created by install.sh, 0755) so the
# service user can execute the venv's interpreter.
UV_PYTHON_INSTALL_DIR = "/opt/astro-tg/python"


def render_openrc(command: str, config_path: str, user: str, log_path: str) -> str:
    return f"""#!/sbin/openrc-run

description="ASTRO TG - Telegram LLM agent bot"

# Environment and umask are set at top level so the sourced script context
# (and through it supervise-daemon and the bot process) inherits them.
export PYTHONUNBUFFERED="1"
umask 0077

command="{command}"
command_args="run --config {config_path}"
command_user="{user}"
supervisor="supervise-daemon"
supervise_daemon_args="--env PYTHONUNBUFFERED=1 --env UV_PYTHON_INSTALL_DIR={UV_PYTHON_INSTALL_DIR} --umask 0077"
output_log="{log_path}"
error_log="{log_path}"

depend() {{
    need net
    after netmount firewall
}}

start_pre() {{
    checkpath -d -o {user}:{user} -m 0750 "$(dirname "{log_path}")"
    return 0
}}
"""


def render_systemd(command: str, config_path: str, user: str, log_path: str) -> str:
    return f"""[Unit]
Description=ASTRO TG - Telegram LLM agent bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
Group={user}
Environment=PYTHONUNBUFFERED=1
UMask=0077
ExecStart={command} run --config {config_path}
Restart=on-failure
RestartSec=5
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
"""


def render_launchd(command: str, config_path: str, log_path: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{command}</string>
        <string>run</string>
        <string>--config</string>
        <string>{config_path}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>
    <key>StandardOutPath</key>
    <string>{log_path}</string>
    <key>StandardErrorPath</key>
    <string>{log_path}</string>
</dict>
</plist>
"""
