"""CLI entry point: astro-tg run [--config PATH]."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from astro_tg.config import find_config_path, load_config
from astro_tg.logging import setup_logging
from astro_tg.storage.secrets import SecretStore


def main(argv: list[str] | None = None) -> int:
    # Restrictive umask BEFORE anything else: no file the process creates
    # (secrets, database, keys) may ever be group/world readable, and the
    # database/secrets are opened later in this function.
    try:
        import os

        os.umask(0o077)
    except OSError:
        pass

    parser = argparse.ArgumentParser(prog="astro-tg", description="ASTRO TG Telegram bot")
    parser.add_argument("command", nargs="?", choices=["run"], default="run",
                        help="command to run (only 'run' is supported)")
    parser.add_argument("--config", help="path to astro-tg.toml")
    parser.add_argument("--log-level", help="override log level")
    args = parser.parse_args(argv)

    config_path = find_config_path(args.config)
    if config_path is None:
        print("error: config not found (looked for astro-tg.toml)", file=sys.stderr)
        return 2

    config = load_config(config_path)
    if args.log_level:
        config.log_level = args.log_level.upper()
    errors = config.validate()

    try:
        secrets = SecretStore(Path(config.secrets_path))
    except (OSError, PermissionError) as exc:
        print(f"error: cannot load secrets: {exc}", file=sys.stderr)
        return 2

    # First-run pairing (PLAN §9): an empty admin_ids is acceptable when an
    # admin was already claimed in the DB or a setup code is still pending;
    # the bot then answers only /start <code> until the code is claimed.
    if any("admin" in e for e in errors):
        from astro_tg.storage.database import Database

        has_db_admin = False
        try:
            db = Database(Path(config.database_path))
            has_db_admin = db.conn.execute(
                "SELECT 1 FROM users WHERE is_admin=1 LIMIT 1"
            ).fetchone() is not None
            db.close()
        except OSError:
            pass
        if has_db_admin or secrets.get("setup_code"):
            errors = [e for e in errors if "admin" not in e]

    if errors:
        for e in errors:
            print(f"config error: {e}", file=sys.stderr)
        return 2

    setup_logging(config.log_level)
    log = logging.getLogger(__name__)
    log.info("config loaded from %s", config_path)

    from astro_tg.bot.dispatcher import run as run_bot
    from astro_tg.storage.database import Database

    try:
        db = Database(Path(config.database_path))
        asyncio.run(run_bot(config, secrets, db))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
