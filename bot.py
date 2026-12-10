import asyncio
import html
import json
import logging
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, WebAppInfo

from config import ADMIN_ID, BOT_TOKEN, WEBAPP_URL

CATALOG_FILE = Path(__file__).with_name("products.json")
dp = Dispatcher()


def load_catalog() -> dict:
    return json.loads(CATALOG_FILE.read_text(encoding="utf-8"))


def shop_keyboard() -> ReplyKeyboardMarkup:
    # Важно: это должна быть именно кнопка клавиатуры,
    # иначе мини-апп не сможет отправить заказ боту.
    button = KeyboardButton(text="🛍 Открыть магазин", web_app=WebAppInfo(url=WEBAPP_URL))
    return ReplyKeyboardMarkup(keyboard=[[button]], resize_keyboard=True)


def build_order(raw: str, catalog: dict) -> str:
    """Проверяет заказ из мини-аппа и собирает текст. Цены берутся только из products.json."""
    data = json.loads(raw)
    products = {p["id"]: p for p in catalog["products"]}
    currency = catalog["currency"]
    lines, total = [], 0

    for item in data["items"]:
        product = products[item["id"]]
        qty = int(item["qty"])
        if not 1 <= qty <= 99:
            raise ValueError("недопустимое количество")
        cost = product["price"] * qty
        total += cost
        lines.append(f"• {html.escape(product['name'])} × {qty} = {cost} {currency}")

    if not lines:
        raise ValueError("пустой заказ")

    def field(key: str, limit: int) -> str:
        return html.escape(str(data.get(key, "")).strip()[:limit]) or "—"

    return "\n".join(lines + [
        f"\n<b>Итого: {total} {currency}</b>",
        f"\nИмя: {field('name', 60)}",
        f"Телефон: {field('phone', 25)}",
        f"Комментарий: {field('comment', 300)}",
    ])


@dp.message(CommandStart())
async def start(message: Message) -> None:
    name = html.escape(load_catalog()["shop_name"])
    await message.answer(
        f"Добро пожаловать в «{name}»!\nНажмите кнопку ниже, чтобы открыть каталог.",
        reply_markup=shop_keyboard(),
    )


@dp.message(Command("id"))
async def show_id(message: Message) -> None:
    await message.answer(f"Ваш ID: <code>{message.from_user.id}</code>")


@dp.message(F.web_app_data)
async def new_order(message: Message, bot: Bot) -> None:
    try:
        order = build_order(message.web_app_data.data, load_catalog())
    except (ValueError, KeyError, TypeError, OverflowError):
        logging.exception("Некорректный заказ")
        await message.answer("Не получилось прочитать заказ. Откройте магазин и попробуйте ещё раз.")
        return

    user = message.from_user
    who = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'
    if user.username:
        who += f" (@{user.username})"

    try:
        await bot.send_message(ADMIN_ID, f"🆕 <b>Новый заказ</b> от {who}\n\n{order}")
    except Exception:
        logging.exception("Заказ не доставлен администратору. Проверьте ADMIN_ID:\n%s", order)
        await message.answer("Не удалось передать заказ продавцу. Попробуйте позже.")
        return

    await message.answer(f"✅ Заказ принят! Мы скоро свяжемся с вами.\n\n{order}")


@dp.message()
async def fallback(message: Message) -> None:
    await message.answer("Каталог открывается кнопкой ниже 👇", reply_markup=shop_keyboard())


async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Впишите его в /etc/shopbot.env (см. README)")
    if not WEBAPP_URL.startswith("https://"):
        raise SystemExit("WEBAPP_URL должен начинаться с https:// (см. /etc/shopbot.env)")
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
