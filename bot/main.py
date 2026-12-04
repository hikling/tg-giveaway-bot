from __future__ import annotations

import asyncio
import logging
import signal
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiohttp import web

from bot.draft_storage import DraftStorage
from bot.i18n import load_locales
from bot.service_scope import group_access, service_request, service_update
from bot.settings import get_settings

log = logging.getLogger("bot")

# Keep incoming bursts queued at Telegram instead of creating unlimited
# in-process tasks that all wait for SQLite's single writer.
UPDATE_CONCURRENCY = 24


def _setup_logging(level: str) -> None:
    configured_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=configured_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    # Several periodic jobs run every second. Show their routine scheduling and
    # completion messages only when the operator explicitly enables debugging.
    logging.getLogger("apscheduler").setLevel(
        logging.WARNING if configured_level == logging.INFO else configured_level
    )


def _banner(settings) -> None:
    log.info("=" * 60)
    log.info(" tg-giveaway-bot starting")
    log.info(
        " lang=%s tz=%s db=%s",
        settings.default_lang,
        settings.tz,
        settings.database_url.split("://", 1)[0],
    )
    log.info(
        " gates: account_age=%s min_user_id=%s poetry_attempts=5",
        "on" if settings.account_age_gate else "off",
        settings.min_user_id or "(no filter)",
    )
    log.info(" admins=%s", settings.admin_ids or "(none)")
    # The webhook path embeds WEBHOOK_SECRET; logging the full URL would
    # write a bearer credential into log files.
    log.info(" webhook=%s", settings.masked_webhook_url())
    log.info("=" * 60)


def _install_signal_handlers(stop: asyncio.Event) -> None:
    """Bridge SIGINT/SIGTERM onto ``stop`` so shutdown hooks actually run."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            # Windows has no loop signal handlers; KeyboardInterrupt still
            # unwinds through the finally block, SIGTERM needs a fallback.
            try:
                signal.signal(sig, lambda *_: stop.set())
            except (OSError, ValueError):
                log.debug("cannot install handler for %s", sig)


def build_dispatcher(bot: Bot) -> Dispatcher:
    from bot.handlers import build_router

    bot.session.middleware(service_request)
    dp = Dispatcher(storage=DraftStorage(), disable_fsm=True)
    dp.update.outer_middleware(service_update)
    dp.message.middleware(group_access)
    dp.callback_query.middleware(group_access)
    # Persist a draft only after the originating chat has passed the location check.
    dp.update.outer_middleware(dp.fsm)
    dp.include_router(build_router())
    return dp


async def main() -> None:
    settings = get_settings()
    _setup_logging(settings.log_level)
    _banner(settings)

    load_locales(settings.default_lang)

    from bot.db.base import init_db
    from bot.services.admin_menu import configure_admin_menus
    from bot.services.red_packets import restore_passphrases
    from bot.services.scheduler import GiveawayScheduler
    from bot.web.routes import register_web_routes
    from bot.web.webhook import register_webhook

    await init_db(settings.database_url)
    await restore_passphrases()

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = build_dispatcher(bot)

    scheduler = GiveawayScheduler(bot=bot, tz=settings.tz)
    dp["scheduler"] = scheduler

    app = web.Application()
    app["bot"] = bot
    app["dp"] = dp
    app["settings"] = settings
    app["scheduler"] = scheduler

    if settings.webhook_base_url:
        register_webhook(app, dp, bot, settings)
    register_web_routes(app)
    webhook_registered = False

    async def on_startup(_app: web.Application) -> None:
        await scheduler.restore_from_db(background=True)
        scheduler.start()

    async def on_shutdown(_app: web.Application) -> None:
        await scheduler.stop_recovery()
        if webhook_registered:
            try:
                await bot.delete_webhook()
            except Exception:
                log.exception("delete_webhook failed")
        scheduler.shutdown()
        await bot.session.close()

    app.on_startup.append(on_startup)
    app.on_shutdown.insert(0, on_shutdown)

    runner = web.AppRunner(app, access_log=None)
    try:
        await runner.setup()
        site = web.TCPSite(runner, host=settings.web_host, port=settings.web_port)
        await site.start()
        log.info("listening on %s:%d", settings.web_host, settings.web_port)
        await _configure_delivery(bot, settings, allowed_updates=dp.resolve_used_update_types())
        webhook_registered = settings.webhook_mode
        await configure_admin_menus(bot, settings)
        if settings.webhook_base_url:
            stop = asyncio.Event()
            _install_signal_handlers(stop)
            await stop.wait()
        else:
            await dp.start_polling(
                bot, close_bot_session=False, tasks_concurrency_limit=UPDATE_CONCURRENCY
            )
    finally:
        # Also clean up if registration or binding the HTTP port fails.
        await runner.cleanup()
        await scheduler.stop_recovery()
        scheduler.shutdown()
        await bot.session.close()
        from bot.db.base import get_engine

        await get_engine().dispose()


async def _configure_delivery(bot: Bot, settings, *, allowed_updates: list[str] | None = None) -> None:
    """Switch delivery modes while preserving queued updates by default."""
    if settings.webhook_mode:
        await bot.set_webhook(
            url=settings.webhook_url,
            secret_token=settings.webhook_secret,
            max_connections=UPDATE_CONCURRENCY,
            drop_pending_updates=settings.drop_pending_updates,
            allowed_updates=allowed_updates,
        )
        log.info("webhook registered → %s", settings.masked_webhook_url())
    else:
        await bot.delete_webhook(drop_pending_updates=settings.drop_pending_updates)
        log.info("WEBHOOK_BASE_URL is empty — starting in polling mode.")
