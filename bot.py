import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import secrets
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, BotCommandScopeChat, MenuButtonWebApp,
                           Message, ReplyKeyboardRemove, WebAppInfo)

from config import (ADMIN_ID, API_PORT, BOT_TOKEN, CRYPTOPAY_API, CRYPTOPAY_TOKEN, DATA_DIR, GITHUB_BRANCH, GITHUB_REPO,
                    GITHUB_TOKEN, PLATEGA_MERCHANT_ID, PLATEGA_METHODS, PLATEGA_SECRET, WEBAPP_URL)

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

def shop_keyboard() -> ReplyKeyboardRemove:
    # Кнопки клавиатуры больше нет: магазин открывается кнопкой Open (меню).
    # ReplyKeyboardRemove убирает старую кнопку у тех, у кого она ещё осталась.
    return ReplyKeyboardRemove()


def build_order(data: dict, catalog: dict) -> tuple[str, int]:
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

    text = "\n".join(lines + [f"\n<b>Итого: {total} {currency}</b>"])
    return text, total


# ---------- оплата: Platega и CryptoBot ----------

PLATEGA_ON = bool(PLATEGA_MERCHANT_ID and PLATEGA_SECRET)
CRYPTO_ON = bool(CRYPTOPAY_TOKEN)
PAYMENTS_ON = PLATEGA_ON or CRYPTO_ON
PAY_CURRENCY = "RUB"       # цены в products.json считаются рублями
ORDER_TTL = 24 * 3600      # неоплаченный заказ закрывается через сутки
PLATEGA_URL = "https://app.platega.io"
ORDERS_FILE = Path(DATA_DIR) / "orders.json"
STATE = {"username": ""}   # имя бота, нужно для ссылки возврата после оплаты
orders: dict[str, dict] = {}


def parse_methods(raw: str) -> list[tuple[int, str]]:
    result = []
    for part in raw.split(","):
        code, _, label = part.partition(":")
        if code.strip().isdigit():
            result.append((int(code), label.strip() or f"Способ {code.strip()}"))
    return result


METHODS = parse_methods(PLATEGA_METHODS) if PLATEGA_ON else []
METHOD_LABELS = {"crypto": "CryptoBot", **{f"pl{code}": label for code, label in METHODS}}


def load_orders() -> None:
    try:
        if ORDERS_FILE.exists():
            orders.update(json.loads(ORDERS_FILE.read_text(encoding="utf-8")))
    except Exception:
        logging.exception("Не удалось прочитать %s", ORDERS_FILE)
    old = time.time() - 30 * 86400
    for oid in [k for k, o in orders.items() if o["created"] < old and o["status"] != "pending"]:
        del orders[oid]


def save_orders() -> None:
    try:
        ORDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        ORDERS_FILE.write_text(json.dumps(orders, ensure_ascii=False), encoding="utf-8")
    except Exception:
        logging.exception("Не удалось сохранить заказы в %s: после перезапуска неоплаченные заказы потеряются", ORDERS_FILE)


async def http_json(method: str, url: str, **kwargs) -> dict:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.request(method, url, **kwargs) as resp:
            data = await resp.json(content_type=None)
            if resp.status >= 300:
                raise RuntimeError(f"{url}: {resp.status} {data}")
            return data


PLATEGA_HEADERS = {"X-MerchantId": PLATEGA_MERCHANT_ID, "X-Secret": PLATEGA_SECRET}
CRYPTO_HEADERS = {"Crypto-Pay-API-Token": CRYPTOPAY_TOKEN}


async def platega_create(order: dict, code: int, buyer) -> tuple[str, str]:
    back = f"https://t.me/{STATE['username']}"
    body = {
        "paymentMethod": code,
        "paymentDetails": {"amount": order["total"], "currency": PAY_CURRENCY},
        "description": f"Заказ №{order['id']}",
        "return": back, "failedUrl": back, "payload": order["id"],
        "metadata": {"userId": str(buyer.id), "userName": f"@{buyer.username}" if buyer.username else buyer.full_name,
                     "user_email": f"{buyer.id}@telegram.org"},
    }
    data = await http_json("POST", f"{PLATEGA_URL}/transaction/process", json=body, headers=PLATEGA_HEADERS)
    return data["transactionId"], data["redirect"]


async def platega_paid(tx_id: str) -> bool:
    data = await http_json("GET", f"{PLATEGA_URL}/transaction/{tx_id}", headers=PLATEGA_HEADERS)
    return data.get("status") == "CONFIRMED"


async def crypto_create(order: dict) -> tuple[int, str]:
    body = {"currency_type": "fiat", "fiat": PAY_CURRENCY, "amount": str(order["total"]),
            "description": f"Заказ №{order['id']}", "payload": order["id"], "expires_in": ORDER_TTL}
    data = await http_json("POST", f"{CRYPTOPAY_API}/createInvoice", json=body, headers=CRYPTO_HEADERS)
    invoice = data["result"]
    return invoice["invoice_id"], invoice["bot_invoice_url"]


async def crypto_paid(invoice_id: int) -> bool:
    data = await http_json("GET", f"{CRYPTOPAY_API}/getInvoices", params={"invoice_ids": str(invoice_id)},
                           headers=CRYPTO_HEADERS)
    result = data["result"]
    items = result["items"] if isinstance(result, dict) else result
    return bool(items) and items[0]["status"] == "paid"


async def create_payment(order: dict, method: str, buyer) -> str:
    """Ссылка на оплату. Свежий счёт того же способа переиспользуется, чтобы не плодить дубли."""
    ttl = ORDER_TTL if method == "crypto" else 600
    for p in reversed(order["pay"]):
        if p["m"] == method and time.time() - p["t"] < ttl:
            return p["url"]
    if method == "crypto":
        pid, url = await crypto_create(order)
    else:
        pid, url = await platega_create(order, int(method[2:]), buyer)
    order["pay"].append({"m": method, "id": pid, "url": url, "t": time.time()})
    save_orders()
    return url


async def order_paid_via(order: dict) -> str | None:
    for p in order["pay"]:
        try:
            if p["m"] == "crypto":
                paid = await crypto_paid(p["id"])
            elif time.time() - p["t"] < 1800:   # счёт Platega живёт 15 минут
                paid = await platega_paid(p["id"])
            else:
                continue
        except Exception:
            logging.exception("Не удалось проверить оплату заказа %s", order["id"])
            continue
        if paid:
            return p["m"]
    return None


async def mark_paid(bot: Bot, order: dict, method: str) -> None:
    order["status"], order["paid_via"] = "paid", method
    save_orders()
    via = METHOD_LABELS.get(method, method)
    try:
        await bot.send_message(ADMIN_ID, f"💰 <b>Заказ №{order['id']} оплачен</b> ({via})\n"
                                         f"Покупатель: {order['who']}\n\n{order['text']}")
    except Exception:
        logging.exception("Не удалось уведомить админа об оплате заказа %s", order["id"])
    try:
        await bot.send_message(order["user_id"], f"✅ Оплата заказа №{order['id']} получена! Мы скоро свяжемся с вами.")
    except Exception:
        logging.exception("Не удалось уведомить покупателя об оплате заказа %s", order["id"])


async def payment_watcher(bot: Bot) -> None:
    """Раз в 20 секунд проверяет неоплаченные заказы у Platega и CryptoBot."""
    while True:
        await asyncio.sleep(20)
        try:
            for order in list(orders.values()):
                if order["status"] != "pending":
                    continue
                if time.time() - order["created"] > ORDER_TTL:
                    order["status"] = "expired"
                    save_orders()
                    continue
                method = await order_paid_via(order)
                if method:
                    await mark_paid(bot, order, method)
        except Exception:
            logging.exception("Ошибка проверки оплат")


def pay_keyboard(order_id: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"💳 {label}", callback_data=f"pay:{order_id}:pl{code}")]
            for code, label in METHODS]
    if CRYPTO_ON:
        rows.append([InlineKeyboardButton(text="₿ Криптовалюта (CryptoBot)", callback_data=f"pay:{order_id}:crypto")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def place_order(message: Message, bot: Bot, data: dict) -> None:
    catalog, _ = await read_catalog()
    try:
        order, total = build_order(data, catalog)
    except (ValueError, KeyError, TypeError, OverflowError):
        logging.exception("Некорректный заказ")
        await message.answer("Не получилось прочитать заказ. Откройте магазин и попробуйте ещё раз.")
        return

    buyer = message.from_user
    who = f'<a href="tg://user?id={buyer.id}">{html.escape(buyer.full_name) or buyer.id}</a> (ID <code>{buyer.id}</code>)'
    if buyer.username:
        who += f" (@{buyer.username})"

    if not PAYMENTS_ON:  # оплата не настроена: заказ сразу уходит продавцу
        try:
            await bot.send_message(ADMIN_ID, f"🆕 <b>Новый заказ</b> от {who}\n\n{order}")
        except Exception:
            logging.exception("Заказ не доставлен администратору. Проверьте ADMIN_ID:\n%s", order)
            await message.answer("Не удалось передать заказ продавцу. Попробуйте позже.")
            return
        await message.answer(f"✅ Заказ принят! Мы скоро свяжемся с вами.\n\n{order}", reply_markup=shop_keyboard())
        return

    order_id = secrets.token_hex(3)
    orders[order_id] = {"id": order_id, "user_id": buyer.id, "who": who, "text": order, "total": total,
                        "status": "pending", "created": time.time(), "pay": []}
    save_orders()
    await message.answer(f"🧾 Заказ <b>№{order_id}</b> оформлен.\n\n{order}\n\nВыберите способ оплаты:",
                         reply_markup=pay_keyboard(order_id))


# ---------- API для мини-аппа: заказ и оплата внутри магазина ----------

ORIGIN = "{0.scheme}://{0.netloc}".format(urlsplit(WEBAPP_URL))
METHOD_LIST = [(f"pl{code}", label) for code, label in METHODS] + (
    [("crypto", "Криптовалюта (CryptoBot)")] if CRYPTO_ON else [])


def verify_init_data(init_data: str) -> dict | None:
    """Проверяет подпись Telegram (initData) и возвращает данные пользователя."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received = pairs.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received) or time.time() - int(pairs["auth_date"]) > 86400:
            return None
        return json.loads(pairs["user"])
    except Exception:
        return None


def json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


@web.middleware
async def cors(request: web.Request, handler):
    resp = web.Response(status=204) if request.method == "OPTIONS" else await handler(request)
    resp.headers.update({"Access-Control-Allow-Origin": ORIGIN, "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                         "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Max-Age": "600"})
    return resp


async def api_user(request: web.Request) -> tuple[dict | None, dict]:
    try:
        body = await request.json()
        return verify_init_data(str(body.get("initData", ""))), body
    except Exception:
        return None, {}


def own_order(body: dict, user: dict) -> dict | None:
    order = orders.get(str(body.get("id", "")))
    return order if order and order["user_id"] == user["id"] else None


async def api_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "payments": PAYMENTS_ON})


async def api_order(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    if not PAYMENTS_ON:
        return json_error("Оплата ещё не настроена.", 503)
    catalog, _ = await read_catalog()
    try:
        text, total = build_order(body, catalog)
    except (ValueError, KeyError, TypeError, OverflowError):
        return json_error("Не удалось прочитать корзину. Обновите магазин и попробуйте ещё раз.")
    name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")]))
    who = f'<a href="tg://user?id={user["id"]}">{html.escape(name) or user["id"]}</a> (ID <code>{user["id"]}</code>)'
    if user.get("username"):
        who += f" (@{user['username']})"
    order_id = secrets.token_hex(3)
    orders[order_id] = {"id": order_id, "user_id": user["id"], "who": who, "text": text, "total": total,
                        "status": "pending", "created": time.time(), "pay": []}
    save_orders()
    return web.json_response({"id": order_id, "total": total,
                              "methods": [{"key": k, "label": label} for k, label in METHOD_LIST]})


async def api_pay(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    order, method = own_order(body, user), str(body.get("method", ""))
    if not order or order["status"] != "pending" or method not in dict(METHOD_LIST):
        return json_error("Заказ не найден или уже закрыт.", 404)
    buyer = SimpleNamespace(id=user["id"], username=user.get("username"),
                            full_name=" ".join(filter(None, [user.get("first_name"), user.get("last_name")])))
    try:
        url = await create_payment(order, method, buyer)
    except Exception:
        logging.exception("Не удалось создать счёт для заказа %s (%s)", order["id"], method)
        return json_error("Не удалось создать счёт. Попробуйте другой способ или позже.", 502)
    return web.json_response({"url": url, "kind": "telegram" if method == "crypto" else "web"})


async def api_status(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    order = own_order(body, user)
    if not order:
        return json_error("Заказ не найден.", 404)
    return web.json_response({"status": order["status"]})


async def start_api() -> None:
    app = web.Application(middlewares=[cors], client_max_size=64 * 1024)
    app.add_routes([web.get("/api/health", api_health), web.post("/api/order", api_order),
                    web.post("/api/pay", api_pay), web.post("/api/status", api_status)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", API_PORT).start()
        logging.info("API мини-аппа слушает 127.0.0.1:%s", API_PORT)
    except OSError:
        logging.exception("Не удалось запустить API на порту %s (занят?). Оплата в мини-аппе работать не будет", API_PORT)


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
        "/orders — последние заказы и оплаты\n"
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


@admin.message(Command("orders"))
async def list_orders(message: Message) -> None:
    icons = {"paid": "✅", "pending": "⏳", "expired": "❌"}
    recent = sorted(orders.values(), key=lambda o: o["created"], reverse=True)[:10]
    lines = [f"{icons.get(o['status'], '•')} №{o['id']} · {o['total']} {PAY_CURRENCY} · "
             f"{time.strftime('%d.%m %H:%M', time.localtime(o['created']))}" for o in recent]
    await message.answer("\n".join(lines) or "Заказов с оплатой пока нет.")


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
async def start_link(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    args = command.args or ""
    if not args.startswith("o_"):
        await start(message, state)
        return
    try:
        items = [{"id": i, "qty": q} for i, q in (p.rsplit("-", 1) for p in args[2:].split("_"))]
    except ValueError:
        await message.answer("Не получилось прочитать корзину. Откройте магазин и попробуйте ещё раз.")
        return
    await place_order(message, bot, {"items": items})


@user.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    catalog, _ = await read_catalog()
    await message.answer(
        f"Добро пожаловать в «{html.escape(catalog['shop_name'])}»!\nНажмите кнопку Open рядом со строкой ввода, чтобы открыть каталог.",
        reply_markup=shop_keyboard(),
    )


@user.message(Command("shop"))
async def shop(message: Message) -> None:
    await message.answer("Каталог открывается кнопкой Open рядом со строкой ввода.", reply_markup=shop_keyboard())


@user.callback_query(F.data.startswith("pay:"))
async def pay_button(call: CallbackQuery) -> None:
    _, order_id, method = call.data.split(":", 2)
    order = orders.get(order_id)
    if not order or order["user_id"] != call.from_user.id or order["status"] != "pending":
        await call.answer("Заказ уже оплачен, закрыт или не найден.", show_alert=True)
        return
    if method not in dict(METHOD_LIST):
        await call.answer("Этот способ оплаты недоступен.", show_alert=True)
        return
    try:
        url = await create_payment(order, method, call.from_user)
    except Exception:
        logging.exception("Не удалось создать счёт для заказа %s (%s)", order_id, method)
        await call.answer("Не удалось создать счёт. Попробуйте другой способ или позже.", show_alert=True)
        return
    await call.answer()
    await call.message.answer(
        f"Оплата заказа №{order_id}, {METHOD_LABELS[method]}.\nПосле оплаты бот сам пришлёт подтверждение (до минуты).",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Перейти к оплате", url=url)]]),
    )


@user.message(F.web_app_data)
async def new_order(message: Message, bot: Bot) -> None:
    try:
        data = json.loads(message.web_app_data.data)
    except ValueError:
        data = {}
    await place_order(message, bot, data)


@user.message()
async def fallback(message: Message) -> None:
    await message.answer("Каталог открывается кнопкой Open рядом со строкой ввода.", reply_markup=shop_keyboard())


# ---------- запуск ----------

async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Впишите его в /etc/shopbot.env (см. README)")
    if not WEBAPP_URL.startswith("https://"):
        raise SystemExit("WEBAPP_URL должен начинаться с https:// (см. /etc/shopbot.env)")
    if not GITHUB_TOKEN:
        logging.warning("GITHUB_TOKEN не задан: команды /add, /price, /delete работать не будут")
    if not PAYMENTS_ON:
        logging.warning("Оплата не настроена: заказы сразу уходят админу без оплаты")

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    STATE["username"] = (await bot.get_me()).username
    buyer_commands = [BotCommand(command="start", description="Запустить бота"),
                      BotCommand(command="shop", description="Открыть магазин")]
    admin_commands = buyer_commands + [
        BotCommand(command="admin", description="Админ-панель"),
        BotCommand(command="products", description="Список товаров"),
        BotCommand(command="orders", description="Заказы и оплаты"),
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

    load_orders()
    await start_api()
    watcher = asyncio.create_task(payment_watcher(bot))  # noqa: F841 (держим ссылку на задачу)
    dp.include_routers(common, admin, user)  # порядок важен: fallback в user обрабатывается последним
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
