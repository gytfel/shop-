import asyncio
import base64
import html
import json
import logging
import secrets
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, BotCommandScopeChat, KeyboardButton, MenuButtonWebApp,
                           Message, ReplyKeyboardMarkup, WebAppInfo)

from config import ADMIN_ID, BOT_TOKEN, GITHUB_BRANCH, GITHUB_REPO, GITHUB_TOKEN, WEBAPP_URL

CATALOG_FILE = Path(__file__).with_name("products.json")
dp = Dispatcher()
common, admin, user = Router(), Router(), Router()
admin.message.filter(F.from_user.id == ADMIN_ID)  # админские команды видит только ADMIN_ID


# ---------- каталог: главный экземпляр лежит в GitHub ----------

async def gh(method: str, path: str, **kwargs) -> dict:
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.request(method, url, **kwargs) as resp:
            data = await resp.json()
            if resp.status >= 300:
                raise RuntimeError(data.get("message", f"GitHub вернул {resp.status}"))
            return data


async def read_catalog() -> tuple[dict, str | None]:
    """Каталог и sha файла. Без GITHUB_TOKEN или при ошибке читаем локальный products.json."""
    if GITHUB_TOKEN:
        try:
            data = await gh("GET", "products.json", params={"ref": GITHUB_BRANCH})
            return json.loads(base64.b64decode(data["content"])), data["sha"]
        except Exception:
            logging.exception("Не удалось прочитать products.json с GitHub")
    return json.loads(CATALOG_FILE.read_text(encoding="utf-8")), None


async def put_file(path: str, content: bytes, message: str, sha: str | None = None) -> None:
    body = {"message": message, "content": base64.b64encode(content).decode(), "branch": GITHUB_BRANCH}
    if sha:
        body["sha"] = sha
    await gh("PUT", path, json=body)


async def save_catalog(catalog: dict, sha: str | None, message: str) -> None:
    if not sha:
        raise RuntimeError("нет доступа к GitHub, проверьте GITHUB_TOKEN и GITHUB_REPO")
    text = json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
    await put_file("products.json", text.encode(), message, sha)


# ---------- заказы ----------

def shop_keyboard() -> ReplyKeyboardMarkup:
    # Важно: это должна быть именно кнопка клавиатуры, иначе tg.sendData не сработает.
    button = KeyboardButton(text="🛍 Открыть магазин", web_app=WebAppInfo(url=WEBAPP_URL))
    return ReplyKeyboardMarkup(keyboard=[[button]], resize_keyboard=True)


def build_order(data: dict, catalog: dict) -> str:
    """Проверяет заказ и собирает текст. Цены берутся только из каталога."""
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


async def place_order(message: Message, bot: Bot, data: dict) -> None:
    catalog, _ = await read_catalog()
    try:
        order = build_order(data, catalog)
    except (ValueError, KeyError, TypeError, OverflowError):
        logging.exception("Некорректный заказ")
        await message.answer("Не получилось прочитать заказ. Откройте магазин и попробуйте ещё раз.")
        return

    buyer = message.from_user
    who = f'<a href="tg://user?id={buyer.id}">{html.escape(buyer.full_name)}</a>'
    if buyer.username:
        who += f" (@{buyer.username})"

    try:
        await bot.send_message(ADMIN_ID, f"🆕 <b>Новый заказ</b> от {who}\n\n{order}")
    except Exception:
        logging.exception("Заказ не доставлен администратору. Проверьте ADMIN_ID:\n%s", order)
        await message.answer("Не удалось передать заказ продавцу. Попробуйте позже.")
        return

    await message.answer(f"✅ Заказ принят! Мы скоро свяжемся с вами.\n\n{order}", reply_markup=shop_keyboard())


class Checkout(StatesGroup):
    contact = State()


# ---------- общие команды ----------

@common.message(Command("id"))
async def show_id(message: Message) -> None:
    await message.answer(f"Ваш ID: <code>{message.from_user.id}</code>")


@common.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")


# ---------- админ: /add, /price, /delete, /products ----------

class Add(StatesGroup):
    name = State()
    price = State()
    category = State()
    description = State()
    picture = State()


@admin.message(Command("admin"))
async def admin_help(message: Message) -> None:
    await message.answer(
        "<b>Админ-панель</b>\n"
        "/products — список товаров и их id\n"
        "/add — добавить товар\n"
        "/price <code>id цена</code> — изменить цену\n"
        "/edit <code>id поле значение</code> — изменить товар (поля: название, описание, подробно, категория, эмодзи, цена)\n"
        "/delete <code>id</code> — удалить товар\n"
        "/cancel — отменить текущее действие"
    )


@admin.message(Command("products"))
async def list_products(message: Message) -> None:
    catalog, _ = await read_catalog()
    lines = [f"<code>{p['id']}</code> · {html.escape(p['name'])} · {p['price']} {catalog['currency']}"
             for p in catalog["products"]]
    await message.answer("\n".join(lines) or "Товаров нет. Добавьте: /add")


@admin.message(Command("price"))
async def set_price(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /price id цена\nНапример: /price tshirt 1500")
        return
    catalog, sha = await read_catalog()
    product = next((p for p in catalog["products"] if p["id"] == parts[0]), None)
    if not product:
        await message.answer("Нет товара с таким id. Список: /products")
        return
    product["price"] = int(parts[1])
    try:
        await save_catalog(catalog, sha, f"Цена: {product['name']} → {product['price']}")
    except Exception as e:
        await message.answer(f"Не сохранилось: {html.escape(str(e))}")
        return
    await message.answer(f"✅ {html.escape(product['name'])}: {product['price']} {catalog['currency']}")


@admin.message(Command("delete"))
async def delete_product(message: Message, command: CommandObject) -> None:
    pid = (command.args or "").strip()
    catalog, sha = await read_catalog()
    product = next((p for p in catalog["products"] if p["id"] == pid), None)
    if not product:
        await message.answer("Формат: /delete id\nСписок id: /products")
        return
    catalog["products"].remove(product)
    try:
        await save_catalog(catalog, sha, f"Удалён товар: {product['name']}")
    except Exception as e:
        await message.answer(f"Не сохранилось: {html.escape(str(e))}")
        return
    await message.answer(f"🗑 Удалено: {html.escape(product['name'])}")


EDIT_FIELDS = {"название": ("name", 60), "описание": ("description", 120),
               "категория": ("category", 30), "эмодзи": ("emoji", 8), "цена": ("price", 0), "подробно": ("details", 600)}


@admin.message(Command("edit"))
async def edit_product(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split(maxsplit=2)
    if len(parts) != 3 or parts[1].lower() not in EDIT_FIELDS:
        await message.answer("Формат: /edit id поле значение\n"
                             "Поля: название, описание, подробно, категория, эмодзи, цена\n"
                             "Например: /edit tshirt название Футболка Premium")
        return
    pid, field, value = parts
    key, limit = EDIT_FIELDS[field.lower()]
    value = value.strip()
    catalog, sha = await read_catalog()
    product = next((p for p in catalog["products"] if p["id"] == pid), None)
    if not product:
        await message.answer("Нет товара с таким id. Список: /products")
        return
    if key == "price":
        if not value.isdigit():
            await message.answer("Цена должна быть целым числом, например 1500")
            return
        product[key] = int(value)
    else:
        product[key] = value[:limit]
    try:
        await save_catalog(catalog, sha, f"Изменён товар: {product['name']} ({field})")
    except Exception as e:
        await message.answer(f"Не сохранилось: {html.escape(str(e))}")
        return
    await message.answer(f"✅ Сохранено: {html.escape(product['name'])}, {field} → {html.escape(str(product[key]))}")


@admin.message(Command("add"))
async def add_start(message: Message, state: FSMContext) -> None:
    await state.set_state(Add.name)
    await message.answer("Название товара? (отмена: /cancel)")


@admin.message(Add.name, F.text)
async def add_name(message: Message, state: FSMContext) -> None:
    await state.update_data(name=message.text.strip()[:60])
    await state.set_state(Add.price)
    await message.answer("Цена целым числом, например 1500")


@admin.message(Add.price, F.text)
async def add_price(message: Message, state: FSMContext) -> None:
    if not message.text.strip().isdigit():
        await message.answer("Нужно целое число, например 1500")
        return
    await state.update_data(price=int(message.text))
    await state.set_state(Add.category)
    catalog, _ = await read_catalog()
    categories = ", ".join(sorted({p["category"] for p in catalog["products"]}))
    await message.answer(f"Категория? Уже есть: {html.escape(categories)}. Можно написать новую.")


@admin.message(Add.category, F.text)
async def add_category(message: Message, state: FSMContext) -> None:
    await state.update_data(category=message.text.strip()[:30])
    await state.set_state(Add.description)
    await message.answer("Короткое описание, например «Хлопок, унисекс»")


@admin.message(Add.description, F.text)
async def add_description(message: Message, state: FSMContext) -> None:
    await state.update_data(description=message.text.strip()[:120])
    await state.set_state(Add.picture)
    await message.answer("Пришлите фото товара или эмодзи (например 👕). Без картинки: /skip")


@admin.message(Add.picture, Command("skip"))
@admin.message(Add.picture, F.photo | F.text)
async def add_finish(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    pid = secrets.token_hex(3)  # буквы и цифры: id попадает в ссылку заказа
    image, emoji = "", "🛍"
    try:
        if message.photo:
            file = await bot.get_file(message.photo[-1].file_id)
            buffer = await bot.download_file(file.file_path)
            await put_file(f"images/{pid}.jpg", buffer.read(), f"Фото: {data['name']}")
            image = f"images/{pid}.jpg"
        elif message.text and not message.text.startswith("/"):
            emoji = message.text.strip()[:8]
        catalog, sha = await read_catalog()
        catalog["products"].append({
            "id": pid, "name": data["name"], "description": data["description"],
            "price": data["price"], "category": data["category"], "emoji": emoji, "image": image,
        })
        await save_catalog(catalog, sha, f"Новый товар: {data['name']}")
    except Exception as e:
        logging.exception("Не удалось добавить товар")
        await message.answer(f"Не сохранилось: {html.escape(str(e))}\nПришлите фото или эмодзи ещё раз, либо /cancel")
        return
    await state.clear()
    await message.answer(f"✅ Добавлено: {html.escape(data['name'])}, {data['price']} {catalog['currency']}.\n"
                         "В магазине появится через 1–2 минуты.")


# ---------- покупатель ----------

@user.message(CommandStart(deep_link=True))
async def start_link(message: Message, command: CommandObject, state: FSMContext) -> None:
    args = command.args or ""
    if not args.startswith("o_"):
        await start(message, state)
        return
    try:
        items = [{"id": i, "qty": q} for i, q in (p.rsplit("-", 1) for p in args[2:].split("_"))]
        catalog, _ = await read_catalog()
        order = build_order({"items": items}, catalog).split("\n\nИмя")[0]
    except (ValueError, KeyError, TypeError, OverflowError):
        await message.answer("Не получилось прочитать корзину. Откройте магазин и попробуйте ещё раз.",
                             reply_markup=shop_keyboard())
        return
    await state.set_state(Checkout.contact)
    await state.update_data(items=items)
    await message.answer(f"Ваш заказ:\n\n{order}\n\n"
                         "Напишите одним сообщением имя, телефон и адрес доставки. Отмена: /cancel")


@user.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    catalog, _ = await read_catalog()
    await message.answer(
        f"Добро пожаловать в «{html.escape(catalog['shop_name'])}»!\nНажмите кнопку ниже, чтобы открыть каталог.",
        reply_markup=shop_keyboard(),
    )


@user.message(Command("shop"))
async def shop(message: Message) -> None:
    await message.answer("Каталог открывается кнопкой ниже 👇", reply_markup=shop_keyboard())


@user.message(Checkout.contact, F.text)
async def checkout_contact(message: Message, state: FSMContext, bot: Bot) -> None:
    items = (await state.get_data())["items"]
    await state.clear()
    await place_order(message, bot, {"items": items, "name": message.from_user.full_name, "comment": message.text})


@user.message(F.web_app_data)
async def new_order(message: Message, bot: Bot) -> None:
    try:
        data = json.loads(message.web_app_data.data)
    except ValueError:
        data = {}
    await place_order(message, bot, data)


@user.message()
async def fallback(message: Message) -> None:
    await message.answer("Каталог открывается кнопкой ниже 👇", reply_markup=shop_keyboard())


# ---------- запуск ----------

async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Впишите его в /etc/shopbot.env (см. README)")
    if not WEBAPP_URL.startswith("https://"):
        raise SystemExit("WEBAPP_URL должен начинаться с https:// (см. /etc/shopbot.env)")
    if not GITHUB_TOKEN:
        logging.warning("GITHUB_TOKEN не задан: команды /add, /price, /delete работать не будут")

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    buyer_commands = [BotCommand(command="start", description="Запустить бота"),
                      BotCommand(command="shop", description="Открыть магазин")]
    admin_commands = buyer_commands + [
        BotCommand(command="admin", description="Админ-панель"),
        BotCommand(command="products", description="Список товаров"),
        BotCommand(command="add", description="Добавить товар"),
        BotCommand(command="price", description="Изменить цену"),
        BotCommand(command="edit", description="Изменить товар"),
        BotCommand(command="delete", description="Удалить товар"),
    ]
    await bot.set_my_commands(buyer_commands)
    if ADMIN_ID:
        try:
            await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID))
        except Exception:
            logging.exception("Не удалось задать команды админа. Напишите боту /start и перезапустите его")
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Open", web_app=WebAppInfo(url=WEBAPP_URL)))

    dp.include_routers(common, admin, user)  # порядок важен: fallback в user обрабатывается последним
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
