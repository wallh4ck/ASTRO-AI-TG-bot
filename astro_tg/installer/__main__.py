"""CLI entry point: python3 -m astro_tg.installer [--uninstall] [options]."""

from __future__ import annotations

import argparse
import sys

from astro_tg.installer.preflight import detect_platform
from astro_tg.installer.prompt import UI, NonInteractiveError
from astro_tg.installer.wizard import InstallArgs, Installer, SystemOps


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="astro-tg-installer", description="ASTRO TG installer wizard"
    )
    parser.add_argument("--token", default="", help="Telegram bot token (avoid; prompting is safer)")
    parser.add_argument("--backend", default="", choices=["qemu", "lima", "native"])
    parser.add_argument("--admin-id", type=int, default=0, help="admin Telegram user id")
    parser.add_argument(
        "--extra-users", default="", help="comma-separated extra allowed user ids"
    )
    parser.add_argument("--prefix", default="", help="install prefix (default /opt/astro-tg)")
    parser.add_argument("--config-dir", default="", help="config directory (default /etc/astro-tg)")
    parser.add_argument("--state-dir", default="", help="state directory (default /var/lib/astro-tg)")
    parser.add_argument("--non-interactive", action="store_true", help="scripted install, no prompts")
    parser.add_argument("--uninstall", action="store_true", help="uninstall ASTRO TG")
    parser.add_argument(
        "--purge", action="store_true",
        help="uninstall: also delete config/secrets/state (with --non-interactive)",
    )
    parser.add_argument(
        "--allow-unsafe-native", action="store_true",
        help="explicitly allow native backend with multiple users",
    )
    parser.add_argument(
        "--confirm-native", action="store_true",
        help="non-interactive confirmation of the native-backend risk",
    )
    args = parser.parse_args(argv)

    extra = [int(x) for x in args.extra_users.replace(" ", "").split(",") if x] \
        if args.extra_users else []

    interactive = not args.non_interactive
    ui = UI(interactive=interactive)
    platform = detect_platform()
    install_args = InstallArgs(
        token=args.token,
        backend=args.backend,
        admin_id=args.admin_id,
        extra_users=extra,
        prefix=args.prefix,
        config_dir=args.config_dir,
        state_dir=args.state_dir,
        non_interactive=not interactive,
        uninstall=args.uninstall,
        purge=args.purge,
        allow_unsafe_native=args.allow_unsafe_native,
        confirm_native=args.confirm_native,
    )
    try:
        return Installer(ui, platform, SystemOps(), install_args).run()
    except (NonInteractiveError, KeyboardInterrupt) as exc:
        if isinstance(exc, KeyboardInterrupt):
            print("\ninterrupted - nothing half-written (atomic writes only)", file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except EOFError:
        print("error: input ended unexpectedly", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
