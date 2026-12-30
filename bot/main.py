import asyncio
import hmac
import logging
import json
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, MenuButtonCommands
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage

from bot.database.methods import check_category_cached
from bot.database.methods.audit import start_audit_buffer, stop_audit_buffer
from bot.handlers.admin.shop_management import init_stats_cache
from bot.misc import EnvKeys
from bot.handlers import register_all_handlers
from bot.database.models import register_models
from bot.logger_mesh import configure_logging
from bot.middleware import setup_rate_limiting, RateLimitConfig, I18nMiddleware, ActivityLoggerMiddleware
from bot.middleware.dispatcher_ctx import DispatcherMiddleware
from bot.middleware.security import SecurityMiddleware, AuthenticationMiddleware, set_auth_middleware
from bot.misc.caching import init_cache_manager, get_cache_manager
from bot.misc.caching import CacheScheduler
from bot.misc.caching import get_redis_storage
from bot.misc.services import RecoveryManager, CleanupManager
from bot.misc.services.supplier_scheduler import get_scheduler
from bot.misc.services.activity_cleanup import get_activity_cleanup_scheduler
from bot.misc.metrics import init_metrics, get_metrics, AnalyticsMiddleware
from bot.database.main import Database as _Database


@dataclass
class AppContext:
    """Holds the lifecycle-managed components for one bot run.

    Replaces the old module-level globals so startup, the run loop and shutdown
    pass state explicitly instead of reaching into ambient globals.
    """
    recovery_manager: Optional[RecoveryManager] = None
    cleanup_manager: Optional[CleanupManager] = None
    cache_scheduler: Optional[CacheScheduler] = None
    admin_server: Optional["object"] = None  # uvicorn.Server, imported lazily
    admin_server_task: Optional[asyncio.Task] = None
    webhook_server: Optional["object"] = None  # uvicorn.Server for the webhook listener
    webhook_server_task: Optional[asyncio.Task] = None
    webhook_active: bool = False


# ---------------------------------------------------------------------------
# Startup steps (each does one thing; called in order by `_startup`)
# ---------------------------------------------------------------------------

def _setup_rate_limiting(dp: Dispatcher, auth_middleware: AuthenticationMiddleware):
    """Register the rate-limit middleware (shares the auth role cache)."""
    return setup_rate_limiting(dp, RateLimitConfig(), auth_middleware=auth_middleware)


# --- v86 maintenance mode (bot): same site_settings as the shop ---
_MAINT_CACHE = {"at": -100.0, "on": False, "msg": ""}
_MAINT_DEFAULT = "الخدمة متوقفة مؤقتاً للصيانة — نعود قريباً بإذن الله."


def _maint_admin_ids():
    ids = set()
    for attr in ("ADMINS", "ADMIN_ID", "OWNER_ID"):
        raw = getattr(EnvKeys, attr, None)
        if not raw:
            continue
        items = raw if isinstance(raw, (list, tuple, set)) else str(raw).split(",")
        for x in items:
            try:
                ids.add(int(str(x).strip()))
            except (ValueError, TypeError):
                pass
    return ids


async def _maintenance_state():
    import time as _time
    now = _time.monotonic()
    if now - _MAINT_CACHE["at"] < 15:
        return _MAINT_CACHE["on"], _MAINT_CACHE["msg"]
    try:
        from sqlalchemy import text as _sql_text
        async with _Database().session() as session:
            rows = (await session.execute(_sql_text(
                "SELECT name, value FROM site_settings "
                "WHERE name IN ('maintenance_mode', 'maintenance_message')"
            ))).all()
        d = {r[0]: (r[1] or "") for r in rows}
        _MAINT_CACHE.update(
            at=now, on=d.get("maintenance_mode") == "1",
            msg=(d.get("maintenance_message") or "").strip() or _MAINT_DEFAULT)
    except Exception:
        _MAINT_CACHE["at"] = now  # fail-open; retry after the cache window
        return False, ""
    return _MAINT_CACHE["on"], _MAINT_CACHE["msg"]


class MaintenanceMiddleware:
    """During maintenance: customers get the chosen message, buying and
    top-up never reach handlers; admins pass through to manage."""

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is not None and user.id in _maint_admin_ids():
            return await handler(event, data)
        on, msg = await _maintenance_state()
        if not on:
            return await handler(event, data)
        if hasattr(event, "data") and hasattr(event, "message"):
            try:
                await event.answer("الخدمة متوقفة مؤقتاً", show_alert=True)
            except Exception:
                pass
            try:
                if event.message and event.message.chat.type == "private":
                    await event.message.answer(msg)
            except Exception:
                pass
            return None
        chat = getattr(event, "chat", None)
        if chat is not None and chat.type == "private":
            try:
                await event.answer(msg)
            except Exception:
                pass
        return None


def _register_middlewares(
        dp: Dispatcher,
        i18n_middleware: I18nMiddleware,
        analytics_middleware: AnalyticsMiddleware,
        auth_middleware: AuthenticationMiddleware,
        security_middleware: SecurityMiddleware,
) -> None:
    """Register non-rate-limit middlewares."""
    # Inject Dispatcher into all handlers

    dp.update.outer_middleware(DispatcherMiddleware(dp))

    dp.message.middleware(i18n_middleware)
    dp.callback_query.middleware(i18n_middleware)

    dp.message.middleware(analytics_middleware)
    dp.callback_query.middleware(analytics_middleware)

    dp.message.middleware(auth_middleware)
    dp.callback_query.middleware(auth_middleware)

    dp.message.middleware(security_middleware)
    dp.callback_query.middleware(security_middleware)

    # Activity logger (يسجّل كل نشاط)
    activity_logger = ActivityLoggerMiddleware()
    dp.message.middleware(activity_logger)
    dp.callback_query.middleware(activity_logger)

    # v86 maintenance gate: outer, so /start and every button are covered
    _maint_mw = MaintenanceMiddleware()
    dp.message.outer_middleware(_maint_mw)
    dp.callback_query.outer_middleware(_maint_mw)

    logging.info("Security, i18n, and activity logger middlewares initialized")


async def _setup_caching(storage) -> Optional[CacheScheduler]:
    """Initialize the Redis cache manager, warm critical caches and start the
    cache scheduler. Returns the started scheduler, or None when Redis is off.

    Reuses the dispatcher's storage rather than opening a second connection, so
    the cache and the FSM agree on whether Redis is actually available.
    """
    if not isinstance(storage, RedisStorage):
        logging.warning("Redis not available - caching disabled")
        return None

    # Use the same Redis for caching
    await init_cache_manager(storage.redis)

    # Initialize the statistics cache
    init_stats_cache()

    # Warm up critical caches at startup
    await warm_up_critical_caches()

    logging.info("Cache system initialized and warmed up")

    scheduler = CacheScheduler()
    await scheduler.start()
    return scheduler


async def _start_admin_server(bot: Bot):
    """Create and start the admin web server as a background task; return it."""
    import uvicorn
    from bot.web import create_admin_app

    # The bot goes in so panel edits can reach users (e.g. restock notifications).
    admin_app = create_admin_app(bot)
    import os as _os
    _admin_port = int(_os.getenv("PORT", EnvKeys.ADMIN_PORT))
    config = uvicorn.Config(
        admin_app,
        host=EnvKeys.ADMIN_HOST,
        port=_admin_port,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    # Keep a strong reference: the loop only holds a weak one, so a task nobody references can be garbage-collected mid-run.
    task = asyncio.create_task(server.serve())
    return server, task


async def _startup(dp: Dispatcher, bot: Bot, ctx: AppContext, storage) -> None:
    """Wire the application together, mutating `ctx` with started components."""
    # Registration of handlers and models
    register_all_handlers(dp)
    from bot.misc.services.updates_channel import handle_updates_channel_post as _handle_channel_post
    dp.channel_post.register(_handle_channel_post)
    await register_models()

    # Currency-difference column (v26.8): ensure suppliers.currency_diff_percent
    # exists before the admin panel or the sync reads it.
    from bot.misc.services.supplier_sync import ensure_supplier_currency_diff_column
    await ensure_supplier_currency_diff_column()

    # v243: hidden-supplier + permanent blocklist schema, then hide
    # any already-listed blocked product store-wide (Israel ban).
    # Guarded: failure never breaks startup; sync/admin retry ensure.
    try:
        from bot.misc.services.blocklist import (
            ensure_v243_schema, sweep_blocked_products)
        await ensure_v243_schema()
        async with _Database().session() as _bl_session:
            await sweep_blocked_products(_bl_session)
            await _bl_session.commit()
    except Exception:
        logging.exception("v243 blocklist startup sweep failed")

    # Button English name column (v26.9): ensure bot_buttons.button_text_en
    # exists before the admin panel reads it.
    from bot.keyboards.dynamic import ensure_button_text_en_column
    await ensure_button_text_en_column()

    # Seed the 23 bilingual rules once (REPLACE mode, sentinel-guarded).
    # Guarded so a seeding failure can never break startup.
    try:
        from bot.misc.services.rules_seed import ensure_yemen_rules_seeded

        await ensure_yemen_rules_seeded()
    except Exception:
        logging.exception("Rules seeding failed - existing rules unaffected")

    # Security & authentication middleware
    security_middleware = SecurityMiddleware()
    auth_middleware = AuthenticationMiddleware()
    set_auth_middleware(auth_middleware)
    await auth_middleware.load_blocked_users()

    # Rate limiting (shares auth_middleware's role cache)
    _setup_rate_limiting(dp, auth_middleware)

    # Metrics + analytics middleware
    metrics = init_metrics()
    analytics_middleware = AnalyticsMiddleware(metrics)
    i18n_middleware = I18nMiddleware()

    _register_middlewares(dp, i18n_middleware, analytics_middleware, auth_middleware, security_middleware)

    # Batch audit
    await start_audit_buffer()

    # Caching (optional Redis) and background services
    ctx.cache_scheduler = await _setup_caching(storage)

    ctx.recovery_manager = RecoveryManager(bot)
    await ctx.recovery_manager.start()

    ctx.cleanup_manager = CleanupManager()
    await ctx.cleanup_manager.start()

    ctx.admin_server, ctx.admin_server_task = await _start_admin_server(bot)

    logging.info(f"Recovery and admin panel initialized on {EnvKeys.ADMIN_HOST}:{ctx.admin_server.config.port}")


    # Start supplier auto-sync scheduler
    try:
        get_scheduler().start()
        logging.info("Supplier sync scheduler started")
    except Exception as e:
        logging.error(f"Failed to start supplier scheduler: {e}")

    # SMM live progress poller (customer chat message auto-update)
    try:
        from bot.misc.services.smm_progress import start_live_progress_poller
        start_live_progress_poller(bot)
    except Exception as e:
        logging.error(f"Failed to start live progress poller: {e}")

    # HeroSMS activation poller (code delivery / auto-refund)
    try:
        from bot.misc.services.hero_progress import start_hero_poller
        start_hero_poller(bot)
    except Exception as e:
        logging.error(f"Failed to start HeroSMS poller: {e}")

    # Bot Rise SMS poller (code delivery / auto-refund, v300)
    try:
        from bot.misc.services.sms_progress import start_sms_poller
        start_sms_poller(bot)
    except Exception as e:
        logging.error(f"Failed to start SMS poller: {e}")

    # Start activity cleanup scheduler (auto-delete > 30 days)
    try:
        get_activity_cleanup_scheduler().start()
        logging.info("Activity cleanup scheduler started")
    except Exception as e:
        logging.error(f"Failed to start activity cleanup scheduler: {e}")

async def warm_up_critical_caches():
    """Warming of critical caches at startup"""
    from bot.database.methods.read import (
        get_user_count_cached,
        select_admins_cached
    )

    cache_manager = get_cache_manager()
    if not cache_manager:
        return

    try:
        from bot.database.methods import query_categories

        # Independent warm-ups
        _counts, categories = await asyncio.gather(
            asyncio.gather(get_user_count_cached(), select_admins_cached()),
            query_categories(limit=5),
        )
        await asyncio.gather(*(check_category_cached(c) for c in categories))

        logging.info("Critical caches warmed up successfully")
    except Exception as e:
        logging.error(f"Failed to warm up caches: {e}")


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------

async def _shutdown(ctx: AppContext, bot: Bot) -> None:
    """Graceful shutdown: persist metrics, stop services, close connections."""
    logging.info("Starting shutdown...")

    # Create a data directory if it does not exist
    Path("data").mkdir(exist_ok=True)

    # Saving metrics
    metrics = get_metrics()
    if metrics:
        summary = metrics.get_metrics_summary()
        with open("data/final_metrics.json", "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)

    try:
        from bot.misc.services.smm_progress import stop_live_progress_poller
        await stop_live_progress_poller()
    except Exception:
        pass

    try:
        from bot.misc.services.hero_progress import stop_hero_poller
        await stop_hero_poller()
    except Exception:
        pass

    try:
        from bot.misc.services.sms_progress import stop_sms_poller
        await stop_sms_poller()
    except Exception:
        pass

    if ctx.recovery_manager:
        await ctx.recovery_manager.stop()

    if ctx.cleanup_manager:
        await ctx.cleanup_manager.stop()

    if ctx.cache_scheduler:
        await ctx.cache_scheduler.stop()

    # Delete webhook if it was active
    if ctx.webhook_active:
        try:
            await bot.delete_webhook()
        except Exception as e:
            logging.error(f"Failed to delete webhook: {e}")

    # Admin + webhook servers stop
    if ctx.admin_server:
        ctx.admin_server.should_exit = True
    if ctx.webhook_server:
        ctx.webhook_server.should_exit = True

    # Close CryptoPay shared HTTP session
    from bot.misc.services.payment import CryptoPayAPI
    await CryptoPayAPI.close_session()

    # Let fire-and-forget invalidations and audit rows land while the engine and Redis are both still open.
    from bot.database.methods.cache_utils import drain_background_tasks
    await drain_background_tasks()

    # Drain buffered audit rows while the engine is still open.
    await stop_audit_buffer()

    # Close database engine
    await _Database().dispose()

    logging.info("Shutdown completed")

    # Flush queued file-log records (also registered via atexit as a fallback).
    from bot.logger_mesh import shutdown_logging
    shutdown_logging()


# ---------------------------------------------------------------------------
# Run loop
# ---------------------------------------------------------------------------

    # Stop supplier auto-sync scheduler
    try:
        await get_scheduler().stop()
        logging.info("Supplier sync scheduler stopped")
    except Exception as e:
        logging.error(f"Failed to stop supplier scheduler: {e}")

    # Stop activity cleanup scheduler
    try:
        await get_activity_cleanup_scheduler().stop()
        logging.info("Activity cleanup scheduler stopped")
    except Exception as e:
        logging.error(f"Failed to stop activity cleanup scheduler: {e}")


def _configure_logging() -> None:
    configure_logging(
        console=EnvKeys.LOG_TO_STDOUT == "1",
        debug=EnvKeys.DEBUG == "1"
    )


_ALLOWED_UPDATES = [
    "message",
    "callback_query",
    "pre_checkout_query",
    "successful_payment",
    "chat_member",
    "my_chat_member",
    "channel_post",
]


def _install_shutdown_signals(callback) -> None:
    """Route SIGINT/SIGTERM to `callback`.

    aiogram installs these itself for polling (handle_signals=True); webhook mode
    has to do it, or SIGTERM from `docker stop` kills the process outright and
    the graceful shutdown never runs.
    """
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, callback)
        except (NotImplementedError, AttributeError, ValueError, RuntimeError):
            try:
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(callback))
            except (ValueError, OSError):
                logging.warning("Could not install a shutdown handler for %s", sig)

async def _run_webhook(dp: Dispatcher, bot: Bot, ctx: AppContext) -> None:
    """Run in webhook mode on a dedicated app and port.

    The webhook endpoint has to be reachable from Telegram; the admin panel must
    not be.
    """
    import uvicorn
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import Route
    from aiogram.types import Update

    webhook_path = EnvKeys.WEBHOOK_PATH or "/webhook"
    webhook_url = f"{EnvKeys.WEBHOOK_URL}{webhook_path}"

    await bot.set_webhook(
        url=webhook_url,
        secret_token=EnvKeys.WEBHOOK_SECRET or None,
        allowed_updates=_ALLOWED_UPDATES,
    )
    ctx.webhook_active = True
    logging.info(f"Webhook set: {webhook_url}")

    # Strong references to in-flight update tasks (the loop keeps only weak ones).
    pending: set[asyncio.Task] = set()

    async def webhook_handler(request: Request) -> Response:
        """Process incoming webhook updates"""
        # Verify secret token
        if EnvKeys.WEBHOOK_SECRET:
            token = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(str(token), str(EnvKeys.WEBHOOK_SECRET)):
                return Response(status_code=403)

        body = await request.body()
        try:
            update = Update.model_validate_raw(body)
        except Exception as e:
            # A malformed body is not worth a 500 — Telegram would retry it.
            logging.warning(f"Discarding unparseable webhook update: {e}")
            return Response(status_code=200)

        task = asyncio.create_task(dp.feed_update(bot=bot, update=update))
        pending.add(task)
        task.add_done_callback(pending.discard)
        return Response(status_code=200)

    webhook_app = Starlette(routes=[Route(webhook_path, webhook_handler, methods=["POST"])])
    config = uvicorn.Config(
        webhook_app,
        host=EnvKeys.WEBHOOK_HOST,
        port=EnvKeys.WEBHOOK_PORT,
        log_level="warning",
    )
    ctx.webhook_server = uvicorn.Server(config)
    ctx.webhook_server_task = asyncio.create_task(ctx.webhook_server.serve())
    logging.info(
        "Webhook listener on %s:%s%s",
        EnvKeys.WEBHOOK_HOST, EnvKeys.WEBHOOK_PORT, webhook_path,
    )

    stop = asyncio.Event()
    _install_shutdown_signals(stop.set)

    stop_waiter = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait(
            {stop_waiter, ctx.webhook_server_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        stop_waiter.cancel()

    # Stop accepting new updates, then let the in-flight ones finish.
    ctx.webhook_server.should_exit = True
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def start_bot() -> None:
    """Start the bot with enhanced security and monitoring"""

    _configure_logging()
    EnvKeys.validate()

    # Retrieve storage (Redis or Memory). get_redis_storage pings first, so a None here means Redis is genuinely unreachable, not merely unconfigured.
    storage = await get_redis_storage() or MemoryStorage()
    if isinstance(storage, MemoryStorage):
        logging.warning(
            "Using MemoryStorage - FSM states will be lost on restart! "
            "Consider setting up Redis for production."
        )

    dp = Dispatcher(storage=storage)
    ctx = AppContext()

    async with Bot(
            token=EnvKeys.TOKEN,
            default=DefaultBotProperties(
                parse_mode="HTML",
                link_preview_is_disabled=False,
                protect_content=False,
            ),
    ) as bot:
        # Configure Telegram's commands menu before any polling/webhook startup.
        await bot.set_my_commands([
            BotCommand(command="start", description="Start the bot"),
        ])
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())

        bot_info = await bot.get_me()
        logging.info(f"Starting bot: @{bot_info.username} (ID: {bot_info.id})")

        await _startup(dp, bot, ctx, storage)

        try:
            if EnvKeys.WEBHOOK_ENABLED == "1" and EnvKeys.WEBHOOK_URL:
                await _run_webhook(dp, bot, ctx)
            else:
                await dp.start_polling(
                    bot,
                    allowed_updates=_ALLOWED_UPDATES,
                    handle_signals=True,
                )
        except Exception as e:
            logging.error(f"Bot error: {e}")
            raise
        finally:
            # Correctly closing connections (called once, whether normal or abnormal exit)
            await _shutdown(ctx, bot)

            if isinstance(storage, RedisStorage):
                await storage.close()
                logging.info("Redis connection closed")
