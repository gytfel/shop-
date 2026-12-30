import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand, BotCommandScopeChat

from config import ADMIN_ID, BOT_TOKEN, GITHUB_TOKEN, WEBAPP_URL
from shop.api import start_api
from shop.handlers import admin_router, common_router, user_router
from shop.payments import CRYPTO_ON, PLATEGA_ON, WEBHOOK_ON, payment_watcher
from shop.state import STATE, alert_admin, close_http_session, menu_watcher, sync_menu_button
from shop.storage import backup_watcher, close_db, health_watcher, init_db, stars_enabled, sync_bot_profile

dp = Dispatcher()


async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Впишите его в /etc/shopbot.env (см. README)")
    if not WEBAPP_URL.startswith("https://"):
        raise SystemExit("WEBAPP_URL должен начинаться с https:// (см. /etc/shopbot.env)")

    init_db()
    if not GITHUB_TOKEN:
        logging.warning("GITHUB_TOKEN не задан: команды /add, /price, /delete работать не будут")
    if not (PLATEGA_ON or CRYPTO_ON or stars_enabled()):
        logging.warning("Способы оплаты не настроены: заказ сразу уходит админу")
    elif not WEBHOOK_ON and (PLATEGA_ON or CRYPTO_ON):
        logging.info("WEBHOOK_SECRET не задан: Platega/CryptoBot проверяются раз в 20 секунд")

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    STATE["username"] = (await bot.get_me()).username
    STATE["bot"] = bot

    buyer_commands = [
        BotCommand(command="start", description="Запустить бота"),
        BotCommand(command="shop", description="Открыть магазин"),
        BotCommand(command="my", description="Мои покупки"),
        BotCommand(command="ref", description="Пригласить друга и бонусы"),
        BotCommand(command="bonus", description="Бонус за подписку на канал"),
        BotCommand(command="support", description="Написать в поддержку"),
    ]
    admin_commands = buyer_commands + [
        BotCommand(command="admin", description="Админ-панель"),
        BotCommand(command="products", description="Список товаров"),
        BotCommand(command="orders", description="Заказы и оплаты"),
        BotCommand(command="order", description="Подробности заказа"),
        BotCommand(command="stats", description="Статистика"),
        BotCommand(command="sources", description="Источники трафика (UTM)"),
        BotCommand(command="reviews", description="Отзывы покупателей"),
        BotCommand(command="accounts", description="Аккаунты и загрузка таблиц"),
        BotCommand(command="base", description="База почт и выгрузка .ods"),
        BotCommand(command="template", description="Скачать шаблон Excel"),
        BotCommand(command="delivery", description="Что выдаётся после оплаты"),
        BotCommand(command="keys", description="Добавить ключи"),
        BotCommand(command="file", description="Прикрепить файл к товару"),
        BotCommand(command="refund", description="Отметить возврат"),
        BotCommand(command="promo", description="Промокоды и скидки"),
        BotCommand(command="refset", description="Процент реферальной программы"),
        BotCommand(command="reviewchan", description="Канал и задержка отзывов"),
        BotCommand(command="subbonus", description="Бонус за подписку на канал"),
        BotCommand(command="broadcast", description="Рассылка пользователям"),
        BotCommand(command="backup", description="Резервная копия базы"),
        BotCommand(command="starsrate", description="Курс Stars и вкл/выкл"),
        BotCommand(command="lowstock", description="Порог малого остатка"),
        BotCommand(command="remind", description="Напоминание о неоплате"),
        BotCommand(command="supportset", description="Аккаунт поддержки"),
        BotCommand(command="maintenance", description="Режим техработ (вкл/выкл)"),
        BotCommand(command="webhooks", description="Адреса для вебхуков оплаты"),
        BotCommand(command="add", description="Добавить товар"),
        BotCommand(command="price", description="Изменить цену"),
        BotCommand(command="edit", description="Изменить товар"),
        BotCommand(command="photo", description="Сменить фото товара"),
        BotCommand(command="delete", description="Удалить товар"),
        BotCommand(command="shopname", description="Название магазина"),
        BotCommand(command="welcome", description="Текст приветствия /start"),
        BotCommand(command="botdesc", description="Описание до нажатия Start"),
        BotCommand(command="banner", description="Баннер витрины"),
        BotCommand(command="caticon", description="Иконка категории"),
    ]
    await bot.set_my_commands(buyer_commands)
    if ADMIN_ID:
        try:
            await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID))
        except Exception:
            logging.exception("Не удалось задать команды админа. Напишите боту /start и перезапустите его")
    await sync_menu_button(bot, force=True)
    await sync_bot_profile(bot)

    api_runner = await start_api()
    if STATE.get("api_error"):
        await alert_admin("api_port", STATE["api_error"])
    watcher = asyncio.create_task(payment_watcher(bot))
    backup_task = asyncio.create_task(backup_watcher(bot))
    menu_task = asyncio.create_task(menu_watcher(bot))
    health_task = asyncio.create_task(health_watcher(bot))
    dp.include_routers(common_router, admin_router, user_router)  # порядок важен: fallback в user обрабатывается последним
    try:
        await dp.start_polling(bot)
    finally:
        watcher.cancel()
        backup_task.cancel()
        menu_task.cancel()
        health_task.cancel()
        if api_runner is not None:
            await api_runner.cleanup()
        await close_http_session()
        close_db()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
