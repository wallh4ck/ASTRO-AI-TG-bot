"""aiogram dispatcher lifecycle: build, run, graceful shutdown."""

from __future__ import annotations

import asyncio
import logging
import signal

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from astro_tg import __version__
from astro_tg.agent.orchestrator import AgentLoop
from astro_tg.config import Config
from astro_tg.providers.service import ProviderService
from astro_tg.sandbox.base import SandboxError
from astro_tg.sandbox.manager import SandboxManager
from astro_tg.storage.database import Database
from astro_tg.storage.providers import ProviderStore
from astro_tg.storage.secrets import SecretStore
from astro_tg.storage.sessions import SessionStore
from astro_tg.tools.gateway import ToolGateway

from . import commands
from .middlewares import AccessControlMiddleware, RateLimitMiddleware
from .wizard import WizardManager

log = logging.getLogger(__name__)


def build_dispatcher(
    config: Config,
    store: SessionStore,
    secrets: SecretStore,
    providers: ProviderService,
    wizards: WizardManager,
    agent: AgentLoop | None = None,
    sandbox: SandboxManager | None = None,
) -> Dispatcher:
    if sandbox is None:
        sandbox = SandboxManager(config)
    if agent is None:
        agent = AgentLoop(store, providers, tools=ToolGateway(sandbox))
    dp = Dispatcher(config=config, store=store, secrets=secrets, providers=providers,
                    wizards=wizards, agent=agent, sandbox=sandbox)
    dp.message.middleware(AccessControlMiddleware(config))
    dp.message.middleware(RateLimitMiddleware(config))
    dp.include_router(commands.start.router)
    dp.include_router(commands.help.router)
    dp.include_router(commands.status.router)
    dp.include_router(commands.sessions.router)
    dp.include_router(commands.providers.router)
    dp.include_router(commands.models.router)
    dp.include_router(commands.sandbox.router)
    # chat router: plain-text agent answers — after commands, BEFORE the login
    # catch-all (its handler skips when a wizard is active)
    dp.include_router(commands.chat.router)
    # login router goes LAST: its catch-all handles plain-text wizard answers
    dp.include_router(commands.login.router)
    return dp


async def run(config: Config, secrets: SecretStore, db: Database) -> None:
    token = secrets.require("telegram_bot_token")
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    store = SessionStore(db.conn)
    provider_service = ProviderService(secrets, ProviderStore(db.conn))
    try:
        sandbox = SandboxManager(config)
    except SandboxError as exc:
        # e.g. backend=native in a multi-user config without allow_unsafe_native
        log.error("refusing to start: %s", exc)
        raise SystemExit(f"refusing to start: {exc}") from None
    await sandbox.reconcile()  # PLAN §13: restore VM state after a restart
    sandbox.start_reaper()
    dp = build_dispatcher(config, store, secrets, provider_service, WizardManager(),
                          sandbox=sandbox)

    stop = asyncio.Event()

    def _signal(*_: object) -> None:
        log.info("shutdown signal received")
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal)
        except NotImplementedError:  # Windows
            signal.signal(sig, _signal)

    me = await bot.get_me()
    log.info("ASTRO TG v%s started as @%s (long polling)", __version__, me.username)

    try:
        await dp.start_polling(bot, handle_signals=False, _stop_event=stop)  # type: ignore[call-arg]
    finally:
        await sandbox.stop_reaper()
        await bot.session.close()
        db.close()
        log.info("shutdown complete")
