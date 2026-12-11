import asyncio
import logging
import subprocess
import sys
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher
from aiogram.client.bot import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import ClientConnectionError, UnixConnector
from aiohttp.web import run_app
from aiohttp.web_app import Application
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from piccolo.engine import engine_finder

from app.bot.handlers import router
from app.bot.middlewares import RetryRequestMiddleware
from app.config_reader import Settings
from app.db.tables import PROJECT_TABLES
from app.parser import get_kwork_projects, get_upwork_projects
from app.web.routes import create_offer, get_offers, home
from app.bot.quota_handlers import quota_router


class _TelegramConnector(UnixConnector):
    """SSH передаёт поток до Bot API. TLS и проверка сертификата остаются здесь."""

    async def _create_connection(self, req, traces, timeout):
        if (req.url.scheme, req.host, req.port) != ("https", "api.telegram.org", 443):
            raise ClientConnectionError("Unexpected Telegram API destination")
        try:
            _, protocol = await asyncio.get_running_loop().create_unix_connection(
                self._factory, self.path, ssl=True, server_hostname=req.host,
            )
        except OSError as exc:
            raise ClientConnectionError(str(exc)) from exc
        return protocol


def _migrate_sqlite_columns() -> None:
    """
    Idempotent миграция SQLite: добавляет колонки введённые после первичной схемы.
    Запускается на каждом старте; для уже существующих колонок — no-op.
    """
    import os
    import sqlite3

    db_file = os.path.join("app", "db", "database", "projects.db")
    if not os.path.exists(db_file):
        return

    conn = sqlite3.connect(db_file)
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(project)")
        cols = {row[1] for row in cur.fetchall()}
        if "first_seen_at" not in cols:
            cur.execute("ALTER TABLE project ADD COLUMN first_seen_at TIMESTAMP")
            conn.commit()
            logging.getLogger(__name__).info(
                "DB migration: added project.first_seen_at"
            )
        # Волна 5: колонки для кнопок и динамики откликов
        _log = logging.getLogger(__name__)
        for col, ddl in (
            ("kwork_price", "ALTER TABLE project ADD COLUMN kwork_price INTEGER DEFAULT 0"),
            ("offers_at_first", "ALTER TABLE project ADD COLUMN offers_at_first INTEGER DEFAULT 0"),
            ("offers_rechecked", "ALTER TABLE project ADD COLUMN offers_rechecked INTEGER DEFAULT -1"),
            ("recheck_done", "ALTER TABLE project ADD COLUMN recheck_done INTEGER DEFAULT 0"),
            ("next_recheck_at", "ALTER TABLE project ADD COLUMN next_recheck_at INTEGER DEFAULT 0"),
            ("tg_message_id", "ALTER TABLE project ADD COLUMN tg_message_id INTEGER DEFAULT 0"),
            ("card_text", "ALTER TABLE project ADD COLUMN card_text TEXT DEFAULT ''"),
        ):
            if col not in cols:
                cur.execute(ddl)
                conn.commit()
                _log.info("DB migration: added project.%s", col)
    finally:
        conn.close()


async def database_connection(config: Settings, close=False, persist=True) -> None:
    db = engine_finder(config.piccolo_conf)

    if db.engine_type == "sqlite":
        if close:
            return

        if not persist:
            for table in reversed(PROJECT_TABLES):
                await table.alter().drop_table(if_exists=True)

        for table in PROJECT_TABLES:
            await table.create_table(if_not_exists=True)

        _migrate_sqlite_columns()
    else:
        if close:
            return await db.close_connection_pool()

        await db.start_connection_pool()


async def on_startup(
    bot: Bot, base_url: str, scheduler: AsyncIOScheduler, config: Settings
):
    use_polling = not bool(base_url)
    webhook_url = "" if use_polling else "{url}/webhook".format(url=base_url)

    await database_connection(config, persist=True)
    config.telegram_ready = False
    scheduler.add_job(
        get_kwork_projects, "interval", minutes=10, kwargs={"bot": bot, "config": config},
        next_run_time=datetime.now() + timedelta(seconds=45),
    )
    scheduler.start()

    if use_polling:
        # Kwork уже собирает очередь. Сохраняем команды управления, включая /pause.
        while True:
            try:
                me = await bot.me()
                await bot.delete_webhook(drop_pending_updates=False)
                break
            except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as exc:
                delay = exc.retry_after if isinstance(exc, TelegramRetryAfter) else 30
                logging.warning("Telegram недоступен (%s), повтор через %d с. Kwork собирает очередь.",
                                type(exc).__name__, delay)
                await asyncio.sleep(delay)
    else:
        me = await bot.me()
        webhook_info = await bot.get_webhook_info()
        if webhook_info.url != webhook_url:
            await bot.delete_webhook(drop_pending_updates=True)
        await bot.set_webhook(webhook_url)

    config.bot_username = me.username
    # В polling перед отправкой дождёмся обработки накопившихся команд.
    config.telegram_ready = not use_polling
    scheduler.add_job(
        get_upwork_projects, "interval", minutes=15, kwargs={"bot": bot, "config": config},
    )

    # Notify admin that the bot is up and which code version is loaded
    try:
        git_sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except Exception:
        git_sha = "unknown"
    startup_msg = (
        "✅ <b>Бот запущен</b>\n"
        f"Время: <code>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</code>\n"
        f"Версия: <code>{git_sha}</code>\n"
        f"Режим: <code>{'long polling' if use_polling else 'webhook ' + webhook_url}</code>\n"
        f"Фильтр: {'Claude haiku' if config.anthropic_api_key else 'выключен'}"
    )
    try:
        await bot.send_message(chat_id=config.tg_admin, text=startup_msg)
    except Exception as exc:
        logging.warning("Failed to send startup notification: %s", exc)


async def on_shutdown(config: Settings, scheduler: AsyncIOScheduler):
    await database_connection(config, close=True)

    scheduler.shutdown(wait=False)


def create_bot(config: Settings) -> Bot:
    if config.telegram_unix_socket:
        session = AiohttpSession()
        session._connector_type = _TelegramConnector
        session._connector_init = {"path": config.telegram_unix_socket}
        logging.getLogger(__name__).info("Telegram Bot API через закрытый сокет")
    elif config.tg_api_url:
        api_server = TelegramAPIServer.from_base(config.tg_api_url.rstrip("/"))
        session = AiohttpSession(api=api_server)
        logging.getLogger(__name__).info(
            "Bot API через прокси: %s", config.tg_api_url,
        )
    else:
        session = AiohttpSession()
    session.middleware(RetryRequestMiddleware(config))

    return Bot(
        token=config.tg_token,
        session=session,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview_is_disabled=True,
        ),
    )


def _build_dispatcher(config: Settings, bot: Bot) -> tuple[Dispatcher, AsyncIOScheduler]:
    dp = Dispatcher()
    dp["base_url"] = config.app_base_url
    dp["config"] = config

    if config.app_base_url:
        dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    dp.include_router(router)
    dp.include_router(quota_router)

    scheduler = AsyncIOScheduler()
    dp["scheduler"] = scheduler
    return dp, scheduler


async def _run_polling(config: Settings) -> None:
    bot = create_bot(config)
    dp, scheduler = _build_dispatcher(config, bot)
    logging.getLogger(__name__).info("Стартую в режиме long polling")
    # При недоступном Telegram процесс должен принимать SIGTERM до входа в polling.
    await on_startup(bot, config.app_base_url, scheduler, config)
    await dp.start_polling(bot)


def _run_webhook(config: Settings) -> None:
    bot = create_bot(config)
    dp, _ = _build_dispatcher(config, bot)

    app = Application()
    app["bot"] = bot

    app.router.add_get("/", home)
    app.router.add_post("/generate", create_offer)
    app.router.add_get("/offers", get_offers)

    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)

    run_app(app, host=config.app_host, port=config.app_port)


def main():
    config = Settings()
    if config.app_base_url:
        _run_webhook(config)
    else:
        asyncio.run(_run_polling(config))


if __name__ == "__main__":
    # force=True: какой-то импорт (kwork/g4f/anthropic) ставит свой StreamHandler
    # на stderr раньше нас, без force basicConfig становится no-op.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        force=True,
    )
    main()
