from os import getenv
import asyncio
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from dotenv import load_dotenv
from hendlers.routes import router
from database import init_db

load_dotenv()
TOKEN = getenv("BOT_TOKEN")

WEBHOOK_BASE_URL = (
    getenv("WEBHOOK_BASE_URL") or getenv("RENDER_EXTERNAL_URL") or ""
).rstrip("/")
WEBHOOK_SECRET = getenv("WEBHOOK_SECRET") or None
WEBHOOK_PATH = "/webhook"
try:
    PORT = int(getenv("PORT") or 10000)
except ValueError:
    PORT = 10000

dp = Dispatcher()
dp.include_router(router)


async def _wait_bot_ready(bot: Bot, attempts: int = 10) -> None:
    """Дожидается первого успешного getMe с повторами при сетевых сбоях."""
    for attempt in range(1, attempts + 1):
        try:
            me = await bot.me()
            print(f"Start @{me.username}")
            return
        except TelegramUnauthorizedError:
            raise
        except TelegramAPIError as e:
            if attempt == attempts:
                raise
            delay = min(2 ** attempt, 30)
            print(
                f"Telegram недоступен (попытка {attempt}/{attempts}): "
                f"{type(e).__name__}. Повтор через {delay} сек..."
            )
            await asyncio.sleep(delay)


def _build_webhook_app(bot: Bot) -> web.Application:
    """aiohttp-приложение: Telegram webhook + health-эндпоинты для Render."""
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/health", health)
    app.router.add_get("/", health)

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
    )
    webhook_handler.register(app, path=WEBHOOK_PATH)

    setup_application(app, dp, bot=bot)
    return app


async def main():
    await init_db()
    bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await _wait_bot_ready(bot)

    if WEBHOOK_BASE_URL:
        webhook_url = f"{WEBHOOK_BASE_URL}{WEBHOOK_PATH}"
        await bot.set_webhook(
            webhook_url,
            secret_token=WEBHOOK_SECRET,
            drop_pending_updates=False,
        )
        print(f"Webhook установлен: {webhook_url}")

        app = _build_webhook_app(bot)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        print(f"Webhook сервер запущен на 0.0.0.0:{PORT}")

        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
    else:
        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except TelegramAPIError as e:
            print(f"Не удалось снять webhook перед polling: {e}")
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())