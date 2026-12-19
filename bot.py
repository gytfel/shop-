import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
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
from aiogram.types import (LabeledPrice, PreCheckoutQuery, BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, BotCommandScopeChat, MenuButtonWebApp,
                           Message, ReplyKeyboardRemove, WebAppInfo)

from config import (ADMIN_ID, API_PORT, BOT_TOKEN, CRYPTOPAY_API, CRYPTOPAY_TOKEN, DATA_DIR, GITHUB_BRANCH, GITHUB_REPO,
                    GITHUB_TOKEN, PLATEGA_MERCHANT_ID, PLATEGA_METHODS, PLATEGA_SECRET, STARS_ON, STARS_RUB_RATE, WEBAPP_URL, WEBHOOK_SECRET)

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


class OutOfStock(Exception):
    pass


def build_order(data: dict, catalog: dict) -> tuple[str, int, list]:
    """Проверяет заказ и собирает текст. Цены берутся только из каталога."""
    products = {p["id"]: p for p in catalog["products"]}
    currency = catalog["currency"]
    lines, total, items, asked = [], 0, [], {}

    for item in data["items"]:
        product = products[item["id"]]
        qty = int(item["qty"])
        if not 1 <= qty <= 99:
            raise ValueError("недопустимое количество")
        asked[item["id"]] = asked.get(item["id"], 0) + qty
        stock = stock_of(item["id"])
        if stock is not None and asked[item["id"]] > stock:
            raise OutOfStock(product["name"])
        cost = product["price"] * qty
        total += cost
        items.append({"id": item["id"], "name": product["name"], "qty": qty, "cost": cost,
                      "stars": int(product.get("stars") or 0) * qty})
        lines.append(f"• {html.escape(product['name'])} × {qty} = {cost} {currency}")

    if not lines:
        raise ValueError("пустой заказ")

    text = "\n".join(lines + [f"\n<b>Итого: {total} {currency}</b>"])
    return text, total, items


# ---------- оплата: Platega, CryptoBot и Telegram Stars ----------

PLATEGA_ON = bool(PLATEGA_MERCHANT_ID and PLATEGA_SECRET)
CRYPTO_ON = bool(CRYPTOPAY_TOKEN)
WEBHOOK_ON = bool(WEBHOOK_SECRET)
PAY_CURRENCY = "RUB"       # цены в products.json считаются рублями
PAY_SIGN = "₽"             # как показываем сумму людям
ORDER_TTL = 24 * 3600      # неоплаченный заказ закрывается через сутки
PLATEGA_URL = "https://app.platega.io"
ORDERS_FILE = Path(DATA_DIR) / "orders.json"
SETTINGS_FILE = Path(DATA_DIR) / "settings.json"
STATE = {"username": ""}   # имя бота, нужно для ссылки возврата после оплаты
orders: dict[str, dict] = {}
settings: dict = {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_settings() -> None:
    try:
        if SETTINGS_FILE.exists():
            settings.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except Exception:
        logging.exception("Не удалось прочитать %s", SETTINGS_FILE)


def save_settings() -> None:
    try:
        write_json(SETTINGS_FILE, settings)
    except Exception:
        logging.exception("Не удалось сохранить настройки в %s", SETTINGS_FILE)


def stars_enabled() -> bool:
    return bool(settings.get("stars_on", STARS_ON))


def current_stars_rate() -> float:
    return max(0.01, float(settings.get("stars_rate", STARS_RUB_RATE)))


def parse_methods(raw: str) -> list[tuple[int, str]]:
    result = []
    for part in raw.split(","):
        code, _, label = part.partition(":")
        if code.strip().isdigit():
            result.append((int(code), label.strip() or f"Способ {code.strip()}"))
    return result


METHODS = parse_methods(PLATEGA_METHODS) if PLATEGA_ON else []
METHOD_LABELS = {"crypto": "CryptoBot", "stars": "Telegram Stars", **{f"pl{code}": label for code, label in METHODS}}


def stars_total(items: list) -> int:
    """Цена заказа в Stars: явное поле stars (если задано) или автоматический пересчёт из рублей."""
    if not stars_enabled() or not items:
        return 0
    fixed = sum(i["stars"] for i in items if i.get("stars", 0) > 0)
    unpriced_rub = sum(i["cost"] for i in items if not i.get("stars", 0))
    if unpriced_rub > 0:
        fixed += max(1, math.ceil(unpriced_rub / current_stars_rate()))
    return fixed


def methods_for(order: dict) -> list[tuple[str, str]]:
    methods = [(f"pl{code}", label) for code, label in METHODS]
    if CRYPTO_ON:
        methods.append(("crypto", "Криптовалюта (CryptoBot)"))
    if order.get("stars"):
        methods.append(("stars", f"⭐ Telegram Stars ({order['stars']})"))
    return methods


def load_orders() -> None:
    try:
        if ORDERS_FILE.exists():
            orders.update(json.loads(ORDERS_FILE.read_text(encoding="utf-8")))
    except Exception:
        logging.exception("Не удалось прочитать %s", ORDERS_FILE)
    old = time.time() - 30 * 86400
    for oid in [k for k, o in orders.items() if o["created"] < old and o["status"] == "expired"]:
        del orders[oid]


def save_orders() -> None:
    try:
        write_json(ORDERS_FILE, orders)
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


# ---------- выдача товаров ----------
# Тексты, ключи и файлы лежат только на сервере (DATA_DIR/delivery.json), в публичный репозиторий они не попадают.

DELIVERY_FILE = Path(DATA_DIR) / "delivery.json"
delivery: dict[str, dict] = {}


def load_delivery() -> None:
    try:
        if DELIVERY_FILE.exists():
            delivery.update(json.loads(DELIVERY_FILE.read_text(encoding="utf-8")))
    except Exception:
        logging.exception("Не удалось прочитать %s", DELIVERY_FILE)


def save_delivery() -> None:
    try:
        write_json(DELIVERY_FILE, delivery)
    except Exception:
        logging.exception("Не удалось сохранить выдачу в %s", DELIVERY_FILE)


def stock_of(pid: str) -> int | None:
    """Сколько ключей осталось. None, если товар не на ключах (количество не ограничено)."""
    keys = delivery.get(pid, {}).get("keys")
    return None if keys is None else len(keys)


def take_delivery(order: dict) -> tuple[list[dict], list[str]]:
    """Собирает выдачу по заказу и забирает ключи со склада. Возвращает (что отправить, что выдать вручную)."""
    parts, manual = [], []
    for item in order.get("items", []):
        cfg = delivery.get(item["id"]) or {}
        if not (cfg.get("text") or cfg.get("files") or cfg.get("keys") is not None):
            manual.append(item["name"])
            continue
        body = [html.escape(cfg["text"])] if cfg.get("text") else []
        if cfg.get("keys") is not None:
            got = [cfg["keys"].pop(0) for _ in range(min(item["qty"], len(cfg["keys"])))]
            body += [f"🔑 <code>{html.escape(k)}</code>" for k in got]
            if len(got) < item["qty"]:
                manual.append(f"{item['name']}: не хватило ключей ({item['qty'] - len(got)})")
        files = cfg.get("files", [])
        if body or files:
            head = f"📦 <b>{html.escape(item['name'])}</b>"
            parts.append({"t": "text", "v": head + ("\n\n" + "\n".join(body) if body else "")})
            parts += [{"t": "file", "v": f, "cap": item["name"]} for f in files]
    return parts, manual


async def send_parts(bot: Bot, chat_id: int, parts: list[dict]) -> None:
    for part in parts:
        try:
            if part["t"] == "file":
                await bot.send_document(chat_id, part["v"], caption=html.escape(part.get("cap", "")))
            else:
                await bot.send_message(chat_id, part["v"])
        except Exception:
            logging.exception("Не удалось отправить выдачу в чат %s", chat_id)


async def mark_paid(bot: Bot, order: dict, method: str) -> None:
    order["status"], order["paid_via"], order["paid_at"] = "paid", method, time.time()
    parts, manual = take_delivery(order)
    order["delivered"] = parts
    save_orders()
    save_delivery()
    via = METHOD_LABELS.get(method, method)
    if method == "stars" and order.get("stars"):
        via = f"{via} · {order['stars']} ⭐"
    notes = ""
    if manual:
        notes += f"\n\n⚠️ <b>Выдайте вручную:</b> {html.escape('; '.join(manual))}"
    empty = [i["name"] for i in order.get("items", []) if stock_of(i["id"]) == 0]
    if empty:
        notes += f"\n\n⚠️ Ключи закончились: {html.escape(', '.join(dict.fromkeys(empty)))}"
    try:
        await bot.send_message(ADMIN_ID, f"💰 <b>Заказ №{order['id']} оплачен</b> ({via})\n"
                                         f"Покупатель: {order['who']}\n\n{order['text']}{notes}")
    except Exception:
        logging.exception("Не удалось уведомить админа об оплате заказа %s", order["id"])
    text = f"✅ Оплата заказа №{order['id']} получена!" + (" Ваши товары ниже 👇" if parts else " Мы скоро свяжемся с вами.")
    if parts and manual:
        text += "\nЧасть товаров продавец выдаст вручную."
    try:
        await bot.send_message(order["user_id"], text)
    except Exception:
        logging.exception("Не удалось уведомить покупателя об оплате заказа %s", order["id"])
    await send_parts(bot, order["user_id"], parts)


def stats_text(now: float | None = None) -> str:
    now = now or time.time()
    paid = [o for o in orders.values() if o["status"] == "paid"]
    when = lambda o: o.get("paid_at", o["created"])
    lines = ["📊 <b>Статистика</b>"]
    for label, secs in (("24 часа", 86400), ("7 дней", 7 * 86400), ("30 дней", 30 * 86400), ("всё время", None)):
        chosen = [o for o in paid if secs is None or now - when(o) <= secs]
        rub = sum(o["total"] for o in chosen if o.get("paid_via") != "stars")
        stars = sum(o.get("stars", 0) for o in chosen if o.get("paid_via") == "stars")
        sums = [s for s in (f"{rub} {PAY_SIGN}" if rub or not stars else "", f"{stars} ⭐" if stars else "") if s]
        lines.append(f"{label}: {len(chosen)} зак. · {' + '.join(sums)}")
    top: dict[str, list[int]] = {}
    for o in paid:
        if now - when(o) <= 30 * 86400:
            for it in o.get("items", []):
                row = top.setdefault(it["name"], [0, 0])
                row[0] += it["qty"]
                row[1] += it["cost"]
    ranked = sorted(top.items(), key=lambda kv: kv[1][1], reverse=True)[:5]
    if ranked:
        lines.append("\n<b>Топ товаров за 30 дней</b>")
        lines += [f"{n}. {html.escape(name)} · {qty} шт. · {cost} {PAY_SIGN}" for n, (name, (qty, cost)) in enumerate(ranked, 1)]
    lines.append(f"\n⏳ Ждут оплаты: {sum(1 for o in orders.values() if o['status'] == 'pending')}")
    return "\n".join(lines)


ORDER_LOCKS: dict[str, asyncio.Lock] = {}
HOOK_DELAYS = (0, 4)   # по сигналу проверяем сразу и ещё раз через 4 с: платёжка может обновить статус с задержкой
BACKGROUND: set = set()


def order_lock(order_id: str) -> asyncio.Lock:
    return ORDER_LOCKS.setdefault(order_id, asyncio.Lock())


async def check_pending(bot: Bot) -> None:
    """Проверяет все неоплаченные заказы. Замок на заказ не даёт двум проверкам выдать один заказ дважды."""
    for order in list(orders.values()):
        if order["status"] != "pending":
            continue
        async with order_lock(order["id"]):
            if order["status"] != "pending":
                continue
            if time.time() - order["created"] > ORDER_TTL:
                order["status"] = "expired"
                save_orders()
                continue
            if not order.get("pay"):
                continue
            method = await order_paid_via(order)
            if method and order["status"] == "pending":
                await mark_paid(bot, order, method)


async def check_now() -> None:
    """Запускается по сигналу от платёжки. Если проверка уже идёт, просит её повториться."""
    if STATE.get("hook_busy"):
        STATE["hook_again"] = True
        return
    STATE["hook_busy"] = True
    try:
        while True:
            STATE["hook_again"] = False
            for delay in HOOK_DELAYS:
                await asyncio.sleep(delay)
                await check_pending(STATE["bot"])
            if not STATE["hook_again"]:
                break
    except Exception:
        logging.exception("Ошибка проверки оплаты по сигналу")
    finally:
        STATE["hook_busy"] = False


async def payment_watcher(bot: Bot) -> None:
    """Запасная проверка: вебхуки могут не дойти. С вебхуками хватает раза в минуту."""
    while True:
        await asyncio.sleep(60 if WEBHOOK_ON else 20)
        try:
            await check_pending(bot)
        except Exception:
            logging.exception("Ошибка проверки оплат")


def stars_prices(order: dict) -> list[LabeledPrice]:
    return [LabeledPrice(label=f"Заказ №{order['id']}", amount=order["stars"])]


def stars_text(order: dict) -> str:
    return ", ".join(f"{i['name']} × {i['qty']}" for i in order.get("items", []))[:250] or "Цифровой товар"


async def stars_link(bot: Bot, order: dict) -> str:
    """Ссылка на счёт в Stars для мини-аппа (tg.openInvoice)."""
    return await bot.create_invoice_link(title=f"Заказ №{order['id']}", description=stars_text(order), payload=order["id"],
                                         provider_token="", currency="XTR", prices=stars_prices(order))


async def send_stars_invoice(bot: Bot, chat_id: int, order: dict) -> None:
    """Счёт в Stars сообщением в чате."""
    await bot.send_invoice(chat_id, title=f"Заказ №{order['id']}", description=stars_text(order), payload=order["id"],
                           provider_token="", currency="XTR", prices=stars_prices(order))


def pay_keyboard(order: dict) -> InlineKeyboardMarkup:
    icons = {"crypto": "₿ ", "stars": ""}
    rows = [[InlineKeyboardButton(text=icons.get(key, "💳 ") + label, callback_data=f"pay:{order['id']}:{key}")]
            for key, label in methods_for(order)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def place_order(message: Message, bot: Bot, data: dict) -> None:
    catalog, _ = await read_catalog()
    try:
        order, total, items = build_order(data, catalog)
    except OutOfStock as e:
        await message.answer(f"К сожалению, «{html.escape(str(e))}» закончился или осталось меньше, чем в вашей корзине.")
        return
    except (ValueError, KeyError, TypeError, OverflowError):
        logging.exception("Некорректный заказ")
        await message.answer("Не получилось прочитать заказ. Откройте магазин и попробуйте ещё раз.")
        return

    buyer = message.from_user
    who = f'<a href="tg://user?id={buyer.id}">{html.escape(buyer.full_name) or buyer.id}</a> (ID <code>{buyer.id}</code>)'
    if buyer.username:
        who += f" (@{buyer.username})"

    if not methods_for({"stars": stars_total(items)}):  # способов оплаты нет: заказ сразу уходит продавцу
        try:
            await bot.send_message(ADMIN_ID, f"🆕 <b>Новый заказ</b> от {who}\n\n{order}")
        except Exception:
            logging.exception("Заказ не доставлен администратору. Проверьте ADMIN_ID:\n%s", order)
            await message.answer("Не удалось передать заказ продавцу. Попробуйте позже.")
            return
        await message.answer(f"✅ Заказ принят! Мы скоро свяжемся с вами.\n\n{order}", reply_markup=shop_keyboard())
        return

    order_id = secrets.token_hex(3)
    while order_id in orders:
        order_id = secrets.token_hex(3)
    orders[order_id] = {"id": order_id, "user_id": buyer.id, "who": who, "text": order, "total": total, "items": items, "stars": stars_total(items),
                        "status": "pending", "created": time.time(), "pay": []}
    save_orders()
    await message.answer(f"🧾 Заказ <b>№{order_id}</b> оформлен.\n\n{order}\n\nВыберите способ оплаты:",
                         reply_markup=pay_keyboard(orders[order_id]))


# ---------- API для мини-аппа: заказ и оплата внутри магазина ----------

ORIGIN = "{0.scheme}://{0.netloc}".format(urlsplit(WEBAPP_URL))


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
    return web.json_response({"ok": True, "payments": PLATEGA_ON or CRYPTO_ON or stars_enabled(),
                              "stars": stars_enabled(), "platega": PLATEGA_ON, "crypto": CRYPTO_ON})


async def api_order(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    catalog, _ = await read_catalog()
    try:
        text, total, items = build_order(body, catalog)
    except OutOfStock as e:
        return json_error(f"«{e}» закончился или осталось меньше, чем в корзине.")
    except (ValueError, KeyError, TypeError, OverflowError):
        return json_error("Не удалось прочитать корзину. Обновите магазин и попробуйте ещё раз.")
    stars = stars_total(items)
    if not methods_for({"stars": stars}):
        return json_error("Оплата ещё не настроена.", 503)
    name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")]))
    who = f'<a href="tg://user?id={user["id"]}">{html.escape(name) or user["id"]}</a> (ID <code>{user["id"]}</code>)'
    if user.get("username"):
        who += f" (@{user['username']})"
    order_id = secrets.token_hex(3)
    while order_id in orders:
        order_id = secrets.token_hex(3)
    orders[order_id] = {"id": order_id, "user_id": user["id"], "who": who, "text": text, "total": total, "items": items, "stars": stars,
                        "status": "pending", "created": time.time(), "pay": []}
    save_orders()
    return web.json_response({"id": order_id, "total": total, "stars": stars,
                              "methods": [{"key": k, "label": label} for k, label in methods_for(orders[order_id])]})


async def api_pay(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    order, method = own_order(body, user), str(body.get("method", ""))
    if not order or order["status"] != "pending" or method not in dict(methods_for(order)):
        return json_error("Заказ не найден или уже закрыт.", 404)
    buyer = SimpleNamespace(id=user["id"], username=user.get("username"),
                            full_name=" ".join(filter(None, [user.get("first_name"), user.get("last_name")])))
    try:
        if method == "stars":
            return web.json_response({"url": await stars_link(STATE["bot"], order), "kind": "invoice"})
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


async def api_hook(request: web.Request) -> web.Response:
    """Сигнал от Platega или CryptoBot. Содержимому не верим: он только запускает проверку статуса у платёжки."""
    secret = request.match_info.get("secret", "")
    if (not WEBHOOK_ON or not hmac.compare_digest(secret.encode(), WEBHOOK_SECRET.encode())
            or request.match_info.get("kind") not in ("platega", "crypto")):
        return json_error("Не найдено", 404)
    task = asyncio.create_task(check_now())
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)
    return web.json_response({"ok": True})


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


async def api_my(request: web.Request) -> web.Response:
    """Покупки пользователя для кабинета мини-аппа: выданные ключи и история заказов."""
    user, _ = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    mine = sorted((o for o in orders.values() if o["user_id"] == user["id"]), key=lambda o: o["created"], reverse=True)[:30]
    rows = []
    for o in mine:
        paid = o["status"] == "paid"
        delivered = o.get("delivered", []) if paid else []
        row = {"id": o["id"], "status": o["status"], "total": o["total"], "stars": o.get("stars", 0),
               "paid_via": o.get("paid_via", ""),
               "date": int(o.get("paid_at", o["created"])),
               "items": [{"name": i["name"], "qty": i["qty"]} for i in o.get("items", [])],
               "access": [plain(p["v"]) for p in delivered if p["t"] == "text"],
               "files": sum(1 for p in delivered if p["t"] == "file")}
        if o["status"] == "pending":
            row["methods"] = [{"key": k, "label": label} for k, label in methods_for(o)]
        rows.append(row)
    return web.json_response({"orders": rows})


async def api_resend(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    order = own_order(body, user)
    if not order or order["status"] != "paid" or not order.get("delivered"):
        return json_error("Выдача по этому заказу не найдена.", 404)
    await send_parts(STATE["bot"], user["id"], order["delivered"])
    return web.json_response({"ok": True})


async def api_stock(request: web.Request) -> web.Response:
    return web.json_response({pid: len(cfg["keys"]) for pid, cfg in delivery.items() if cfg.get("keys") is not None})


async def start_api() -> None:
    app = web.Application(middlewares=[cors], client_max_size=64 * 1024)
    app.add_routes([web.get("/api/health", api_health), web.post("/api/order", api_order),
                    web.post("/api/pay", api_pay), web.post("/api/status", api_status),
                    web.get("/api/stock", api_stock),
                    web.post("/api/hook/{secret}/{kind}", api_hook),
                    web.post("/api/my", api_my), web.post("/api/resend", api_resend)])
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


@common.message(Command("paysupport"))
async def paysupport(message: Message) -> None:
    await message.answer("Вопросы по оплате: опишите проблему командой /support, мы ответим и при необходимости вернём деньги.")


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
        "/stats — выручка и популярные товары\n"
        "/delivery — что выдаётся после оплаты; <code>/delivery id текст</code> задаёт текст\n"
        "/keys <code>id</code> — добавить ключи (каждый с новой строки)\n"
        "/file <code>id</code> — прикрепить файл к товару\n"
        "/refund <code>номер</code> — отметить возврат\n"
        "/starsrate <code>курс</code> — курс ⭐ и вкл/выкл Stars\n"
        "/webhooks — адреса для мгновенного подтверждения оплаты\n"
        "/add — добавить товар\n"
        "/price <code>id цена</code> — изменить цену\n"
        "/edit <code>id поле значение</code> — изменить товар (поля: название, описание, подробно, категория, эмодзи, цена, звёзды)\n"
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
    icons = {"paid": "✅", "pending": "⏳", "expired": "❌", "refunded": "↩️"}
    recent = sorted(orders.values(), key=lambda o: o["created"], reverse=True)[:10]
    lines = []
    for o in recent:
        amt = f"{o.get('stars', 0)} ⭐" if o.get("paid_via") == "stars" else f"{o['total']} {PAY_SIGN}"
        lines.append(f"{icons.get(o['status'], '•')} №{o['id']} · {amt} · {time.strftime('%d.%m %H:%M', time.localtime(o['created']))}")
    await message.answer("\n".join(lines) or "Заказов с оплатой пока нет.")


@admin.message(Command("starsrate"))
async def cmd_starsrate(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip().lower()
    if not arg:
        state = "включены" if stars_enabled() else "выключены"
        await message.answer(
            f"⭐ Telegram Stars: <b>{state}</b>\n"
            f"Текущий курс: <b>1 ⭐ = {current_stars_rate():g} {PAY_SIGN}</b>\n\n"
            "Изменить курс: <code>/starsrate 2</code> или <code>/starsrate 1.8</code>\n"
            "Выключить / включить: <code>/starsrate off</code> / <code>/starsrate on</code>"
        )
        return
    if arg in ("off", "0", "выкл"):
        settings["stars_on"] = False
        save_settings()
        await message.answer("Telegram Stars выключены в выборе оплаты.")
        return
    if arg in ("on", "вкл"):
        settings["stars_on"] = True
        save_settings()
        await message.answer(f"⭐ Telegram Stars включены (1 ⭐ = {current_stars_rate():g} {PAY_SIGN}).")
        return
    try:
        rate = float(arg.replace(",", "."))
        if not 0.01 <= rate <= 10000:
            raise ValueError
    except ValueError:
        await message.answer("Формат: <code>/starsrate 2</code> (рублей за 1 ⭐), или <code>off</code>/<code>on</code>.")
        return
    settings["stars_rate"] = rate
    settings["stars_on"] = True
    save_settings()
    await message.answer(f"✅ Курс Stars сохранён: <b>1 ⭐ = {rate:g} {PAY_SIGN}</b>.")


class AddFile(StatesGroup):
    wait = State()


@admin.message(Command("webhooks"))
async def cmd_webhooks(message: Message) -> None:
    if not WEBHOOK_ON:
        await message.answer("Сначала задайте в /etc/shopbot.env строку WEBHOOK_SECRET=случайная_строка "
                             "и перезапустите бота (команда есть в инструкции).")
        return
    catalog, _ = await read_catalog()
    base = str(catalog.get("api_url", "")).rstrip("/")
    if not base:
        await message.answer("Сначала добавьте api_url в products.json: это адрес вашего бота по HTTPS.")
        return
    await message.answer(
        "Вставьте эти адреса в платёжки:\n\n"
        f"• CryptoBot (Crypto Pay → My Apps → ваше приложение → Webhooks):\n<code>{base}/api/hook/{WEBHOOK_SECRET}/crypto</code>\n\n"
        f"• Platega (Callback URL в настройках магазина):\n<code>{base}/api/hook/{WEBHOOK_SECRET}/platega</code>\n\n"
        "Адреса секретные, никому их не показывайте.")


@admin.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    await message.answer(stats_text())


@admin.message(Command("delivery"))
async def cmd_delivery(message: Message, command: CommandObject) -> None:
    catalog, _ = await read_catalog()
    known = {p["id"]: p for p in catalog["products"]}
    parts = (command.args or "").split(maxsplit=1)
    if not parts:
        lines = []
        for pid, product in known.items():
            cfg, what = delivery.get(pid, {}), []
            if cfg.get("text"):
                what.append("текст")
            if cfg.get("keys") is not None:
                what.append(f"ключей: {len(cfg['keys'])}")
            if cfg.get("files"):
                what.append(f"файлов: {len(cfg['files'])}")
            lines.append(f"<code>{pid}</code> · {html.escape(product['name'])} · {', '.join(what) or 'не настроено, выдаёте вручную'}")
        await message.answer("\n".join(lines) + "\n\n/delivery id текст · /keys id · /file id")
        return
    if parts[0] not in known:
        await message.answer("Нет товара с таким id. Список: /products")
        return
    if len(parts) == 1:
        await message.answer("Формат: /delivery id текст (текст, ссылка, инструкция). Убрать текст: /delivery id -")
        return
    cfg = delivery.setdefault(parts[0], {})
    if parts[1].strip() == "-":
        cfg.pop("text", None)
    else:
        cfg["text"] = parts[1].strip()[:3500]
    save_delivery()
    await message.answer("✅ Сохранено. Текст хранится только на сервере, в GitHub он не попадает.")


@admin.message(Command("keys"))
async def cmd_keys(message: Message, command: CommandObject) -> None:
    lines = [line.strip() for line in (command.args or "").splitlines() if line.strip()]
    if not lines:
        await message.answer("Формат:\n/keys id\nключ1\nключ2\n(каждый ключ с новой строки). Очистить: /keys id clear")
        return
    first = lines[0].split(maxsplit=1)
    pid, keys = first[0], ([first[1]] if len(first) > 1 else []) + lines[1:]
    catalog, _ = await read_catalog()
    if pid not in {p["id"] for p in catalog["products"]}:
        await message.answer("Нет товара с таким id. Список: /products")
        return
    cfg = delivery.setdefault(pid, {})
    if keys == ["clear"]:
        cfg.pop("keys", None)
    elif keys:
        cfg.setdefault("keys", []).extend(keys)
    save_delivery()
    left = stock_of(pid)
    await message.answer("✅ Ключи убраны (товар без ограничения по остатку)." if left is None
                         else f"✅ Ключей в наличии: {left}. Они хранятся только на сервере.")


@admin.message(Command("file"))
async def cmd_file(message: Message, command: CommandObject, state: FSMContext) -> None:
    parts = (command.args or "").split()
    catalog, _ = await read_catalog()
    if not parts or parts[0] not in {p["id"] for p in catalog["products"]}:
        await message.answer("Формат: /file id (после этого пришлите файл документом). Убрать файлы: /file id clear")
        return
    if parts[1:] == ["clear"]:
        delivery.setdefault(parts[0], {}).pop("files", None)
        save_delivery()
        await message.answer("✅ Файлы убраны.")
        return
    await state.set_state(AddFile.wait)
    await state.update_data(pid=parts[0])
    await message.answer("Пришлите файл документом (скрепка → Файл). Отмена: /cancel")


@admin.message(AddFile.wait, F.document)
async def got_file(message: Message, state: FSMContext) -> None:
    pid = (await state.get_data())["pid"]
    await state.clear()
    files = delivery.setdefault(pid, {}).setdefault("files", [])
    files.append(message.document.file_id)
    save_delivery()
    await message.answer(f"✅ Файл прикреплён. Файлов у товара: {len(files)}. Ещё один: снова /file {pid}")


@admin.message(AddFile.wait)
async def not_a_file(message: Message) -> None:
    await message.answer("Нужен файл, отправленный документом. Отмена: /cancel")


@admin.message(Command("refund"))
async def cmd_refund(message: Message, command: CommandObject, bot: Bot) -> None:
    order = orders.get((command.args or "").strip().lstrip("№"))
    if not order or order["status"] != "paid":
        await message.answer("Формат: /refund номер_заказа (заказ должен быть оплачен). Номера: /orders")
        return
    note = "Сами деньги верните в кабинете Platega или CryptoBot."
    if order.get("stars_charge"):
        try:
            await bot.refund_star_payment(user_id=order["user_id"], telegram_payment_charge_id=order["stars_charge"])
            note = "Stars возвращены покупателю автоматически."
        except Exception as e:
            await message.answer(f"Telegram не вернул Stars: {html.escape(str(e))}")
            return
    order["status"], order["refunded_at"] = "refunded", time.time()
    save_orders()
    await message.answer(f"↩️ Заказ №{order['id']} отмечен как возвращённый. {note}")
    try:
        await bot.send_message(order["user_id"], f"↩️ По заказу №{order['id']} оформлен возврат. Вопросы: /support")
    except Exception:
        logging.exception("Не удалось уведомить покупателя о возврате заказа %s", order["id"])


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
               "категория": ("category", 30), "эмодзи": ("emoji", 8), "цена": ("price", 0), "звёзды": ("stars", 0), "подробно": ("details", 600)}


@admin.message(Command("edit"))
async def edit_product(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split(maxsplit=2)
    if len(parts) != 3 or parts[1].lower() not in EDIT_FIELDS:
        await message.answer("Формат: /edit id поле значение\n"
                             "Поля: название, описание, подробно, категория, эмодзи, цена, звёзды\n"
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
    if key in ("price", "stars"):
        if not value.isdigit():
            await message.answer("Нужно целое число, например 1500")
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


@admin.message(F.reply_to_message, F.text)
async def support_reply(message: Message, bot: Bot) -> None:
    quoted = message.reply_to_message.text or ""
    found = re.search(r"ID: (\d+)", quoted) if quoted.startswith("💬") else None
    if not found:
        await message.answer("Ответить можно только на сообщения «💬» от покупателей (через Reply).")
        return
    try:
        await bot.send_message(int(found.group(1)), f"💬 <b>Ответ продавца:</b>\n\n{html.escape(message.text)}")
        await message.answer("✅ Отправлено.")
    except Exception as e:
        await message.answer(f"Не удалось отправить: {html.escape(str(e))}")


# ---------- покупатель ----------

@user.message(CommandStart(deep_link=True))
async def start_link(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    args = command.args or ""
    if args == "support":
        await support_start(message, state)
        return
    if args == "my":
        await my_purchases(message)
        return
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


@user.message(Command("my"))
async def my_purchases(message: Message) -> None:
    mine = sorted((o for o in orders.values() if o["user_id"] == message.from_user.id and o["status"] == "paid"),
                  key=lambda o: o.get("paid_at", 0), reverse=True)[:10]
    if not mine:
        await message.answer("Покупок пока нет. Каталог открывается кнопкой Open рядом со строкой ввода.")
        return
    lines = []
    for o in mine:
        names = ", ".join(f"{html.escape(i['name'])} × {i['qty']}" for i in o.get("items", [])) or "заказ"
        lines.append(f"№{o['id']} · {names} · {o['total']} {PAY_SIGN} · "
                     f"{time.strftime('%d.%m.%Y', time.localtime(o.get('paid_at', o['created'])))}")
    rows = [[InlineKeyboardButton(text=f"📥 Получить №{o['id']} ещё раз", callback_data=f"again:{o['id']}")]
            for o in mine if o.get("delivered")]
    await message.answer("🛍 <b>Ваши покупки</b>\n\n" + "\n".join(lines),
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)


@user.callback_query(F.data.startswith("again:"))
async def again_button(call: CallbackQuery, bot: Bot) -> None:
    order = orders.get(call.data.split(":", 1)[1])
    if not order or order["user_id"] != call.from_user.id or order["status"] != "paid" or not order.get("delivered"):
        await call.answer("Не нашёл выдачу по этому заказу.", show_alert=True)
        return
    await call.answer("Отправляю…")
    await send_parts(bot, call.from_user.id, order["delivered"])


class Support(StatesGroup):
    msg = State()


@user.message(Command("support"))
async def support_start(message: Message, state: FSMContext) -> None:
    await state.set_state(Support.msg)
    await message.answer("Напишите ваш вопрос одним сообщением, мы ответим сюда. Отмена: /cancel")


@user.message(Support.msg, F.text)
async def support_send(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    sender = message.from_user
    who = f'<a href="tg://user?id={sender.id}">{html.escape(sender.full_name) or sender.id}</a>'
    if sender.username:
        who += f" (@{sender.username})"
    try:
        await bot.send_message(ADMIN_ID, f"💬 <b>Сообщение от</b> {who}\nID: {sender.id}\n\n{html.escape(message.text)}\n\n"
                                         "<i>Ответьте на это сообщение (Reply), и ответ уйдёт покупателю.</i>")
    except Exception:
        logging.exception("Не удалось передать сообщение в поддержку")
        await message.answer("Не получилось отправить. Попробуйте позже.")
        return
    await message.answer("✅ Отправлено. Ответ придёт сюда.")


@user.callback_query(F.data.startswith("pay:"))
async def pay_button(call: CallbackQuery, bot: Bot) -> None:
    _, order_id, method = call.data.split(":", 2)
    order = orders.get(order_id)
    if not order or order["user_id"] != call.from_user.id or order["status"] != "pending":
        await call.answer("Заказ уже оплачен, закрыт или не найден.", show_alert=True)
        return
    if method not in dict(methods_for(order)):
        await call.answer("Этот способ оплаты недоступен.", show_alert=True)
        return
    if method == "stars":
        await call.answer()
        await send_stars_invoice(bot, call.from_user.id, order)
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


@user.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery) -> None:
    order = orders.get(query.invoice_payload)
    ok = bool(order and order["status"] == "pending" and order["user_id"] == query.from_user.id
              and query.currency == "XTR" and query.total_amount == order.get("stars"))
    err = "Заказ закрыт или не найден. Оформите его заново."
    if ok:
        asked: dict[str, int] = {}
        for item in order.get("items", []):
            asked[item["id"]] = asked.get(item["id"], 0) + int(item["qty"])
            stock = stock_of(item["id"])
            if stock is not None and asked[item["id"]] > stock:
                ok = False
                err = f"К сожалению, «{item['name']}» закончился. Обновите корзину."
                break
    await query.answer(ok=ok, error_message=None if ok else err)


@user.message(F.successful_payment)
async def stars_paid(message: Message, bot: Bot) -> None:
    payment = message.successful_payment
    order = orders.get(payment.invoice_payload)
    if not order or order["status"] != "pending":
        # деньги пришли, а заказа нет или он уже закрыт: возвращаем Stars автоматически
        try:
            await bot.refund_star_payment(user_id=message.from_user.id, telegram_payment_charge_id=payment.telegram_payment_charge_id)
            result = "Stars возвращены покупателю автоматически."
        except Exception as e:
            result = f"Вернуть не удалось ({html.escape(str(e))}), сделайте возврат вручную."
        await message.answer("Заказ уже закрыт, поэтому Stars возвращены. Оформите заказ заново.")
        try:
            await bot.send_message(ADMIN_ID, f"⚠️ Оплата Stars по закрытому заказу №{html.escape(str(payment.invoice_payload))} "
                                             f"({payment.total_amount} ⭐). {result}")
        except Exception:
            logging.exception("Не удалось уведомить админа о лишней оплате Stars")
        return
    async with order_lock(order["id"]):
        if order["status"] == "pending":
            order["stars_charge"] = payment.telegram_payment_charge_id
            await mark_paid(bot, order, "stars")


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
    load_settings()
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Впишите его в /etc/shopbot.env (см. README)")
    if not WEBAPP_URL.startswith("https://"):
        raise SystemExit("WEBAPP_URL должен начинаться с https:// (см. /etc/shopbot.env)")
    if not GITHUB_TOKEN:
        logging.warning("GITHUB_TOKEN не задан: команды /add, /price, /delete работать не будут")
    if not (PLATEGA_ON or CRYPTO_ON or stars_enabled()):
        logging.warning("Способы оплаты не настроены: заказ сразу уходит админу")
    elif not WEBHOOK_ON and (PLATEGA_ON or CRYPTO_ON):
        logging.info("WEBHOOK_SECRET не задан: Platega/CryptoBot проверяются раз в 20 секунд")

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    STATE["username"] = (await bot.get_me()).username
    STATE["bot"] = bot
    buyer_commands = [BotCommand(command="start", description="Запустить бота"),
                      BotCommand(command="shop", description="Открыть магазин"),
                      BotCommand(command="my", description="Мои покупки"),
                      BotCommand(command="support", description="Написать в поддержку")]
    admin_commands = buyer_commands + [
        BotCommand(command="admin", description="Админ-панель"),
        BotCommand(command="products", description="Список товаров"),
        BotCommand(command="orders", description="Заказы и оплаты"),
        BotCommand(command="stats", description="Статистика"),
        BotCommand(command="delivery", description="Что выдаётся после оплаты"),
        BotCommand(command="keys", description="Добавить ключи"),
        BotCommand(command="file", description="Прикрепить файл к товару"),
        BotCommand(command="refund", description="Отметить возврат"),
        BotCommand(command="starsrate", description="Курс Stars и вкл/выкл"),
        BotCommand(command="webhooks", description="Адреса для вебхуков оплаты"),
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
    load_delivery()
    await start_api()
    watcher = asyncio.create_task(payment_watcher(bot))  # noqa: F841 (держим ссылку на задачу)
    dp.include_routers(common, admin, user)  # порядок важен: fallback в user обрабатывается последним
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
