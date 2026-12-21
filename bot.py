import asyncio
import base64
import copy
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import math
import os
import re
import secrets
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, LabeledPrice, PreCheckoutQuery, BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, BotCommandScopeChat, MenuButtonWebApp,
                           Message, ReplyKeyboardRemove, WebAppInfo)

from config import (ADMIN_ID, API_PORT, BOT_TOKEN, CRYPTOPAY_API, CRYPTOPAY_TOKEN, DATA_DIR, GITHUB_BRANCH, GITHUB_REPO,
                    GITHUB_TOKEN, PLATEGA_MERCHANT_ID, PLATEGA_METHODS, PLATEGA_SECRET, STARS_ON, STARS_RUB_RATE, WEBAPP_URL, WEBHOOK_SECRET)

CATALOG_FILE = Path(__file__).with_name("products.json")
INDEX_FILE = Path(__file__).with_name("index.html")


def webapp_menu_url() -> str:
    """Добавляет версию index.html к ссылке Mini App, чтобы Telegram сбрасывал кэш WebView."""
    try:
        ver = hashlib.md5(INDEX_FILE.read_bytes()).hexdigest()[:8]
    except Exception:
        return WEBAPP_URL
    u = urlsplit(WEBAPP_URL)
    path = u.path if (u.path.endswith("/") or u.path.endswith(".html")) else (u.path + "/")
    q = f"{u.query}&v={ver}" if u.query else f"v={ver}"
    return u._replace(path=path, query=q).geturl()
dp = Dispatcher()
common, admin, user = Router(), Router(), Router()
admin.message.filter(F.from_user.id == ADMIN_ID)  # админские команды видит только ADMIN_ID
admin.callback_query.filter(F.from_user.id == ADMIN_ID)


# ---------- каталог: главный экземпляр лежит в GitHub ----------

CATALOG_TTL = 60.0
CATALOG_CACHE: dict = {"data": None, "sha": None, "ts": 0.0}


async def gh(method: str, path: str, **kwargs) -> dict:
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.request(method, url, **kwargs) as resp:
            data = await resp.json(content_type=None)
            if resp.status >= 300:
                msg = data.get("message", f"GitHub вернул {resp.status}") if isinstance(data, dict) else f"GitHub вернул {resp.status}"
                raise RuntimeError(msg)
            return data if isinstance(data, dict) else {}


async def read_catalog(force: bool = False) -> tuple[dict, str | None]:
    """Каталог и sha файла. Кэшируется на 60 с; при force=True всегда читает актуальный sha из GitHub."""
    if not force and CATALOG_CACHE["data"] is not None and time.time() - CATALOG_CACHE["ts"] < CATALOG_TTL:
        return copy.deepcopy(CATALOG_CACHE["data"]), CATALOG_CACHE["sha"]
    if GITHUB_TOKEN:
        try:
            data = await gh("GET", "products.json", params={"ref": GITHUB_BRANCH})
            parsed = json.loads(base64.b64decode(data["content"]))
            CATALOG_CACHE.update({"data": copy.deepcopy(parsed), "sha": data["sha"], "ts": time.time()})
            return parsed, data["sha"]
        except Exception:
            logging.exception("Не удалось прочитать products.json с GitHub")
    parsed = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    if not GITHUB_TOKEN:
        CATALOG_CACHE.update({"data": copy.deepcopy(parsed), "sha": None, "ts": time.time()})
    return parsed, None


async def put_file(path: str, content: bytes, message: str, sha: str | None = None) -> dict:
    body = {"message": message, "content": base64.b64encode(content).decode(), "branch": GITHUB_BRANCH}
    if sha:
        body["sha"] = sha
    return await gh("PUT", path, json=body)


async def delete_file(path: str, message: str) -> None:
    if not GITHUB_TOKEN or not path:
        return
    try:
        info = await gh("GET", path, params={"ref": GITHUB_BRANCH})
    except RuntimeError:
        return
    sha = info.get("sha")
    if sha:
        await gh("DELETE", path, json={"message": message, "sha": sha, "branch": GITHUB_BRANCH})


async def save_catalog(catalog: dict, sha: str | None, message: str) -> None:
    if not sha:
        raise RuntimeError("нет доступа к GitHub, проверьте GITHUB_TOKEN и GITHUB_REPO")
    text = json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
    resp = await put_file("products.json", text.encode(), message, sha)
    new_sha = (resp.get("content") or {}).get("sha") or sha
    CATALOG_CACHE.update({"data": copy.deepcopy(catalog), "sha": new_sha, "ts": time.time()})
    try:
        CATALOG_FILE.write_text(text, encoding="utf-8")
    except Exception:
        pass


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
        stock = available_stock(item["id"])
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
RESERVE_TTL = 15 * 60      # мягкий резерв ключей на время оформления оплаты (15 мин)
PLATEGA_URL = "https://app.platega.io"
ORDERS_FILE = Path(DATA_DIR) / "orders.json"
SETTINGS_FILE = Path(DATA_DIR) / "settings.json"
USERS_FILE = Path(DATA_DIR) / "users.json"
PROMOS_FILE = Path(DATA_DIR) / "promos.json"
STATE = {"username": ""}   # имя бота, нужно для ссылки возврата после оплаты
orders: dict[str, dict] = {}
settings: dict = {}
users: dict[str, dict] = {}
promos: dict[str, dict] = {}
ERROR_ALERTS: dict[str, float] = {}
ERROR_COOLDOWN = 900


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


def load_users() -> None:
    try:
        if USERS_FILE.exists():
            users.update(json.loads(USERS_FILE.read_text(encoding="utf-8")))
    except Exception:
        logging.exception("Не удалось прочитать %s", USERS_FILE)


def save_users() -> None:
    try:
        write_json(USERS_FILE, users)
    except Exception:
        logging.exception("Не удалось сохранить пользователей в %s", USERS_FILE)


def touch_user(u) -> None:
    if not u:
        return
    uid = str(u["id"] if isinstance(u, dict) else u.id)
    name = (" ".join(filter(None, [u.get("first_name"), u.get("last_name")]))
            if isinstance(u, dict) else (getattr(u, "full_name", "") or ""))
    uname = (u.get("username") if isinstance(u, dict) else getattr(u, "username", "")) or ""
    rec = users.get(uid)
    if not rec:
        users[uid] = {"id": int(uid), "name": name[:80], "username": uname[:40], "joined": time.time(), "unsub": False}
        save_users()
    elif rec.get("name") != name[:80] or rec.get("username") != uname[:40]:
        rec["name"], rec["username"] = name[:80], uname[:40]
        save_users()


def load_promos() -> None:
    try:
        if PROMOS_FILE.exists():
            promos.update(json.loads(PROMOS_FILE.read_text(encoding="utf-8")))
    except Exception:
        logging.exception("Не удалось прочитать %s", PROMOS_FILE)


def save_promos() -> None:
    try:
        write_json(PROMOS_FILE, promos)
    except Exception:
        logging.exception("Не удалось сохранить промокоды в %s", PROMOS_FILE)


def promo_reserved(code: str, now: float | None = None) -> int:
    now = now or time.time()
    return sum(1 for o in orders.values()
               if o["status"] == "pending" and o.get("promo") == code and now - o["created"] < RESERVE_TTL)


class PromoError(Exception):
    pass


def apply_promo(raw_code: str, subtotal: int, now: float | None = None) -> tuple[str, int, int, str]:
    """Проверяет промокод и возвращает (code, discount, final_total, label)."""
    now = now or time.time()
    code = raw_code.strip().upper()
    promo = promos.get(code)
    if not promo:
        raise PromoError("Промокод не найден.")
    if promo.get("expires") and now >= promo["expires"]:
        raise PromoError("Срок действия промокода истёк.")
    limit = int(promo.get("limit", 0))
    if limit and int(promo.get("used", 0)) + promo_reserved(code, now) >= limit:
        raise PromoError("Лимит использований промокода исчерпан.")
    min_total = int(promo.get("min_total", 0))
    if subtotal < min_total:
        raise PromoError(f"Промокод действует от {min_total} {PAY_SIGN}.")
    kind, val = promo["kind"], int(promo["value"])
    raw_disc = (subtotal * val) // 100 if kind == "pct" else val
    final_total = max(1, subtotal - raw_disc) if subtotal > 0 else 0
    discount = max(0, subtotal - final_total)
    label = f"-{val}%" if kind == "pct" else f"-{val} {PAY_SIGN}"
    return code, discount, final_total, label


async def alert_admin(key: str, text: str) -> None:
    bot = STATE.get("bot")
    if not ADMIN_ID or not bot:
        return
    now = time.time()
    if now - ERROR_ALERTS.get(key, 0) < ERROR_COOLDOWN:
        return
    ERROR_ALERTS[key] = now
    try:
        await bot.send_message(ADMIN_ID, f"⚠️ <b>Сбой:</b> {html.escape(text[:700])}")
    except Exception:
        logging.exception("Не удалось отправить алерт админу")


def build_backup_bytes() -> tuple[bytes, int]:
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in (ORDERS_FILE, DELIVERY_FILE, SETTINGS_FILE, USERS_FILE, PROMOS_FILE, CATALOG_FILE):
            if path.exists():
                zf.write(path, arcname=path.name)
                count += 1
    return buf.getvalue(), count


async def send_backup(bot: Bot, chat_id: int, caption: str) -> bool:
    raw, count = build_backup_bytes()
    if not count:
        return False
    name = f"shopbot-backup-{time.strftime('%Y%m%d-%H%M')}.zip"
    await bot.send_document(chat_id, BufferedInputFile(raw, filename=name), caption=caption)
    return True


async def backup_watcher(bot: Bot) -> None:
    while True:
        await asyncio.sleep(3600)
        try:
            if not ADMIN_ID or time.time() - float(settings.get("last_backup", 0)) < 86400:
                continue
            if not (orders or delivery or users or promos):
                continue
            if await send_backup(bot, ADMIN_ID, "🗄 Ежедневная резервная копия базы и ключей"):
                settings["last_backup"] = time.time()
                save_settings()
        except Exception:
            logging.exception("Ошибка ежедневного бэкапа")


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


def stars_total(items: list, final_total: int | None = None, subtotal: int | None = None) -> int:
    """Цена заказа в Stars: явное поле stars (если задано) или автоматический пересчёт из рублей (с учётом скидки)."""
    if not stars_enabled() or not items:
        return 0
    fixed = sum(i["stars"] for i in items if i.get("stars", 0) > 0)
    unpriced_rub = sum(i["cost"] for i in items if not i.get("stars", 0))
    if unpriced_rub > 0:
        fixed += max(1, math.ceil(unpriced_rub / current_stars_rate()))
    if final_total is not None and subtotal and 0 < final_total < subtotal:
        return max(1, math.ceil(fixed * final_total / subtotal))
    return fixed


def apply_order_promo(text: str, subtotal: int, items: list, raw_promo: str, currency: str) -> tuple[str, int, int, int, str]:
    """Применяет промокод к заказу и пересчитывает итог, Stars и текст."""
    raw_promo = (raw_promo or "").strip()
    if not raw_promo:
        return text, subtotal, 0, stars_total(items), ""
    code, discount, final_total, label = apply_promo(raw_code=raw_promo, subtotal=subtotal)
    stars = stars_total(items, final_total=final_total, subtotal=subtotal)
    if discount > 0:
        body = text.rsplit("\n\n<b>Итого:", 1)[0]
        text = (f"{body}\n\nПодытог: {subtotal} {currency}\n"
                f"🎟 Промокод <code>{html.escape(code)}</code> ({label}): −{discount} {currency}\n"
                f"<b>Итого: {final_total} {currency}</b>")
    return text, final_total, discount, stars, code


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
        except Exception as e:
            logging.exception("Не удалось проверить оплату заказа %s", order["id"])
            await alert_admin(f"poll:{p['m']}", f"Ошибка проверки оплаты {p['m']} (заказ {order['id']}): {e}")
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
    """Сколько ключей осталось на складе. None, если товар не на ключах (количество не ограничено)."""
    keys = delivery.get(pid, {}).get("keys")
    return None if keys is None else len(keys)


def reserved_of(pid: str, exclude_order_id: str | None = None, now: float | None = None) -> int:
    """Сколько ключей сейчас в мягком резерве активными pending-заказами."""
    now = now or time.time()
    qty = 0
    for o in orders.values():
        if o["status"] != "pending" or o["id"] == exclude_order_id:
            continue
        deadline = min(o["created"] + ORDER_TTL, o.get("reserved_until", o["created"] + RESERVE_TTL))
        if now >= deadline:
            continue
        for item in o.get("items", []):
            if item["id"] == pid:
                qty += int(item["qty"])
    return qty


def available_stock(pid: str, exclude_order_id: str | None = None) -> int | None:
    """Доступный остаток с учётом активных резервов."""
    total_keys = stock_of(pid)
    if total_keys is None:
        return None
    return max(0, total_keys - reserved_of(pid, exclude_order_id=exclude_order_id))


def ensure_order_reserve(order: dict) -> str | None:
    """Проверяет остаток перед выставлением счёта и продлевает мягкий резерв на 15 мин."""
    asked: dict[str, int] = {}
    names: dict[str, str] = {}
    for item in order.get("items", []):
        pid = item["id"]
        asked[pid] = asked.get(pid, 0) + int(item["qty"])
        names[pid] = item["name"]
    for pid, need in asked.items():
        stock = available_stock(pid, exclude_order_id=order["id"])
        if stock is not None and need > stock:
            return names[pid]
    order["reserved_until"] = min(order["created"] + ORDER_TTL, time.time() + RESERVE_TTL)
    save_orders()
    return None


MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_XLSX_UNZIP = 20 * 1024 * 1024
PENDING_IMPORTS: dict[str, dict] = {}
ACCOUNT_DELIMS = ("\t", ";", "|", ":")


def account_fields(entry) -> list[tuple[str, str]]:
    """Возвращает пары (метка, значение) для аккаунта или ключа."""
    if not isinstance(entry, dict):
        val = str(entry).strip()
        return [("Ключ", val)] if val else []
    fields = []
    if entry.get("login"):
        fields.append(("Логин", str(entry["login"])))
    if entry.get("password"):
        fields.append(("Пароль", str(entry["password"])))
    for k, v in entry.get("extra") or []:
        if str(v).strip():
            fields.append((str(k), str(v)))
    if not fields and entry.get("raw"):
        fields.append(("Данные", str(entry["raw"])))
    return fields


def account_signature(entry) -> str:
    """Канонический ключ для защиты от дублей и повторной выдачи одного аккаунта."""
    if isinstance(entry, dict):
        login = str(entry.get("login") or "").strip().lower()
        pw = str(entry.get("password") or "").strip()
        extra = "|".join(f"{str(k).strip().lower()}={str(v).strip()}" for k, v in (entry.get("extra") or []) if str(v).strip())
        if login or pw:
            return f"acc|{login}|{pw}" + (f"|{extra}" if not pw else "")
        return "raw|" + str(entry.get("raw") or "").strip()
    return "key|" + str(entry).strip()


def account_hash(entry) -> str:
    return hashlib.sha256(account_signature(entry).encode("utf-8")).hexdigest()[:24]


def record_issued(cfg: dict, entries: list) -> None:
    issued = cfg.setdefault("issued", [])
    seen = set(issued)
    for entry in entries:
        h = account_hash(entry)
        if h not in seen:
            issued.append(h)
            seen.add(h)


def parse_account_line(line: str):
    """Разбирает строку вида login:password[:email[:extra]] в структурированный аккаунт или обычный ключ."""
    s = line.strip()
    if not s:
        return None
    for sep in ACCOUNT_DELIMS:
        if sep not in s:
            continue
        if sep == ":" and re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", s):
            continue
        parts = [p.strip() for p in s.split(sep)]
        if sep == ":" and " " in parts[0] and "@" not in parts[0]:
            continue
        if len(parts) >= 2 and parts[0] and parts[1]:
            extra = [(f"Доп. {i}", v) for i, v in enumerate(parts[2:], 1) if v]
            return {"login": parts[0], "password": parts[1], **({"extra": extra} if extra else {})}
    return s


def add_accounts_to_product(pid: str, entries: list) -> tuple[int, int]:
    """Добавляет новые аккаунты/ключи в склад товара, отсеивая дубли и уже выданные."""
    cfg = delivery.setdefault(pid, {})
    pool = cfg.setdefault("keys", [])
    existing = {account_hash(x) for x in pool} | set(cfg.get("issued", []))
    added, dupes = 0, 0
    for entry in entries:
        if not account_fields(entry):
            continue
        h = account_hash(entry)
        if h in existing:
            dupes += 1
            continue
        pool.append(entry)
        existing.add(h)
        added += 1
    if added:
        save_delivery()
    return added, dupes


def _norm_col(s: str) -> str:
    return re.sub(r"[\s_.\-/]+", " ", (s or "").strip().lower())


def _match_header_role(col: str) -> str | None:
    c = _norm_col(col)
    if c in ("товар", "продукт", "название товара", "id товара", "код товара", "product", "product id", "pid", "item", "sku", "id"):
        return "product"
    if c in ("логин", "аккаунт", "пользователь", "username", "user", "login", "account", "ник", "nick", "логин/почта", "почта/логин", "login/email", "email/login"):
        return "login"
    if c in ("пароль", "пасс", "pass", "password", "pwd", "psw"):
        return "password"
    return None


def _is_email_col(col: str) -> bool:
    return _norm_col(col) in ("почта", "email", "e-mail", "mail", "почта/email")


def _col_index_from_ref(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _xlsx_collect_text(el: ET.Element) -> str:
    chunks = []
    for node in el.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "rPh":
            continue
        if tag == "t" and node.text:
            chunks.append(node.text)
    return "".join(chunks)


def parse_xlsx_sheets(raw: bytes) -> list[tuple[str, list[list[str]]]]:
    """Читает все листы из .xlsx без сторонних библиотек."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as e:
        raise ValueError("Файл повреждён или это не настоящий .xlsx.") from e
    with zf:
        total_unzip = sum(info.file_size for info in zf.infolist())
        if total_unzip > MAX_XLSX_UNZIP:
            raise ValueError("Таблица слишком большая после распаковки.")
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root:
                if si.tag.rsplit("}", 1)[-1] == "si":
                    text_parts = []
                    for child in si:
                        ctag = child.tag.rsplit("}", 1)[-1]
                        if ctag == "t":
                            text_parts.append(child.text or "")
                        elif ctag == "r":
                            for sub in child:
                                if sub.tag.rsplit("}", 1)[-1] == "t" and sub.text:
                                    text_parts.append(sub.text)
                    shared.append("".join(text_parts))

        sheet_targets: list[tuple[str, str]] = []
        if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rel_map = {}
            for rel in rels_root:
                rid = rel.attrib.get("Id", "")
                tgt = rel.attrib.get("Target", "").lstrip("/")
                if tgt and not tgt.startswith("xl/"):
                    tgt = "xl/" + tgt
                if rid and tgt:
                    rel_map[rid] = tgt
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            for node in wb_root.iter():
                if node.tag.rsplit("}", 1)[-1] == "sheet":
                    sname = node.attrib.get("name", "Лист")
                    rid = next((v for k, v in node.attrib.items() if k.endswith("}id") or k == "id"), "")
                    tgt = rel_map.get(rid)
                    if tgt and tgt in names:
                        sheet_targets.append((sname, tgt))
        if not sheet_targets:
            ws = sorted(n for n in names if re.match(r"^xl/worksheets/sheet\d+\.xml$", n))
            sheet_targets = [(f"Лист {i}", path) for i, path in enumerate(ws, 1)]
        if not sheet_targets:
            raise ValueError("В файле .xlsx не найдено ни одного листа.")

        result: list[tuple[str, list[list[str]]]] = []
        for sname, path in sheet_targets:
            root = ET.fromstring(zf.read(path))
            rows: list[list[str]] = []
            for row_el in root.iter():
                if row_el.tag.rsplit("}", 1)[-1] != "row":
                    continue
                row_vals: dict[int, str] = {}
                next_idx = 0
                for c_el in row_el:
                    if c_el.tag.rsplit("}", 1)[-1] != "c":
                        continue
                    ref = c_el.attrib.get("r", "")
                    col_idx = _col_index_from_ref(ref) if ref else next_idx
                    next_idx = col_idx + 1
                    ctype = c_el.attrib.get("t", "")
                    val = ""
                    v_el = next((ch for ch in c_el if ch.tag.rsplit("}", 1)[-1] == "v"), None)
                    is_el = next((ch for ch in c_el if ch.tag.rsplit("}", 1)[-1] == "is"), None)
                    if ctype == "s" and v_el is not None and (v_el.text or "").isdigit():
                        idx = int(v_el.text)
                        val = shared[idx] if 0 <= idx < len(shared) else ""
                    elif ctype == "inlineStr" and is_el is not None:
                        val = _xlsx_collect_text(is_el)
                    elif ctype == "b" and v_el is not None:
                        val = "TRUE" if v_el.text == "1" else "FALSE"
                    elif v_el is not None and v_el.text is not None:
                        val = v_el.text
                    row_vals[col_idx] = val.strip()
                if row_vals:
                    max_col = max(row_vals)
                    arr = [row_vals.get(i, "") for i in range(max_col + 1)]
                    while arr and not arr[-1]:
                        arr.pop()
                    if any(arr):
                        rows.append(arr)
            if rows:
                result.append((sname, rows))
        return result


def parse_csv_rows(raw: bytes) -> list[list[str]]:
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    sample = "\n".join(lines[:10])
    delim = ";"
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=";,\t|").delimiter
    except csv.Error:
        counts = {d: lines[0].count(d) for d in (";", ",", "\t", "|")}
        best = max(counts, key=counts.get)
        delim = best if counts[best] > 0 else ","
    reader = csv.reader(lines, delimiter=delim)
    rows = []
    for row in reader:
        cleaned = [c.strip() for c in row]
        while cleaned and not cleaned[-1]:
            cleaned.pop()
        if any(cleaned):
            rows.append(cleaned)
    return rows


def build_xlsx_bytes(sheets: list[tuple[str, list[list[str]]]]) -> bytes:
    """Собирает минимальный валидный .xlsx (inlineStr, совместим с Excel / Google Sheets / LibreOffice)."""
    def xml_clean(v: str) -> str:
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(v))

    def col_name(idx: int) -> str:
        out = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            out = chr(65 + rem) + out
        return out

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        overrides = "\n".join(
            f'  <Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        zf.writestr("[Content_Types].xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            f'{overrides}</Types>'
        ))
        zf.writestr("_rels/.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        ))
        wb_sheets = "\n".join(
            f'    <sheet name="{html.escape(xml_clean(name)[:31])}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (name, _) in enumerate(sheets, 1)
        )
        zf.writestr("xl/workbook.xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{wb_sheets}</sheets></workbook>'
        ))
        wb_rels = "\n".join(
            f'  <Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        zf.writestr("xl/_rels/workbook.xml.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{wb_rels}'
            f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'
        ))
        zf.writestr("xl/styles.xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2">'
            '<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
            '<xf numFmtId="49" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyNumberFormat="1"/>'
            '</cellXfs>'
            '</styleSheet>'
        ))
        for sidx, (_, rows) in enumerate(sheets, 1):
            row_xml = []
            for r_i, row in enumerate(rows, 1):
                cells = []
                style = ' s="1"' if r_i == 1 else ' s="0"'
                for c_i, val in enumerate(row):
                    if val is None or val == "":
                        continue
                    txt = html.escape(xml_clean(str(val)), quote=False)
                    cells.append(f'<c r="{col_name(c_i)}{r_i}" t="inlineStr"{style}><is><t xml:space="preserve">{txt}</t></is></c>')
                row_xml.append(f'<row r="{r_i}">{"".join(cells)}</row>')
            zf.writestr(f"xl/worksheets/sheet{sidx}.xml", (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>'
            ))
    return buf.getvalue()


def build_template_xlsx(catalog: dict) -> bytes:
    prods = catalog.get("products", [])
    sample_id = prods[0]["id"] if prods else "id_tovara"
    sample_name = prods[0]["name"] if prods else "Пример товара"
    rows = [
        ["Товар", "Логин", "Пароль", "Почта", "2FA", "Примечание"],
        [sample_id, "user1@example.com", "Pass12345!", "mail1@rambler.ru", "", "Пример заполнения (можно писать ID или точное название товара)"],
        [sample_name, "user2@example.com", "Pass67890!", "", "JBSWY3DPEHPK3PXP", ""],
    ]
    ref_rows = [["ID", "Название", "Категория", "Цена", "Остаток"]]
    for p in prods:
        st = stock_of(p["id"])
        ref_rows.append([p["id"], p["name"], p["category"], f"{p['price']} {catalog.get('currency', PAY_SIGN)}",
                         str(st) if st is not None else "без лимита"])
    return build_xlsx_bytes([("Аккаунты", rows), ("Товары (справка)", ref_rows)])


def _rows_to_accounts(rows: list[list[str]], catalog: dict, target_pid: str | None = None, sheet_name: str = "") -> tuple[dict[str, list], list, dict[str, int]]:
    """Превращает строки таблицы в (grouped_by_pid, unassigned_entries, unknown_products)."""
    if not rows:
        return {}, [], {}
    by_id = {p["id"]: p["id"] for p in catalog.get("products", [])}
    by_name = {p["name"].strip().lower(): p["id"] for p in catalog.get("products", [])}

    def resolve_pid(raw_ref: str) -> str | None:
        key = (raw_ref or "").strip()
        if not key:
            return None
        return by_id.get(key) or by_name.get(key.lower())

    header = rows[0]
    roles = [_match_header_role(h) for h in header]
    has_header = any(r in ("product", "login", "password") for r in roles)
    if not has_header and len(header) == 1 and _is_email_col(header[0]):
        has_header = True
        roles = ["login"]

    prod_col: int | None = None
    login_col: int | None = None
    pass_col: int | None = None
    col_labels = list(header)
    data_rows = rows[1:] if has_header else rows

    if has_header:
        for i, role in enumerate(roles):
            if role == "product" and prod_col is None:
                prod_col = i
            elif role == "login" and login_col is None:
                login_col = i
            elif role == "password" and pass_col is None:
                pass_col = i
        if login_col is None:
            for i, h in enumerate(header):
                if _is_email_col(h):
                    login_col = i
                    break
        if login_col is None and pass_col is not None:
            login_col = next((i for i in range(len(header)) if i not in (prod_col, pass_col)), None)

    sheet_pid = target_pid or resolve_pid(sheet_name)
    grouped: dict[str, list] = {}
    unassigned: list = []
    unknown: dict[str, int] = {}

    for row in data_rows:
        if not any(row):
            continue
        if len(row) >= 3 and (row[1].strip(), row[2].strip()) in (("user1@example.com", "Pass12345!"), ("user2@example.com", "Pass67890!")):
            continue
        if len(row) >= 6 and "пример заполнения" in row[5].lower():
            continue

        row_pid = target_pid
        if prod_col is not None and not target_pid:
            raw_prod = row[prod_col].strip() if prod_col < len(row) else ""
            if raw_prod:
                row_pid = resolve_pid(raw_prod)
                if not row_pid:
                    unknown[raw_prod] = unknown.get(raw_prod, 0) + 1
                    continue
        if not row_pid:
            row_pid = sheet_pid

        entry = None
        if has_header:
            login_val = row[login_col].strip() if (login_col is not None and login_col < len(row)) else ""
            pass_val = row[pass_col].strip() if (pass_col is not None and pass_col < len(row)) else ""
            extras = []
            for i, val in enumerate(row):
                v = val.strip()
                if not v or i in (prod_col, login_col, pass_col):
                    continue
                lbl = col_labels[i].strip() if i < len(col_labels) and col_labels[i].strip() else f"Доп. {len(extras) + 1}"
                extras.append((lbl, v))
            if login_val and not pass_val and not extras:
                entry = parse_account_line(login_val)
            elif login_val or pass_val or extras:
                if login_val or pass_val:
                    entry = {"login": login_val, "password": pass_val, **({"extra": extras} if extras else {})}
                else:
                    entry = {"extra": extras}
        else:
            if len(row) == 1:
                entry = parse_account_line(row[0])
            else:
                off = 0
                if not target_pid and not sheet_pid and len(row) >= 3:
                    guessed = resolve_pid(row[0])
                    if guessed:
                        row_pid = guessed
                        off = 1
                login_val = row[off].strip()
                pass_val = row[off + 1].strip() if off + 1 < len(row) else ""
                extras = [(f"Доп. {i}", v.strip()) for i, v in enumerate(row[off + 2:], 1) if v.strip()]
                if login_val or pass_val or extras:
                    entry = {"login": login_val, "password": pass_val, **({"extra": extras} if extras else {})}

        if not entry:
            continue
        if row_pid:
            grouped.setdefault(row_pid, []).append(entry)
        else:
            unassigned.append(entry)

    return grouped, unassigned, unknown


def parse_accounts_upload(filename: str, raw: bytes, catalog: dict, target_pid: str | None = None) -> tuple[dict[str, list], list, dict[str, int]]:
    """Читает загруженную таблицу (.xlsx, .csv, .tsv, .txt) и раскладывает аккаунты по товарам."""
    ext = Path(filename or "").suffix.lower()
    if ext == ".xls":
        raise ValueError("Старый формат .xls не поддерживается — пересохраните таблицу в Excel как .xlsx или .csv.")
    if ext == ".xlsx":
        sheets = parse_xlsx_sheets(raw)
        grouped: dict[str, list] = {}
        unassigned: list = []
        unknown: dict[str, int] = {}
        for sname, rows in sheets:
            if sname.strip().lower() == "товары (справка)":
                continue
            g, u, unk = _rows_to_accounts(rows, catalog, target_pid=target_pid, sheet_name=sname)
            for pid, items in g.items():
                grouped.setdefault(pid, []).extend(items)
            unassigned.extend(u)
            for k, v in unk.items():
                unknown[k] = unknown.get(k, 0) + v
        return grouped, unassigned, unknown
    if ext in (".csv", ".tsv"):
        rows = parse_csv_rows(raw)
        return _rows_to_accounts(rows, catalog, target_pid=target_pid)
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("Не удалось прочитать текстовый файл в UTF-8 или Windows-1251.")
    entries = [parse_account_line(ln) for ln in text.splitlines() if ln.strip()]
    entries = [e for e in entries if e]
    if target_pid:
        return {target_pid: entries} if entries else {}, [], {}
    return {}, entries, {}


def take_delivery(order: dict) -> tuple[list[dict], list[str]]:
    """Собирает выдачу по заказу и забирает уникальные аккаунты/ключи со склада."""
    parts, manual = [], []
    for item in order.get("items", []):
        cfg = delivery.get(item["id"]) or {}
        if not (cfg.get("text") or cfg.get("files") or cfg.get("keys") is not None):
            manual.append(item["name"])
            continue
        head = f"📦 <b>{html.escape(item['name'])}</b>"
        intro = [html.escape(cfg["text"])] if cfg.get("text") else []
        blocks: list[tuple[str, list[dict]]] = []
        if cfg.get("keys") is not None:
            got = [cfg["keys"].pop(0) for _ in range(min(item["qty"], len(cfg["keys"])))]
            record_issued(cfg, got)
            for idx, entry in enumerate(got, 1):
                if isinstance(entry, dict):
                    fields = account_fields(entry)
                    title = f"👤 <b>Аккаунт №{idx}</b>" if len(got) > 1 else "👤 <b>Данные аккаунта</b>"
                    lines = [title] + [f"{html.escape(lbl)}: <code>{html.escape(val)}</code>" for lbl, val in fields]
                    creds = [{"label": lbl if len(got) == 1 else f"{lbl} #{idx}", "value": val} for lbl, val in fields]
                    blocks.append(("\n".join(lines), creds))
                else:
                    val = str(entry)
                    blocks.append((f"🔑 <code>{html.escape(val)}</code>", [{"label": item["name"] if len(got) == 1 else f"Ключ #{idx}", "value": val}]))
            if len(got) < item["qty"]:
                manual.append(f"{item['name']}: не хватило позиций ({item['qty'] - len(got)})")

        files = cfg.get("files", [])
        if intro or blocks or files:
            cur_lines = [head, *intro]
            cur_creds: list[dict] = []
            cur_len = len("\n\n".join(cur_lines))
            if not blocks:
                parts.append({"t": "text", "v": "\n\n".join(cur_lines)})
            else:
                for btext, bcreds in blocks:
                    add_len = len(btext) + 2
                    if cur_lines and cur_len + add_len > 3400 and cur_creds:
                        parts.append({"t": "text", "v": "\n\n".join(cur_lines), "creds": cur_creds})
                        cur_lines = [head + " (продолжение)", btext]
                        cur_creds = list(bcreds)
                        cur_len = len("\n\n".join(cur_lines))
                    else:
                        cur_lines.append(btext)
                        cur_creds.extend(bcreds)
                        cur_len += add_len
                parts.append({"t": "text", "v": "\n\n".join(cur_lines), **({"creds": cur_creds} if cur_creds else {})})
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
    pcode = order.get("promo")
    if pcode and pcode in promos:
        promos[pcode]["used"] = int(promos[pcode].get("used", 0)) + 1
        save_promos()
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
        u = verify_init_data(str(body.get("initData", "")))
        if u:
            touch_user(u)
        return u, body
    except Exception:
        return None, {}


def own_order(body: dict, user: dict) -> dict | None:
    order = orders.get(str(body.get("id", "")))
    return order if order and order["user_id"] == user["id"] else None


async def api_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "payments": PLATEGA_ON or CRYPTO_ON or stars_enabled(),
                              "stars": stars_enabled(), "platega": PLATEGA_ON, "crypto": CRYPTO_ON})


async def api_promo(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    catalog, _ = await read_catalog()
    try:
        _, subtotal, items = build_order(body, catalog)
    except OutOfStock as e:
        return json_error(f"«{e}» закончился или осталось меньше, чем в корзине.")
    except (ValueError, KeyError, TypeError, OverflowError):
        return json_error("Не удалось прочитать корзину.")
    try:
        code, discount, final_total, label = apply_promo(str(body.get("code", "")), subtotal)
    except PromoError as e:
        return json_error(str(e), 400)
    return web.json_response({"code": code, "discount": discount, "total": final_total, "label": label,
                              "stars": stars_total(items, final_total=final_total, subtotal=subtotal)})


async def api_order(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    catalog, _ = await read_catalog()
    try:
        text, subtotal, items = build_order(body, catalog)
        text, total, discount, stars, promo_code = apply_order_promo(
            text, subtotal, items, str(body.get("promo", "")), catalog["currency"]
        )
    except OutOfStock as e:
        return json_error(f"«{e}» закончился или осталось меньше, чем в корзине.")
    except PromoError as e:
        return json_error(str(e), 400)
    except (ValueError, KeyError, TypeError, OverflowError):
        return json_error("Не удалось прочитать корзину. Обновите магазин и попробуйте ещё раз.")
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
                        "promo": promo_code, "discount": discount,
                        "status": "pending", "created": time.time(), "pay": []}
    save_orders()
    return web.json_response({"id": order_id, "total": total, "stars": stars, "discount": discount, "promo": promo_code,
                              "methods": [{"key": k, "label": label} for k, label in methods_for(orders[order_id])]})


async def api_pay(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    order, method = own_order(body, user), str(body.get("method", ""))
    if not order or order["status"] != "pending" or method not in dict(methods_for(order)):
        return json_error("Заказ не найден или уже закрыт.", 404)
    short = ensure_order_reserve(order)
    if short:
        return json_error(f"К сожалению, «{short}» уже закончился. Оформите новый заказ.", 409)
    buyer = SimpleNamespace(id=user["id"], username=user.get("username"),
                            full_name=" ".join(filter(None, [user.get("first_name"), user.get("last_name")])))
    try:
        if method == "stars":
            return web.json_response({"url": await stars_link(STATE["bot"], order), "kind": "invoice"})
        url = await create_payment(order, method, buyer)
    except Exception as e:
        logging.exception("Не удалось создать счёт для заказа %s (%s)", order["id"], method)
        await alert_admin(f"create:{method}", f"Не создался счёт {method} для заказа №{order['id']}: {e}")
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
               "creds": [c for p in delivered if p["t"] == "text" for c in p.get("creds", [])],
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
    return web.json_response({pid: available_stock(pid) for pid, cfg in delivery.items() if cfg.get("keys") is not None})


async def api_cancel(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    order = own_order(body, user)
    if not order or order["status"] != "pending":
        return json_error("Заказ не найден или уже закрыт.", 404)
    async with order_lock(order["id"]):
        if order["status"] != "pending":
            return json_error("Заказ уже закрыт.", 409)
        order["status"] = "cancelled"
        save_orders()
    return web.json_response({"ok": True})


async def start_api() -> None:
    app = web.Application(middlewares=[cors], client_max_size=64 * 1024)
    app.add_routes([web.get("/api/health", api_health), web.post("/api/promo", api_promo),
                    web.post("/api/order", api_order),
                    web.post("/api/pay", api_pay), web.post("/api/status", api_status),
                    web.post("/api/cancel", api_cancel),
                    web.get("/api/stock", api_stock),
                    web.post("/api/hook/{secret}/{kind}", api_hook),
                    web.post("/api/my", api_my), web.post("/api/resend", api_resend)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", API_PORT).start()
        logging.info("API мини-аппа слушает 127.0.0.1:%s", API_PORT)
    except OSError as e:
        STATE["api_error"] = f"Не удалось запустить API на порту {API_PORT}: {e}"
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
    details = State()
    picture = State()


class AddPhoto(StatesGroup):
    wait = State()


class Broadcast(StatesGroup):
    wait = State()


class AccountsWait(StatesGroup):
    wait = State()


@admin.message(Command("admin"))
async def admin_help(message: Message) -> None:
    await message.answer(
        "<b>Админ-панель</b>\n"
        "/products — список товаров, id и остатки\n"
        "/orders — последние заказы и оплаты\n"
        "/order <code>номер</code> — подробности заказа\n"
        "/stats — выручка и популярные товары\n"
        "/accounts — аккаунты (логин/пароль) и загрузка таблиц .xlsx/.csv\n"
        "/template — скачать шаблон Excel (.xlsx) для аккаунтов\n"
        "/delivery — что выдаётся после оплаты; <code>/delivery id текст</code> задаёт текст\n"
        "/keys <code>id</code> — добавить ключи или строки <code>логин:пароль</code>\n"
        "/file <code>id</code> — прикрепить общий файл к товару\n"
        "/refund <code>номер</code> — отметить возврат\n"
        "/promo — промокоды и скидки\n"
        "/broadcast — рассылка пользователям бота\n"
        "/backup — скачать резервную копию базы и ключей\n"
        "/starsrate <code>курс</code> — курс ⭐ и вкл/выкл Stars\n"
        "/webhooks — адреса для мгновенного подтверждения оплаты\n"
        "/add — добавить товар\n"
        "/price <code>id цена</code> — изменить цену\n"
        "/edit <code>id поле значение</code> — изменить товар (название, описание, подробно, категория, эмодзи, цена, звёзды)\n"
        "/photo <code>id</code> — сменить или убрать фото товара\n"
        "/delete <code>id</code> — удалить товар\n"
        "/shopname <code>название</code> — название магазина\n"
        "/banner — настроить верхний баннер витрины\n"
        "/caticon <code>категория иконка</code> — иконка категории (эмодзи или фото)\n"
        "/cancel — отменить текущее действие"
    )


@admin.message(Command("products"))
async def list_products(message: Message) -> None:
    catalog, _ = await read_catalog()
    lines = []
    for p in catalog["products"]:
        st = stock_of(p["id"])
        st_lbl = " · ∞" if st is None else (f" · 📦 {st} шт." if st > 0 else " · ❌ 0 шт.")
        lines.append(f"<code>{p['id']}</code> · {html.escape(p['name'])} · {p['price']} {catalog['currency']}{st_lbl}")
    await message.answer("\n".join(lines) or "Товаров нет. Добавьте: /add")


@admin.message(Command("orders"))
async def list_orders(message: Message) -> None:
    icons = {"paid": "✅", "pending": "⏳", "expired": "❌", "refunded": "↩️"}
    recent = sorted(orders.values(), key=lambda o: o["created"], reverse=True)[:10]
    lines = []
    for o in recent:
        amt = f"{o.get('stars', 0)} ⭐" if o.get("paid_via") == "stars" else f"{o['total']} {PAY_SIGN}"
        items = ", ".join(f"{i['name']} ×{i['qty']}" for i in o.get("items", []))[:45]
        buyer = plain(o.get("who", "")).split(" (ID")[0].strip()
        who_part = f" · {html.escape(buyer)}" if buyer else ""
        items_part = f" · {html.escape(items)}" if items else ""
        lines.append(f"{icons.get(o['status'], '•')} <code>{o['id']}</code> · {amt}{who_part}{items_part} · "
                     f"{time.strftime('%d.%m %H:%M', time.localtime(o['created']))}")
    await message.answer(("\n".join(lines) + "\n\nПодробности заказа: <code>/order номер</code>") if lines else "Заказов с оплатой пока нет.")


@admin.message(Command("order"))
async def order_details(message: Message, command: CommandObject) -> None:
    oid = (command.args or "").strip().lstrip("№")
    o = orders.get(oid)
    if not o:
        await message.answer("Формат: <code>/order номер</code>. Список заказов: /orders")
        return
    names = {"paid": "✅ оплачен", "pending": "⏳ ждёт оплаты", "expired": "❌ закрыт", "refunded": "↩️ возврат"}
    via = METHOD_LABELS.get(o.get("paid_via", ""), o.get("paid_via", ""))
    via_str = f" ({via})" if via else ""
    amt = f"{o.get('stars', 0)} ⭐" if o.get("paid_via") == "stars" else f"{o['total']} {PAY_SIGN}"
    dt = time.strftime("%d.%m.%Y %H:%M", time.localtime(o.get("paid_at", o["created"])))
    dlv = len(o.get("delivered") or [])
    await message.answer(
        f"🧾 <b>Заказ №{o['id']}</b> — {names.get(o['status'], o['status'])}{via_str}\n"
        f"Сумма: <b>{amt}</b> · {dt}\n"
        f"Покупатель: {o.get('who', '—')}\n\n"
        f"{o.get('text', '')}\n\n"
        f"Выдача: {'отправлено (' + str(dlv) + ' сообщ.)' if dlv else 'нет / вручную'}"
    )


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
    await message.answer(stats_text() + f"\n👥 Пользователей в базе: {len(users)} (подписаны: {sum(1 for u in users.values() if not u.get('unsub'))})")


@admin.message(Command("backup"))
async def cmd_backup(message: Message, bot: Bot) -> None:
    try:
        ok = await send_backup(bot, message.from_user.id, "🗄 Резервная копия базы, ключей и настроек")
    except Exception as e:
        await message.answer(f"Не удалось собрать бэкап: {html.escape(str(e))}")
        return
    if not ok:
        await message.answer("Файлов базы пока нет.")


@admin.message(Command("promo"))
async def cmd_promo(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if not parts:
        lines = []
        now = time.time()
        for code, p in sorted(promos.items()):
            lbl = f"-{p['value']}%" if p["kind"] == "pct" else f"-{p['value']} {PAY_SIGN}"
            lim = f"{p.get('used', 0)}/{p['limit']}" if p.get("limit") else f"{p.get('used', 0)}/∞"
            exp = f" · до {time.strftime('%d.%m', time.localtime(p['expires']))}" if p.get("expires") else ""
            dead = " (истёк)" if p.get("expires") and now >= p["expires"] else ""
            lines.append(f"<code>{html.escape(code)}</code> · {lbl} · исп: {lim}{exp}{dead}")
        await message.answer(
            ("🎟 <b>Промокоды</b>\n\n" + "\n".join(lines) if lines else "Промокодов пока нет.") +
            "\n\nСоздать: <code>/promo SALE10 10% [лимит [дней]]</code>\n"
            "Скидка в ₽: <code>/promo GIFT 300 [лимит [дней]]</code>\n"
            "Удалить: <code>/promo del SALE10</code>"
        )
        return
    if parts[0].lower() in ("del", "delete", "-") and len(parts) >= 2:
        code = parts[1].upper()
        if promos.pop(code, None) is None:
            await message.answer("Промокод не найден.")
            return
        save_promos()
        await message.answer(f"🗑 Промокод <code>{html.escape(code)}</code> удалён.")
        return
    if len(parts) < 2:
        await message.answer("Формат: <code>/promo КОД 10% [лимит [дней]]</code> или <code>/promo del КОД</code>")
        return
    code = re.sub(r"[^A-Z0-9_-]", "", parts[0].upper())[:24]
    raw_val = parts[1].strip()
    is_pct = raw_val.endswith("%")
    num_str = raw_val[:-1] if is_pct else raw_val
    if not code or not num_str.isdigit():
        await message.answer("Укажите код латиницей/цифрами и скидку, например: <code>/promo SALE10 10% 50 7</code>")
        return
    val = int(num_str)
    if (is_pct and not 1 <= val <= 99) or (not is_pct and val < 1):
        await message.answer("Процент должен быть от 1% до 99%, сумма в ₽ — от 1.")
        return
    limit = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
    days = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
    expires = time.time() + days * 86400 if days > 0 else 0
    promos[code] = {"code": code, "kind": "pct" if is_pct else "fix", "value": val,
                    "limit": limit, "used": 0, "expires": expires, "min_total": 0}
    save_promos()
    lbl = f"-{val}%" if is_pct else f"-{val} {PAY_SIGN}"
    await message.answer(
        f"✅ Промокод <code>{code}</code> создан: {lbl}" +
        (f", лимит {limit}" if limit else ", без лимита") +
        (f", на {days} дн." if days else "") + "."
    )


@admin.message(Command("broadcast"))
async def broadcast_start(message: Message, state: FSMContext) -> None:
    active = sum(1 for u in users.values() if not u.get("unsub"))
    if not active:
        await message.answer("Активных получателей пока нет (база пополняется, когда пользователи открывают бота или Mini App).")
        return
    await state.set_state(Broadcast.wait)
    await message.answer(f"Пришлите сообщение для рассылки (текст, фото или файл). Отмена: /cancel\n\nАктивных получателей: <b>{active}</b>")


@admin.message(Broadcast.wait)
async def broadcast_preview(message: Message, state: FSMContext) -> None:
    payload = None
    if message.text:
        payload = {"kind": "text", "text": message.text}
    elif message.photo:
        payload = {"kind": "photo", "file_id": message.photo[-1].file_id, "caption": message.caption or ""}
    elif message.document:
        payload = {"kind": "doc", "file_id": message.document.file_id, "caption": message.caption or ""}
    if not payload:
        await message.answer("Поддерживаются текст, фото или файл документом. Отмена: /cancel")
        return
    await state.update_data(bc=payload)
    active = sum(1 for u in users.values() if not u.get("unsub"))
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"✅ Отправить ({active})", callback_data="bc:send"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="bc:cancel"),
    ]])
    await message.answer("Подтвердите запуск рассылки (к ней автоматически добавится кнопка отписки):", reply_markup=kb)


async def run_broadcast(bot: Bot, payload: dict) -> None:
    targets = [u["id"] for u in list(users.values()) if not u.get("unsub")]
    unsub_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔕 Отписаться от рассылки", callback_data="unsub:1")]])
    ok, fail = 0, 0
    for uid in targets:
        try:
            if payload["kind"] == "text":
                await bot.send_message(uid, html.escape(payload["text"]), reply_markup=unsub_kb)
            elif payload["kind"] == "photo":
                cap = html.escape(payload["caption"])[:1000] or None
                await bot.send_photo(uid, payload["file_id"], caption=cap, reply_markup=unsub_kb)
            else:
                cap = html.escape(payload["caption"])[:1000] or None
                await bot.send_document(uid, payload["file_id"], caption=cap, reply_markup=unsub_kb)
            ok += 1
        except Exception as e:
            retry = getattr(e, "retry_after", None)
            if retry:
                await asyncio.sleep(float(retry) + 0.5)
                try:
                    if payload["kind"] == "text":
                        await bot.send_message(uid, html.escape(payload["text"]), reply_markup=unsub_kb)
                    elif payload["kind"] == "photo":
                        cap = html.escape(payload["caption"])[:1000] or None
                        await bot.send_photo(uid, payload["file_id"], caption=cap, reply_markup=unsub_kb)
                    else:
                        cap = html.escape(payload["caption"])[:1000] or None
                        await bot.send_document(uid, payload["file_id"], caption=cap, reply_markup=unsub_kb)
                    ok += 1
                    continue
                except Exception:
                    pass
            fail += 1
            if "forbidden" in str(e).lower() or "blocked" in str(e).lower():
                if str(uid) in users:
                    users[str(uid)]["unsub"] = True
                    save_users()
        await asyncio.sleep(0.05)
    try:
        await bot.send_message(ADMIN_ID, f"📢 Рассылка завершена: доставлено <b>{ok}</b>, не доставлено/заблокировали <b>{fail}</b>.")
    except Exception:
        logging.exception("Не удалось отправить отчёт о рассылке")


@admin.callback_query(F.data.startswith("bc:"))
async def broadcast_confirm(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    action = call.data.split(":", 1)[1]
    data = await state.get_data()
    await state.clear()
    await call.answer()
    if action != "send" or not data.get("bc"):
        await call.message.edit_text("Рассылка отменена.")
        return
    await call.message.edit_text("📢 Рассылка запущена в фоне, отчёт придёт по завершении.")
    task = asyncio.create_task(run_broadcast(bot, data["bc"]))
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)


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
                what.append(f"аккаунтов/ключей: {len(cfg['keys'])}")
            if cfg.get("files"):
                what.append(f"файлов: {len(cfg['files'])}")
            lines.append(f"<code>{pid}</code> · {html.escape(product['name'])} · {', '.join(what) or 'не настроено, выдаёте вручную'}")
        await message.answer("\n".join(lines) + "\n\n/delivery id текст · /accounts id · /keys id · /file id")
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


def _mask_secret(val: str) -> str:
    s = str(val or "")
    if len(s) <= 2:
        return "***"
    if len(s) <= 5:
        return s[0] + "***"
    return s[:2] + "***" + s[-1]


def _commit_import(grouped: dict[str, list], unknown: dict[str, int], catalog: dict) -> str:
    by_id = {p["id"]: p for p in catalog.get("products", [])}
    lines = []
    total_added, total_dupes = 0, 0
    for pid, entries in grouped.items():
        if pid not in by_id:
            continue
        added, dupes = add_accounts_to_product(pid, entries)
        total_added += added
        total_dupes += dupes
        pname = html.escape(by_id[pid]["name"])
        left = stock_of(pid)
        dup_note = f", дублей/уже выдано: {dupes}" if dupes else ""
        lines.append(f"• <b>{pname}</b> (<code>{pid}</code>): +{added}{dup_note} → всего {left} шт.")
    head = f"✅ <b>Загружено аккаунтов: {total_added}</b>" + (f" (пропущено дублей: {total_dupes})" if total_dupes else "")
    body = "\n".join(lines) if lines else "Новых уникальных аккаунтов не найдено."
    if unknown:
        unk = ", ".join(f"{html.escape(k)} ({v})" for k, v in list(unknown.items())[:10])
        body += f"\n\n⚠️ Не найдены в каталоге (пропущены): {unk}"
    return f"{head}\n\n{body}"


async def _download_doc(message: Message, bot: Bot) -> bytes:
    doc = message.document
    if not doc:
        raise ValueError("Файл не найден.")
    if doc.file_size and doc.file_size > MAX_IMPORT_BYTES:
        raise ValueError("Файл слишком большой (максимум 5 МБ).")
    file = await bot.get_file(doc.file_id)
    buffer = await bot.download_file(file.file_path)
    return buffer.read()


def _store_pending_import(payload: dict) -> str:
    now = time.time()
    for k in [k for k, v in PENDING_IMPORTS.items() if now - v.get("ts", 0) > 1800]:
        del PENDING_IMPORTS[k]
    tok = secrets.token_hex(4)
    PENDING_IMPORTS[tok] = {**payload, "ts": now}
    return tok


async def _handle_table_import(message: Message, bot: Bot, target_pid: str | None = None, auto_commit: bool = False) -> None:
    doc = message.document
    fname = doc.file_name or "accounts.xlsx"
    try:
        raw = await _download_doc(message, bot)
        catalog, _ = await read_catalog()
        grouped, unassigned, unknown = parse_accounts_upload(fname, raw, catalog, target_pid=target_pid)
    except Exception as e:
        await message.answer(f"Не удалось прочитать таблицу «{html.escape(fname)}»: {html.escape(str(e))}")
        return

    if target_pid:
        if not grouped.get(target_pid):
            await message.answer("В файле не найдено ни одного аккаунта. Проверьте колонки или скачайте шаблон: /template")
            return
        await message.answer(_commit_import(grouped, unknown, catalog))
        return

    if grouped and auto_commit and not unassigned:
        await message.answer(_commit_import(grouped, unknown, catalog))
        return

    by_id = {p["id"]: p for p in catalog.get("products", [])}
    if grouped:
        tok = _store_pending_import({"mode": "grouped", "grouped": grouped, "unknown": unknown})
        lines = []
        total_n = 0
        for pid, items in grouped.items():
            total_n += len(items)
            cfg = delivery.get(pid, {})
            existing = {account_hash(x) for x in (cfg.get("keys") or [])} | set(cfg.get("issued", []))
            fresh = sum(1 for x in items if account_fields(x) and account_hash(x) not in existing)
            dupes = len(items) - fresh
            dup_s = f" (дублей: {dupes})" if dupes else ""
            lines.append(f"• <b>{html.escape(by_id[pid]['name'])}</b> (<code>{pid}</code>): +{fresh} новых{dup_s}")
        msg = f"📊 <b>Таблица {html.escape(fname)}</b>\n\n" + "\n".join(lines)
        if unknown:
            unk = ", ".join(f"{html.escape(k)} ({v})" for k, v in list(unknown.items())[:8])
            msg += f"\n\n⚠️ Не найдены в каталоге (пропущены): {unk}"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"✅ Загрузить ({total_n} строк)", callback_data=f"imp:go:{tok}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"imp:cancel:{tok}"),
        ]])
        await message.answer(msg, reply_markup=kb)
        return

    if unassigned:
        prods = catalog.get("products", [])
        if not prods:
            await message.answer(f"В таблице {len(unassigned)} аккаунтов, но в каталоге пока нет товаров. Добавьте товар через /add и отправьте файл снова.")
            return
        tok = _store_pending_import({"mode": "pick", "unassigned": unassigned, "unknown": unknown})
        rows = [[InlineKeyboardButton(
            text=f"{p['name']} ({stock_of(p['id']) if stock_of(p['id']) is not None else '∞'})",
            callback_data=f"imp:pick:{tok}:{p['id']}"
        )] for p in prods[:20]]
        rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data=f"imp:cancel:{tok}")])
        note = "\n<i>Показаны первые 20 товаров. Для остальных используйте /accounts id.</i>" if len(prods) > 20 else ""
        await message.answer(
            f"📊 В файле <b>{html.escape(fname)}</b> найдено позиций: <b>{len(unassigned)}</b>.\n"
            f"Колонка «Товар» не найдена — выберите товар, куда их загрузить:{note}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return

    hint = ""
    if unknown:
        unk = ", ".join(f"{html.escape(k)} ({v})" for k, v in list(unknown.items())[:8])
        hint = f"\n\nНе найдены товары из таблицы: {unk}\nДобавьте их через /add или укажите точные ID/названия."
    await message.answer(f"В файле <b>{html.escape(fname)}</b> не удалось найти аккаунты.{hint}\nСкачать готовый шаблон: /template")


@admin.message(Command("template"))
async def cmd_template(message: Message, bot: Bot) -> None:
    catalog, _ = await read_catalog()
    raw = build_template_xlsx(catalog)
    await bot.send_document(
        message.from_user.id,
        BufferedInputFile(raw, filename="shablon-akkauntov.xlsx"),
        caption="📋 Шаблон таблицы аккаунтов (.xlsx).\n"
                "Заполните лист «Аккаунты» (ID или точное название товара есть на втором листе «Товары (справка)») "
                "и просто скиньте файл обратно в этот чат.",
    )


@admin.message(Command("accounts", "import"))
async def cmd_accounts(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    catalog, _ = await read_catalog()
    known = {p["id"]: p for p in catalog["products"]}
    args = (command.args or "").strip()
    parts = args.split()

    if message.document:
        target_pid = parts[0] if parts and parts[0] in known else None
        if parts and not target_pid:
            await message.answer("Нет товара с таким id. Список: /products")
            return
        await _handle_table_import(message, bot, target_pid=target_pid, auto_commit=True)
        return

    if not parts:
        lines = []
        for pid, product in known.items():
            cfg = delivery.get(pid, {})
            pool = cfg.get("keys")
            issued = len(cfg.get("issued", []))
            st = "не настроен (ручная выдача)" if pool is None else f"в наличии: <b>{len(pool)}</b> · выдано: {issued}"
            lines.append(f"<code>{pid}</code> · {html.escape(product['name'])} — {st}")
        await message.answer(
            "👤 <b>Аккаунты и загрузка таблиц</b>\n\n"
            + ("\n".join(lines) if lines else "Товаров пока нет. Добавьте первый товар через /add.")
            + "\n\n<b>Как пополнять:</b>\n"
            "1. Скиньте файл <code>.xlsx</code>, <code>.csv</code> или <code>.txt</code> прямо в чат (или после <code>/accounts id</code>).\n"
            "2. В строке можно передавать <code>логин:пароль</code>, либо колонки таблицы.\n\n"
            "Команды:\n"
            "• /template — скачать готовый Excel-шаблон <code>.xlsx</code>\n"
            "• <code>/accounts id</code> — загрузить аккаунты в товар\n"
            "• <code>/accounts id list</code> — посмотреть очередь на выдачу\n"
            "• <code>/accounts id export</code> — выгрузить остаток в Excel\n"
            "• <code>/accounts id clear</code> — обнулить остаток\n"
            "• <code>/accounts id reset</code> — сбросить историю дублей (для тестов)"
        )
        return

    pid = parts[0]
    if pid not in known:
        await message.answer("Нет товара с таким id. Список: /products")
        return
    sub = parts[1].lower() if len(parts) >= 2 else ""

    if sub == "list":
        cfg = delivery.get(pid, {})
        pool = cfg.get("keys")
        issued = len(cfg.get("issued", []))
        if not pool:
            await message.answer(f"У «{html.escape(known[pid]['name'])}» сейчас нет аккаунтов в очереди (выдано всего: {issued}).")
            return
        preview = []
        for i, entry in enumerate(pool[:10], 1):
            fields = account_fields(entry)
            if isinstance(entry, dict) and fields:
                shown = []
                for lbl, val in fields:
                    shown.append(f"{lbl}: <code>{html.escape(_mask_secret(val) if 'пароль' in lbl.lower() else val)}</code>")
                preview.append(f"{i}. " + " · ".join(shown))
            else:
                preview.append(f"{i}. <code>{html.escape(str(entry))}</code>")
        more = f"\n… и ещё {len(pool) - 10} шт." if len(pool) > 10 else ""
        await message.answer(
            f"📦 <b>{html.escape(known[pid]['name'])}</b> — в наличии {len(pool)} шт. (выдано: {issued}):\n\n"
            + "\n".join(preview) + more
        )
        return

    if sub == "export":
        pool = delivery.get(pid, {}).get("keys") or []
        if not pool:
            await message.answer("Остаток пуст — выгружать нечего.")
            return
        extra_cols = []
        for e in pool:
            if isinstance(e, dict):
                for k, _ in (e.get("extra") or []):
                    if k not in extra_cols:
                        extra_cols.append(k)
        rows = [["Товар", "Логин", "Пароль", *extra_cols]]
        for e in pool:
            if isinstance(e, dict):
                emap = dict(e.get("extra") or [])
                rows.append([pid, str(e.get("login") or ""), str(e.get("password") or ""), *[str(emap.get(c, "")) for c in extra_cols]])
            else:
                rows.append([pid, str(e), "", *["" for _ in extra_cols]])
        raw = build_xlsx_bytes([(known[pid]["name"][:31] or "Остаток", rows)])
        await bot.send_document(message.from_user.id, BufferedInputFile(raw, filename=f"ostatok-{pid}.xlsx"),
                                caption=f"📦 Невыданный остаток «{known[pid]['name']}»: {len(pool)} шт.")
        return

    if sub == "clear":
        cfg = delivery.setdefault(pid, {})
        cfg["keys"] = []
        save_delivery()
        await message.answer(f"✅ Остаток товара «{html.escape(known[pid]['name'])}» обнулён (0 шт.).\n"
                             f"Чтобы сделать товар безлимитным (ручная выдача): <code>/keys {pid} clear</code>")
        return

    if sub in ("reset", "clear_history"):
        cfg = delivery.setdefault(pid, {})
        removed = len(cfg.pop("issued", []))
        save_delivery()
        await message.answer(f"🧹 История уже выданных аккаунтов для «{html.escape(known[pid]['name'])}» очищена (было записей: {removed}).")
        return

    # Поддержка /accounts id <строки аккаунтов>
    rest = args[len(pid):].strip()
    if rest and ("\n" in (command.args or "") or any(sep in rest for sep in ACCOUNT_DELIMS)):
        entries = [parse_account_line(ln) for ln in rest.splitlines() if ln.strip()]
        entries = [e for e in entries if e]
        await message.answer(_commit_import({pid: entries}, {}, catalog))
        return

    await state.set_state(AccountsWait.wait)
    await state.update_data(pid=pid)
    await message.answer(
        f"Пришлите файл <code>.xlsx</code>, <code>.csv</code> или <code>.txt</code> со списком аккаунтов "
        f"для «<b>{html.escape(known[pid]['name'])}</b>» — либо вставьте строки сюда в формате:\n"
        "<code>логин:пароль</code> (по одной строке на аккаунт).\n\nОтмена: /cancel"
    )


@admin.message(AccountsWait.wait, F.document)
async def accounts_wait_doc(message: Message, state: FSMContext, bot: Bot) -> None:
    pid = (await state.get_data()).get("pid")
    await state.clear()
    await _handle_table_import(message, bot, target_pid=pid, auto_commit=True)


@admin.message(AccountsWait.wait, F.text)
async def accounts_wait_text(message: Message, state: FSMContext) -> None:
    if message.text.startswith("/"):
        await message.answer("Сейчас ожидается список аккаунтов или файл. Отмена: /cancel")
        return
    pid = (await state.get_data()).get("pid")
    await state.clear()
    entries = [parse_account_line(ln) for ln in message.text.splitlines() if ln.strip()]
    entries = [e for e in entries if e]
    if not entries:
        await message.answer("Не нашёл ни одной строки.")
        return
    catalog, _ = await read_catalog()
    await message.answer(_commit_import({pid: entries}, {}, catalog))


@admin.message(AccountsWait.wait)
async def accounts_wait_invalid(message: Message) -> None:
    await message.answer("Нужен файл (.xlsx, .csv, .txt) или текст со строками аккаунтов. Отмена: /cancel")


@admin.callback_query(F.data.startswith("imp:"))
async def import_callback(call: CallbackQuery) -> None:
    parts = call.data.split(":", 3)
    action, tok = parts[1], parts[2]
    data = PENDING_IMPORTS.pop(tok, None)
    await call.answer()
    if action == "cancel" or not data:
        await call.message.edit_text("Загрузка таблицы отменена." if action == "cancel" else "Данные устарели, отправьте файл заново.")
        return
    catalog, _ = await read_catalog()
    if action == "go" and data.get("mode") == "grouped":
        report = _commit_import(data["grouped"], data.get("unknown", {}), catalog)
        await call.message.edit_text(report)
        return
    if action == "pick" and len(parts) == 4 and data.get("mode") == "pick":
        pid = parts[3]
        if pid not in {p["id"] for p in catalog.get("products", [])}:
            await call.message.edit_text("Товар больше не найден в каталоге.")
            return
        report = _commit_import({pid: data["unassigned"]}, data.get("unknown", {}), catalog)
        await call.message.edit_text(report)
        return
    await call.message.edit_text("Не удалось обработать выбор.")


@admin.message(Command("keys"))
async def cmd_keys(message: Message, command: CommandObject, bot: Bot) -> None:
    raw_args = (command.args or "").strip()
    if message.document:
        pid = raw_args.split()[0] if raw_args else ""
        catalog, _ = await read_catalog()
        if pid not in {p["id"] for p in catalog["products"]}:
            await message.answer("Укажите id товара в подписи к файлу, например: <code>/keys id</code>")
            return
        await _handle_table_import(message, bot, target_pid=pid, auto_commit=True)
        return
    lines = [line.strip() for line in (command.args or "").splitlines() if line.strip()]
    if not lines:
        await message.answer("Формат:\n/keys id\nключ1 (или логин:пароль)\nключ2\nОчистить: /keys id clear\n"
                             "Для таблиц Excel/CSV удобнее: /accounts или просто скиньте файл в чат.")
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
        save_delivery()
        await message.answer("✅ Ключи/аккаунты убраны (товар без ограничения по остатку).")
        return
    entries = [parse_account_line(k) for k in keys]
    entries = [e for e in entries if e]
    added, dupes = add_accounts_to_product(pid, entries)
    left = stock_of(pid)
    dup_note = f" Пропущено дублей/уже выданных: {dupes}." if dupes else ""
    await message.answer(f"✅ Добавлено: {added}.{dup_note} Всего в наличии: {left}. Они хранятся только на сервере.")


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
    catalog, sha = await read_catalog(force=True)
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
    catalog, sha = await read_catalog(force=True)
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
    old_img = product.get("image", "")
    if old_img.startswith("images/"):
        try:
            await delete_file(old_img, f"Удалено фото: {product['name']}")
        except Exception:
            logging.exception("Не удалось удалить фото %s из GitHub", old_img)
    if pid in delivery:
        delivery.pop(pid, None)
        save_delivery()
    await message.answer(f"🗑 Удалено: {html.escape(product['name'])}")


@admin.message(Command("photo"))
async def photo_start(message: Message, command: CommandObject, state: FSMContext) -> None:
    parts = (command.args or "").split()
    catalog, _ = await read_catalog()
    product = next((p for p in catalog["products"] if parts and p["id"] == parts[0]), None)
    if not product:
        await message.answer("Формат: <code>/photo id</code> (после этого пришлите фото). Убрать фото: <code>/photo id clear</code>")
        return
    if parts[1:] in (["clear"], ["-"]):
        catalog, sha = await read_catalog(force=True)
        product = next((p for p in catalog["products"] if p["id"] == parts[0]), None)
        if not product:
            await message.answer("Товар не найден.")
            return
        old_img = product.get("image", "")
        product["image"] = ""
        try:
            await save_catalog(catalog, sha, f"Убрано фото: {product['name']}")
        except Exception as e:
            await message.answer(f"Не сохранилось: {html.escape(str(e))}")
            return
        if old_img.startswith("images/"):
            try:
                await delete_file(old_img, f"Удалено фото: {product['name']}")
            except Exception:
                logging.exception("Не удалось удалить старое фото %s", old_img)
        await message.answer(f"✅ Фото убрано у товара «{html.escape(product['name'])}».")
        return
    await state.set_state(AddPhoto.wait)
    await state.update_data(pid=parts[0])
    await message.answer(f"Пришлите новое фото для «{html.escape(product['name'])}» (или эмодзи, или /skip чтобы убрать фото). Отмена: /cancel")


@admin.message(AddPhoto.wait, Command("skip"))
@admin.message(AddPhoto.wait, F.photo | F.text)
async def photo_finish(message: Message, state: FSMContext, bot: Bot) -> None:
    pid = (await state.get_data())["pid"]
    new_img, old_img = "", ""
    try:
        catalog, sha = await read_catalog(force=True)
        product = next((p for p in catalog["products"] if p["id"] == pid), None)
        if not product:
            await state.clear()
            await message.answer("Товар не найден.")
            return
        old_img = product.get("image", "")
        if message.photo:
            file = await bot.get_file(message.photo[-1].file_id)
            buffer = await bot.download_file(file.file_path)
            new_img = f"images/{pid}-{secrets.token_hex(2)}.jpg"
            await put_file(new_img, buffer.read(), f"Фото: {product['name']}")
            product["image"] = new_img
        elif message.text and message.text.startswith("/"):
            product["image"] = ""
        elif message.text:
            product["image"] = ""
            product["emoji"] = message.text.strip()[:8]
        await save_catalog(catalog, sha, f"Обновлено фото: {product['name']}")
    except Exception as e:
        logging.exception("Не удалось обновить фото")
        if new_img:
            try:
                await delete_file(new_img, "Откат фото после ошибки")
            except Exception:
                pass
        await message.answer(f"Не сохранилось: {html.escape(str(e))}\nПришлите фото ещё раз или /cancel")
        return
    if old_img.startswith("images/") and old_img != product.get("image"):
        try:
            await delete_file(old_img, f"Удалено старое фото: {product['name']}")
        except Exception:
            logging.exception("Не удалось удалить старое фото %s", old_img)
    await state.clear()
    await message.answer(f"✅ Обновлено: «{html.escape(product['name'])}». В магазине появится через 1–2 минуты.")


@admin.message(AddPhoto.wait)
async def photo_invalid(message: Message) -> None:
    await message.answer("Пришлите фото или эмодзи. Убрать фото: /skip, отмена: /cancel")


@admin.message(Command("shopname"))
async def cmd_shopname(message: Message, command: CommandObject) -> None:
    name = (command.args or "").strip()[:40]
    if not name:
        catalog, _ = await read_catalog()
        await message.answer(f"Текущее название: <b>{html.escape(catalog['shop_name'])}</b>\nИзменить: <code>/shopname Новое название</code>")
        return
    catalog, sha = await read_catalog(force=True)
    catalog["shop_name"] = name
    try:
        await save_catalog(catalog, sha, f"Название магазина: {name}")
    except Exception as e:
        await message.answer(f"Не сохранилось: {html.escape(str(e))}")
        return
    await message.answer(f"✅ Название магазина: <b>{html.escape(name)}</b>.")


@admin.message(Command("banner"))
async def cmd_banner(message: Message, command: CommandObject, bot: Bot) -> None:
    arg = (command.args or "").strip()
    if not arg and not message.photo:
        catalog, _ = await read_catalog()
        b = catalog.get("banner") or {}
        cur = f"<b>{html.escape(b.get('title', ''))}</b> — {html.escape(b.get('text', ''))}" if b.get("title") else "автоматический (лучший товар категории)"
        await message.answer(
            f"Текущий баннер: {cur}\n\n"
            "Задать текст: <code>/banner Заголовок | Подзаголовок | Кнопка | Эмодзи</code>\n"
            "Можно прикрепить фото с подписью <code>/banner Заголовок | Подзаголовок | Кнопка</code>\n"
            "Вернуть авто-баннер: <code>/banner off</code>"
        )
        return
    catalog, sha = await read_catalog(force=True)
    old_img = (catalog.get("banner") or {}).get("image", "")
    if arg.lower() in ("off", "clear", "-"):
        catalog.pop("banner", None)
        try:
            await save_catalog(catalog, sha, "Сброс баннера")
        except Exception as e:
            await message.answer(f"Не сохранилось: {html.escape(str(e))}")
            return
        if old_img.startswith("images/"):
            try:
                await delete_file(old_img, "Удалена картинка баннера")
            except Exception:
                pass
        await message.answer("✅ Включён автоматический баннер.")
        return
    parts = [p.strip() for p in arg.split("|")]
    title = (parts[0] if parts else "")[:60] or catalog["shop_name"]
    banner = {"title": title, "text": (parts[1] if len(parts) > 1 else "")[:140],
              "button": (parts[2] if len(parts) > 2 else "")[:24] or "Выбрать →",
              "icon": (parts[3] if len(parts) > 3 else "")[:8] or "🔥"}
    new_img = ""
    try:
        if message.photo:
            file = await bot.get_file(message.photo[-1].file_id)
            buffer = await bot.download_file(file.file_path)
            new_img = f"images/banner-{secrets.token_hex(2)}.jpg"
            await put_file(new_img, buffer.read(), "Картинка баннера")
            banner["image"] = new_img
        elif old_img:
            banner["image"] = old_img
        catalog["banner"] = banner
        await save_catalog(catalog, sha, f"Баннер: {title}")
    except Exception as e:
        if new_img:
            try:
                await delete_file(new_img, "Откат картинки баннера")
            except Exception:
                pass
        await message.answer(f"Не сохранилось: {html.escape(str(e))}")
        return
    if new_img and old_img.startswith("images/") and old_img != new_img:
        try:
            await delete_file(old_img, "Удалена старая картинка баннера")
        except Exception:
            pass
    await message.answer("✅ Баннер обновлён. Появится в магазине через 1–2 минуты.")


@admin.message(Command("caticon"))
async def cmd_caticon(message: Message, command: CommandObject, bot: Bot) -> None:
    arg = (command.args or "").strip()
    catalog, sha = await read_catalog(force=True)
    cats = sorted({p["category"] for p in catalog["products"]})
    if not arg:
        await message.answer(
            "Формат:\n<code>/caticon Категория 🔑</code>\n"
            "Или отправьте фото с подписью <code>/caticon Категория</code>\n"
            "Сбросить: <code>/caticon Категория -</code>\n\n"
            f"Категории: {html.escape(', '.join(cats) or 'пока нет')}"
        )
        return
    if message.photo:
        cat, val = arg[:30], ""
    else:
        parts = arg.rsplit(maxsplit=1)
        if len(parts) != 2:
            await message.answer("Укажите категорию и эмодзи/ссылку, например: <code>/caticon Подписки 🔑</code>")
            return
        cat, val = parts[0].strip()[:30], parts[1].strip()
    icons = catalog.setdefault("category_icons", {})
    old_val = icons.get(cat, "")
    new_img = ""
    try:
        if message.photo:
            file = await bot.get_file(message.photo[-1].file_id)
            buffer = await bot.download_file(file.file_path)
            new_img = f"images/cat-{secrets.token_hex(3)}.jpg"
            await put_file(new_img, buffer.read(), f"Иконка категории: {cat}")
            icons[cat] = new_img
        elif val == "-":
            icons.pop(cat, None)
        else:
            icons[cat] = val[:200]
        await save_catalog(catalog, sha, f"Иконка категории: {cat}")
    except Exception as e:
        if new_img:
            try:
                await delete_file(new_img, "Откат иконки категории")
            except Exception:
                pass
        await message.answer(f"Не сохранилось: {html.escape(str(e))}")
        return
    if old_val.startswith("images/") and old_val != icons.get(cat, ""):
        try:
            await delete_file(old_val, f"Удалена старая иконка: {cat}")
        except Exception:
            pass
    await message.answer(f"✅ Иконка категории «{html.escape(cat)}» обновлена.")


EDIT_FIELDS = {"название": ("name", 60), "описание": ("description", 120),
               "категория": ("category", 30), "эмодзи": ("emoji", 8), "цена": ("price", 0), "звёзды": ("stars", 0), "подробно": ("details", 600)}


@admin.message(Command("edit"))
async def edit_product(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split(maxsplit=2)
    if len(parts) != 3 or parts[1].lower() not in EDIT_FIELDS:
        await message.answer("Формат: /edit id поле значение\n"
                             "Поля: название, описание, подробно, категория, эмодзи, цена, звёзды\n"
                             "Убрать «подробно» или «звёзды»: поставьте <code>-</code>\n"
                             "Сменить фото: <code>/photo id</code>")
        return
    pid, field, value = parts
    key, limit = EDIT_FIELDS[field.lower()]
    value = value.strip()
    catalog, sha = await read_catalog(force=True)
    product = next((p for p in catalog["products"] if p["id"] == pid), None)
    if not product:
        await message.answer("Нет товара с таким id. Список: /products")
        return
    if key == "stars" and value in ("-", "0"):
        product.pop("stars", None)
        shown = "авто (по курсу)"
    elif key == "details" and value == "-":
        product.pop("details", None)
        shown = "убрано"
    elif key in ("price", "stars"):
        if not value.isdigit():
            await message.answer("Нужно целое число, например 1500")
            return
        product[key] = int(value)
        shown = str(product[key])
    else:
        product[key] = value[:limit]
        shown = str(product[key])
    try:
        await save_catalog(catalog, sha, f"Изменён товар: {product['name']} ({field})")
    except Exception as e:
        await message.answer(f"Не сохранилось: {html.escape(str(e))}")
        return
    await message.answer(f"✅ Сохранено: {html.escape(product['name'])}, {field} → {html.escape(shown)}")


@admin.message(Command("add"))
async def add_start(message: Message, state: FSMContext) -> None:
    await state.set_state(Add.name)
    await message.answer("Название товара? (отмена: /cancel)")


@admin.message(Add.name, F.text)
async def add_name(message: Message, state: FSMContext) -> None:
    await state.update_data(name=message.text.strip()[:60])
    await state.set_state(Add.price)
    await message.answer("Цена в рублях целым числом, например 1500")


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
    await message.answer("Короткое описание для карточки, например «Подписка на 1 месяц»")


@admin.message(Add.description, F.text)
async def add_description(message: Message, state: FSMContext) -> None:
    await state.update_data(description=message.text.strip()[:120])
    await state.set_state(Add.details)
    await message.answer("Подробное описание для страницы товара (можно в несколько строк) или /skip:")


@admin.message(Add.details, Command("skip"))
@admin.message(Add.details, F.text)
async def add_details(message: Message, state: FSMContext) -> None:
    details = "" if (message.text or "").startswith("/") else message.text.strip()[:600]
    await state.update_data(details=details)
    await state.set_state(Add.picture)
    await message.answer("Пришлите фото товара или эмодзи (например 🔑). Без картинки: /skip")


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
            image = f"images/{pid}.jpg"
            await put_file(image, buffer.read(), f"Фото: {data['name']}")
        elif message.text and not message.text.startswith("/"):
            emoji = message.text.strip()[:8]
        catalog, sha = await read_catalog(force=True)
        item = {
            "id": pid, "name": data["name"], "description": data["description"],
            "price": data["price"], "category": data["category"], "emoji": emoji, "image": image,
        }
        if data.get("details"):
            item["details"] = data["details"]
        catalog["products"].append(item)
        await save_catalog(catalog, sha, f"Новый товар: {data['name']}")
    except Exception as e:
        logging.exception("Не удалось добавить товар")
        if image:
            try:
                await delete_file(image, "Откат фото после ошибки добавления товара")
            except Exception:
                pass
        await message.answer(f"Не сохранилось: {html.escape(str(e))}\nПришлите фото или эмодзи ещё раз, либо /cancel")
        return
    await state.clear()
    await message.answer(
        f"✅ Добавлено: <b>{html.escape(data['name'])}</b> (<code>{pid}</code>), {data['price']} {catalog['currency']}.\n"
        "В магазине появится через 1–2 минуты.\n\n"
        f"Настроить автовыдачу:\n<code>/delivery {pid} текст</code>\n<code>/keys {pid}</code>\n<code>/file {pid}</code>"
    )


@admin.message(StateFilter(None), F.reply_to_message)
async def support_reply(message: Message, bot: Bot) -> None:
    quoted = message.reply_to_message.text or message.reply_to_message.caption or ""
    found = re.search(r"(?:ID:|ID)\s*(\d+)", quoted) if quoted.startswith(("💬", "💰")) else None
    if not found:
        await message.answer("Ответить можно только на сообщения «💬» или уведомления о заказах «💰» (через Reply).")
        return
    uid = int(found.group(1))
    try:
        if message.text:
            await bot.send_message(uid, f"💬 <b>Ответ продавца:</b>\n\n{html.escape(message.text)}")
        elif message.photo:
            cap = "💬 <b>Ответ продавца</b>" + (f"\n\n{html.escape(message.caption)}" if message.caption else "")
            await bot.send_photo(uid, message.photo[-1].file_id, caption=cap[:1000])
        elif message.document:
            cap = "💬 <b>Ответ продавца</b>" + (f"\n\n{html.escape(message.caption)}" if message.caption else "")
            await bot.send_document(uid, message.document.file_id, caption=cap[:1000])
        else:
            await bot.send_message(uid, "💬 <b>Ответ продавца:</b>")
            await message.copy_to(uid)
        await message.answer("✅ Отправлено.")
    except Exception as e:
        await message.answer(f"Не удалось отправить: {html.escape(str(e))}")


@admin.message(StateFilter(None), F.document, ~F.reply_to_message)
async def admin_document_drop(message: Message, bot: Bot) -> None:
    if (message.caption or "").startswith("/"):
        return
    fname = message.document.file_name or ""
    ext = Path(fname).suffix.lower()
    if ext not in (".xlsx", ".csv", ".tsv", ".txt", ".xls"):
        await message.answer("Для пополнения аккаунтов пришлите таблицу <code>.xlsx</code>, <code>.csv</code> или <code>.txt</code> "
                             "(шаблон: /template).\nЧтобы прикрепить файл к товару — используйте <code>/file id</code>.")
        return
    await _handle_table_import(message, bot, target_pid=None, auto_commit=False)


# ---------- покупатель ----------

def parse_deeplink_items(raw: str, catalog: dict) -> list[dict]:
    known = {p["id"] for p in catalog.get("products", [])}
    parts = raw.split("_")
    parsed = []
    if all("-" in p for p in parts):
        ok = True
        for p in parts:
            pid, q = p.rsplit("-", 1)
            if pid in known and q.isdigit():
                parsed.append({"id": pid, "qty": q})
            else:
                ok = False
                break
        if ok and parsed:
            return parsed
    # Запасной разбор для id товаров с символом «_»
    rest, out = raw, []
    by_len = sorted(known, key=len, reverse=True)
    while rest:
        matched = False
        for pid in by_len:
            m = re.match(rf"^{re.escape(pid)}-(\d+)(?:_|$)", rest)
            if m:
                out.append({"id": pid, "qty": m.group(1)})
                rest = rest[m.end():]
                matched = True
                break
        if not matched:
            raise ValueError("unknown item id")
    if not out:
        raise ValueError("empty")
    return out


@user.message(CommandStart(deep_link=True))
async def start_link(message: Message, command: CommandObject, state: FSMContext, bot: Bot) -> None:
    touch_user(message.from_user)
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
    catalog, _ = await read_catalog()
    try:
        items = parse_deeplink_items(args[2:], catalog)
    except ValueError:
        await message.answer("Не получилось прочитать корзину. Откройте магазин и попробуйте ещё раз.")
        return
    await place_order(message, bot, {"items": items})


@user.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    touch_user(message.from_user)
    catalog, _ = await read_catalog()
    await message.answer(
        f"Добро пожаловать в «{html.escape(catalog['shop_name'])}»!\nНажмите кнопку Open рядом со строкой ввода, чтобы открыть каталог.",
        reply_markup=shop_keyboard(),
    )


@user.message(Command("shop"))
async def shop(message: Message) -> None:
    touch_user(message.from_user)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛍 Открыть магазин", web_app=WebAppInfo(url=webapp_menu_url()))]])
    await message.answer("Нажмите кнопку ниже или кнопку Open рядом со строкой ввода:", reply_markup=kb)


@user.message(Command("my"))
async def my_purchases(message: Message) -> None:
    touch_user(message.from_user)
    mine = sorted((o for o in orders.values() if o["user_id"] == message.from_user.id and o["status"] == "paid"),
                  key=lambda o: o.get("paid_at", 0), reverse=True)[:10]
    if not mine:
        await message.answer("Покупок пока нет. Каталог открывается кнопкой Open рядом со строкой ввода.")
        return
    lines = []
    for o in mine:
        names = ", ".join(f"{html.escape(i['name'])} × {i['qty']}" for i in o.get("items", [])) or "заказ"
        amt = f"{o.get('stars', 0)} ⭐" if o.get("paid_via") == "stars" else f"{o['total']} {PAY_SIGN}"
        lines.append(f"№{o['id']} · {names} · {amt} · "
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
    touch_user(message.from_user)
    await state.set_state(Support.msg)
    await message.answer("Напишите ваш вопрос или приложите скриншот/файл одним сообщением, мы ответим сюда. Отмена: /cancel")


@user.message(Support.msg)
async def support_send(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        await message.answer("Вы сейчас в режиме обращения в поддержку. Напишите вопрос или отмените: /cancel")
        return
    await state.clear()
    sender = message.from_user
    who = f'<a href="tg://user?id={sender.id}">{html.escape(sender.full_name) or sender.id}</a>'
    if sender.username:
        who += f" (@{sender.username})"
    head = f"💬 <b>Сообщение от</b> {who}\nID: {sender.id}"
    hint = "\n\n<i>Ответьте на это сообщение (Reply), и ответ уйдёт покупателю.</i>"
    try:
        if message.text:
            await bot.send_message(ADMIN_ID, f"{head}\n\n{html.escape(message.text)}{hint}")
        elif message.photo:
            cap = f"{head}\n\n{html.escape(message.caption)}" if message.caption else head
            await bot.send_photo(ADMIN_ID, message.photo[-1].file_id, caption=(cap[:900] + hint))
        elif message.document:
            cap = f"{head}\n\n{html.escape(message.caption)}" if message.caption else head
            await bot.send_document(ADMIN_ID, message.document.file_id, caption=(cap[:900] + hint))
        else:
            await bot.send_message(ADMIN_ID, head + hint)
            await message.copy_to(ADMIN_ID)
    except Exception:
        logging.exception("Не удалось передать сообщение в поддержку")
        await message.answer("Не получилось отправить. Попробуйте позже.")
        return
    await message.answer("✅ Отправлено. Ответ придёт сюда.")


@user.callback_query(F.data.startswith("unsub:"))
async def unsub_button(call: CallbackQuery) -> None:
    touch_user(call.from_user)
    unsub = call.data.endswith(":1")
    rec = users.get(str(call.from_user.id))
    if rec:
        rec["unsub"] = unsub
        save_users()
    await call.answer("Вы отписались от рассылки." if unsub else "Вы снова подписаны на рассылку.", show_alert=True)
    try:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔔 Подписаться снова" if unsub else "🔕 Отписаться от рассылки",
                                 callback_data="unsub:0" if unsub else "unsub:1")
        ]])
        await call.message.edit_reply_markup(reply_markup=kb)
    except Exception:
        pass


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
    short = ensure_order_reserve(order)
    if short:
        await call.answer(f"К сожалению, «{short}» уже закончился. Оформите новый заказ.", show_alert=True)
        return
    if method == "stars":
        await call.answer()
        await send_stars_invoice(bot, call.from_user.id, order)
        return
    try:
        url = await create_payment(order, method, call.from_user)
    except Exception as e:
        logging.exception("Не удалось создать счёт для заказа %s (%s)", order_id, method)
        await alert_admin(f"create:{method}", f"Не создался счёт {method} для заказа №{order_id}: {e}")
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
            stock = available_stock(item["id"], exclude_order_id=order["id"])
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
    touch_user(message.from_user)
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
        BotCommand(command="order", description="Подробности заказа"),
        BotCommand(command="stats", description="Статистика"),
        BotCommand(command="accounts", description="Аккаунты и загрузка таблиц"),
        BotCommand(command="template", description="Скачать шаблон Excel"),
        BotCommand(command="delivery", description="Что выдаётся после оплаты"),
        BotCommand(command="keys", description="Добавить ключи"),
        BotCommand(command="file", description="Прикрепить файл к товару"),
        BotCommand(command="refund", description="Отметить возврат"),
        BotCommand(command="promo", description="Промокоды и скидки"),
        BotCommand(command="broadcast", description="Рассылка пользователям"),
        BotCommand(command="backup", description="Резервная копия базы"),
        BotCommand(command="starsrate", description="Курс Stars и вкл/выкл"),
        BotCommand(command="webhooks", description="Адреса для вебхуков оплаты"),
        BotCommand(command="add", description="Добавить товар"),
        BotCommand(command="price", description="Изменить цену"),
        BotCommand(command="edit", description="Изменить товар"),
        BotCommand(command="photo", description="Сменить фото товара"),
        BotCommand(command="delete", description="Удалить товар"),
        BotCommand(command="shopname", description="Название магазина"),
        BotCommand(command="banner", description="Баннер витрины"),
        BotCommand(command="caticon", description="Иконка категории"),
    ]
    await bot.set_my_commands(buyer_commands)
    if ADMIN_ID:
        try:
            await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID))
        except Exception:
            logging.exception("Не удалось задать команды админа. Напишите боту /start и перезапустите его")
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Open", web_app=WebAppInfo(url=webapp_menu_url())))

    load_orders()
    load_delivery()
    load_users()
    load_promos()
    await start_api()
    if STATE.get("api_error"):
        await alert_admin("api_port", STATE["api_error"])
    watcher = asyncio.create_task(payment_watcher(bot))  # noqa: F841 (держим ссылку на задачу)
    backup_task = asyncio.create_task(backup_watcher(bot))  # noqa: F841
    dp.include_routers(common, admin, user)  # порядок важен: fallback в user обрабатывается последним
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
