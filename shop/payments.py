from decimal import Decimal, InvalidOperation
import asyncio
import html
import logging
import math
import secrets
import time

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message

from config import (
    ADMIN_ID,
    CRYPTOPAY_API,
    CRYPTOPAY_TOKEN,
    MAX_PENDING_PER_USER,
    PLATEGA_MERCHANT_ID,
    PLATEGA_METHODS,
    PLATEGA_SECRET,
    WEBHOOK_SECRET,
)
from shop.accounts import available_stock, build_delivery_parts, send_parts
from shop.catalog import OutOfStock, build_order, read_catalog
from shop.state import STATE, alert_admin, check_rate_limit, cleanup_order_locks, get_http_session, order_lock, shop_keyboard
from shop.storage import (
    ORDER_TTL,
    PAY_INIT_TTL,
    PAY_SIGN,
    PAY_WINDOW,
    append_order_pay,
    commit_paid_order,
    count_user_pending_orders,
    current_stars_rate,
    get_order,
    get_promo,
    grant_referral_promo_for_order,
    is_maintenance_blocked,
    list_orders_needing_review,
    list_pending_orders,
    low_stock_threshold,
    mark_order_reminded,
    mark_order_review_asked,
    order_exists,
    promo_reserved,
    remind_after_minutes,
    review_delay_minutes,
    save_order,
    stars_enabled,
    update_order_status,
)

PLATEGA_ON = bool(PLATEGA_MERCHANT_ID and PLATEGA_SECRET)
CRYPTO_ON = bool(CRYPTOPAY_TOKEN)
WEBHOOK_ON = bool(WEBHOOK_SECRET)
PAY_CURRENCY = "RUB"
PLATEGA_URL = "https://app.platega.io"
PLATEGA_HEADERS = {"X-MerchantId": PLATEGA_MERCHANT_ID, "X-Secret": PLATEGA_SECRET}
CRYPTO_HEADERS = {"Crypto-Pay-API-Token": CRYPTOPAY_TOKEN}
CRYPTO_INVOICE_TTL = 1800   # счёт CryptoBot живёт 30 мин, чтобы не оплатили давно освободившийся остаток
CRYPTO_REUSE_TTL = 900      # переиспользуем счёт первые 15 мин, оставляя ≥ 15 мин на оплату
PLATEGA_REUSE_TTL = 600
HOOK_DELAYS = (0, 4)   # по сигналу проверяем сразу и ещё раз через 4 с: платёжка может обновить статус с задержкой


class PromoError(Exception):
    pass


def parse_methods(raw: str) -> list[tuple[int, str]]:
    result = []
    for part in raw.split(","):
        code, _, label = part.partition(":")
        if code.strip().isdigit():
            result.append((int(code), label.strip() or f"Способ {code.strip()}"))
    return result


METHODS = parse_methods(PLATEGA_METHODS) if PLATEGA_ON else []
METHOD_LABELS = {"crypto": "CryptoBot", "stars": "Telegram Stars", **{f"pl{code}": label for code, label in METHODS}}


def apply_promo(
    raw_code: str,
    subtotal: int,
    now: float | None = None,
    user_id: int | None = None,
) -> tuple[str, int, int, str]:
    """Проверяет промокод и возвращает (code, discount, final_total, label)."""
    now = now or time.time()
    code = raw_code.strip().upper()
    promo = get_promo(code)
    if not promo:
        raise PromoError("Промокод не найден.")
    owner_id = int(promo.get("owner_id") or 0)
    if owner_id and (user_id is None or int(user_id) != owner_id):
        raise PromoError("Этот промокод персональный и выдан другому пользователю.")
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


def validate_order_promo(order: dict, now: float | None = None) -> str | None:
    """Повторно проверяет промокод заказа перед оплатой (защита от повторного использования и истечения)."""
    code = (order.get("promo") or "").strip().upper()
    if not code:
        return None
    now = time.time() if now is None else now
    promo = get_promo(code)
    if not promo:
        return "Промокод в этом заказе больше недействителен. Оформите новый заказ."
    owner_id = int(promo.get("owner_id") or 0)
    if owner_id and int(order.get("user_id") or 0) != owner_id:
        return "Этот промокод персональный и не подходит для данного аккаунта."
    if promo.get("expires") and now >= promo["expires"]:
        return "Срок действия промокода в этом заказе истёк. Оформите новый заказ."
    limit = int(promo.get("limit", 0))
    if limit:
        used = int(promo.get("used", 0))
        others = promo_reserved(code, now, exclude_order_id=order["id"])
        if used + others >= limit:
            return "Лимит использований промокода уже исчерпан. Оформите новый заказ."
    return None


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


def apply_order_promo(
    text: str,
    subtotal: int,
    items: list,
    raw_promo: str,
    currency: str,
    user_id: int | None = None,
) -> tuple[str, int, int, int, str]:
    """Применяет промокод к заказу и пересчитывает итог, Stars и текст."""
    raw_promo = (raw_promo or "").strip()
    if not raw_promo:
        return text, subtotal, 0, stars_total(items), ""
    code, discount, final_total, label = apply_promo(raw_code=raw_promo, subtotal=subtotal, user_id=user_id)
    stars = stars_total(items, final_total=final_total, subtotal=subtotal)
    if discount > 0:
        body = text.rsplit("\n\n<b>Итого:", 1)[0]
        text = (
            f"{body}\n\nПодытог: {subtotal} {currency}\n"
            f"🎟 Промокод <code>{html.escape(code)}</code> ({label}): −{discount} {currency}\n"
            f"<b>Итого: {final_total} {currency}</b>"
        )
    return text, final_total, discount, stars, code


def methods_for(order: dict) -> list[tuple[str, str]]:
    methods = [(f"pl{code}", label) for code, label in METHODS]
    if CRYPTO_ON:
        methods.append(("crypto", "Криптовалюта (CryptoBot)"))
    if order.get("stars"):
        methods.append(("stars", f"⭐ Telegram Stars ({order['stars']})"))
    return methods


async def http_json(method: str, url: str, **kwargs) -> dict:
    session = get_http_session()
    async with session.request(method, url, **kwargs) as resp:
        data = await resp.json(content_type=None)
        if resp.status >= 300:
            raise RuntimeError(f"{url}: {resp.status} {data}")
        return data


async def platega_create(order: dict, code: int, buyer) -> tuple[str, str]:
    back = f"https://t.me/{STATE['username']}"
    body = {
        "paymentMethod": code,
        "paymentDetails": {"amount": order["total"], "currency": PAY_CURRENCY},
        "description": f"Заказ №{order['id']}",
        "return": back,
        "failedUrl": back,
        "payload": order["id"],
        "metadata": {
            "userId": str(buyer.id),
            "userName": f"@{buyer.username}" if buyer.username else buyer.full_name,
            "user_email": f"{buyer.id}@telegram.org",
        },
    }
    data = await http_json("POST", f"{PLATEGA_URL}/transaction/process", json=body, headers=PLATEGA_HEADERS)
    return data["transactionId"], data["redirect"]


def _verify_amount_currency(raw_amount, raw_currency, expected_amount: int, expected_currency: str = PAY_CURRENCY) -> tuple[bool, str]:
    """Проверяет, что сумма платежа >= суммы заказа и валюта совпадает."""
    cur = str(raw_currency or "").strip().upper()
    if cur != expected_currency.upper():
        return False, f"валюта {cur or '—'} вместо {expected_currency}"
    try:
        actual = Decimal(str(raw_amount).strip())
        if not actual.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError):
        return False, f"некорректная сумма ({raw_amount!r})"
    expected = Decimal(int(expected_amount))
    if actual < expected:
        return False, f"сумма {actual} меньше ожидаемой {expected} {expected_currency}"
    return True, ""


async def platega_paid(
    tx_id: str,
    expected_amount: int | None = None,
    expected_order_id: str | None = None,
) -> bool:
    data = await http_json("GET", f"{PLATEGA_URL}/transaction/{tx_id}", headers=PLATEGA_HEADERS)
    if data.get("status") != "CONFIRMED":
        return False
    if expected_order_id is not None and data.get("payload") not in (None, ""):
        if str(data["payload"]) != str(expected_order_id):
            msg = f"Platega tx {tx_id}: payload {data['payload']!r} != заказа {expected_order_id}"
            logging.warning(msg)
            await alert_admin(f"mismatch:pl:{tx_id}", msg)
            return False
    if expected_amount is not None:
        pd = data.get("paymentDetails") if isinstance(data.get("paymentDetails"), dict) else data
        ok, reason = _verify_amount_currency(pd.get("amount"), pd.get("currency"), expected_amount, PAY_CURRENCY)
        if not ok:
            msg = f"Platega tx {tx_id} (заказ №{expected_order_id or '?'}): несовпадение платежа — {reason}"
            logging.warning(msg)
            await alert_admin(f"mismatch:pl:{tx_id}", msg)
            return False
    return True


async def crypto_create(order: dict) -> tuple[int, str]:
    body = {
        "currency_type": "fiat",
        "fiat": PAY_CURRENCY,
        "amount": str(order["total"]),
        "description": f"Заказ №{order['id']}",
        "payload": order["id"],
        "expires_in": CRYPTO_INVOICE_TTL,
    }
    data = await http_json("POST", f"{CRYPTOPAY_API}/createInvoice", json=body, headers=CRYPTO_HEADERS)
    invoice = data["result"]
    return invoice["invoice_id"], invoice["bot_invoice_url"]


async def crypto_paid(
    invoice_id: int,
    expected_amount: int | None = None,
    expected_order_id: str | None = None,
) -> bool:
    data = await http_json(
        "GET", f"{CRYPTOPAY_API}/getInvoices", params={"invoice_ids": str(invoice_id)}, headers=CRYPTO_HEADERS
    )
    result = data["result"]
    items = result["items"] if isinstance(result, dict) else result
    if not items or items[0].get("status") != "paid":
        return False
    inv = items[0]
    if expected_order_id is not None and inv.get("payload") not in (None, ""):
        if str(inv["payload"]) != str(expected_order_id):
            msg = f"CryptoBot #{invoice_id}: payload {inv['payload']!r} != заказа {expected_order_id}"
            logging.warning(msg)
            await alert_admin(f"mismatch:cr:{invoice_id}", msg)
            return False
    if expected_amount is not None:
        if inv.get("currency_type") != "fiat":
            msg = f"CryptoBot #{invoice_id} (заказ №{expected_order_id or '?'}): currency_type={inv.get('currency_type')!r} вместо 'fiat'"
            logging.warning(msg)
            await alert_admin(f"mismatch:cr:{invoice_id}", msg)
            return False
        ok, reason = _verify_amount_currency(inv.get("amount"), inv.get("fiat"), expected_amount, PAY_CURRENCY)
        if not ok:
            msg = f"CryptoBot #{invoice_id} (заказ №{expected_order_id or '?'}): несовпадение платежа — {reason}"
            logging.warning(msg)
            await alert_admin(f"mismatch:cr:{invoice_id}", msg)
            return False
    return True


async def create_payment(order: dict, method: str, buyer) -> str:
    """Ссылка на оплату. Свежий счёт того же способа переиспользуется, чтобы не плодить дубли."""
    ttl = CRYPTO_REUSE_TTL if method == "crypto" else PLATEGA_REUSE_TTL
    for p in reversed(order.get("pay", [])):
        if p["m"] == method and time.time() - p["t"] < ttl:
            return p["url"]
    if method == "crypto":
        pid, url = await crypto_create(order)
    else:
        pid, url = await platega_create(order, int(method[2:]), buyer)
    append_order_pay(order, {"m": method, "id": pid, "url": url, "t": time.time()})
    return url


async def order_paid_via(order: dict) -> str | None:
    expected_total = int(order.get("total") or 0)
    oid = str(order.get("id") or "")
    for p in order.get("pay", []):
        try:
            if p["m"] == "crypto":
                paid = await crypto_paid(p["id"], expected_amount=expected_total, expected_order_id=oid)
            elif time.time() - p["t"] < 1800:   # счёт Platega живёт 15 минут
                paid = await platega_paid(p["id"], expected_amount=expected_total, expected_order_id=oid)
            else:
                continue
        except Exception as e:
            logging.exception("Не удалось проверить оплату заказа %s", order["id"])
            await alert_admin(f"poll:{p['m']}", f"Ошибка проверки оплаты {p['m']} (заказ {order['id']}): {e}")
            continue
        if paid:
            return p["m"]
    return None


async def mark_paid(bot: Bot, order: dict, method: str) -> bool:
    applied, parts, manual, rem = commit_paid_order(
        order, method, build_delivery_parts, enforce_promo=(method == "stars")
    )
    if not applied:
        return False

    via = METHOD_LABELS.get(method, method)
    if method == "stars" and order.get("stars"):
        via = f"{via} · {order['stars']} ⭐"

    notes = ""
    if manual:
        notes += f"\n\n⚠️ <b>Выдайте вручную:</b> {html.escape('; '.join(manual))}"

    names_by_pid = {i["id"]: i["name"] for i in order.get("items", [])}
    empty = [names_by_pid[pid] for pid, left in rem.items() if left == 0]
    threshold = low_stock_threshold()
    low = [
        f"{names_by_pid[pid]} — осталось {left} шт."
        for pid, left in rem.items()
        if threshold > 0 and left is not None and 0 < left <= threshold
    ]
    if empty:
        notes += f"\n\n🚨 <b>Аккаунты/ключи закончились:</b> {html.escape(', '.join(empty))}"
    if low:
        notes += f"\n\n⚠️ <b>Мало остатка (≤ {threshold}):</b> {html.escape('; '.join(low))}"

    try:
        await bot.send_message(
            ADMIN_ID,
            f"💰 <b>Заказ №{order['id']} оплачен</b> ({via})\n"
            f"Покупатель: {order['who']}\n\n{order['text']}{notes}",
        )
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

    try:
        reward = grant_referral_promo_for_order(order["id"])
    except Exception:
        logging.exception("Не удалось начислить реферальный промокод за заказ %s", order["id"])
        reward = None
    if reward:
        try:
            await bot.send_message(
                reward["referrer_id"],
                "🎁 <b>Бонус по реферальной ссылке!</b>\n\n"
                f"Приглашённый вами друг оплатил заказ. Вам начислен персональный промокод ({reward['pct']}% от суммы заказа):\n\n"
                f"🎟 <code>{html.escape(reward['code'])}</code> — скидка <b>−{reward['value']} {PAY_SIGN}</b>\n\n"
                "Код одноразовый, действует 60 дней и работает только у вас — введите его в корзине магазина.",
            )
        except Exception:
            logging.debug("Не удалось уведомить реферера %s о промокоде %s", reward["referrer_id"], reward["code"])
    return True


def stars_prices(order: dict) -> list[LabeledPrice]:
    return [LabeledPrice(label=f"Заказ №{order['id']}", amount=order["stars"])]


def stars_text(order: dict) -> str:
    return ", ".join(f"{i['name']} × {i['qty']}" for i in order.get("items", []))[:250] or "Цифровой товар"


async def stars_link(bot: Bot, order: dict) -> str:
    """Ссылка на счёт в Stars для мини-аппа (tg.openInvoice)."""
    return await bot.create_invoice_link(
        title=f"Заказ №{order['id']}",
        description=stars_text(order),
        payload=order["id"],
        provider_token="",
        currency="XTR",
        prices=stars_prices(order),
    )


async def send_stars_invoice(bot: Bot, chat_id: int, order: dict) -> None:
    """Счёт в Stars сообщением в чате."""
    await bot.send_invoice(
        chat_id,
        title=f"Заказ №{order['id']}",
        description=stars_text(order),
        payload=order["id"],
        provider_token="",
        currency="XTR",
        prices=stars_prices(order),
    )


def pay_keyboard(order: dict, include_cancel: bool = False) -> InlineKeyboardMarkup:
    icons = {"crypto": "₿ ", "stars": ""}
    rows = [
        [InlineKeyboardButton(text=icons.get(key, "💳 ") + label, callback_data=f"pay:{order['id']}:{key}")]
        for key, label in methods_for(order)
    ]
    if include_cancel:
        rows.append([InlineKeyboardButton(text="❌ Отменить заказ", callback_data=f"cancel_order:{order['id']}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_abandoned_reminder(bot: Bot, order: dict) -> bool:
    """Отправляет одно мягкое напоминание о неоплаченном заказе с кнопками оплаты и отмены."""
    mark_order_reminded(order["id"])
    order["reminded"] = True

    if not methods_for(order):
        return False
    asked: dict[str, int] = {}
    for item in order.get("items", []):
        pid = item["id"]
        asked[pid] = asked.get(pid, 0) + int(item["qty"])
    for pid, need in asked.items():
        st = available_stock(pid, exclude_order_id=order["id"])
        if st is not None and need > st:
            return False

    items_str = ", ".join(f"{html.escape(i['name'])} × {i['qty']}" for i in order.get("items", []))
    amt = f"{order['total']} {PAY_SIGN}"
    if order.get("stars"):
        amt += f" / ⭐ {order['stars']}"
    try:
        await bot.send_message(
            order["user_id"],
            f"⏰ <b>Напоминание о заказе №{order['id']}</b>\n\n"
            f"Вы оформили: {items_str} ({amt}), но оплата ещё не завершена.\n"
            "Выберите способ оплаты ниже — или отмените заказ, если передумали:",
            reply_markup=pay_keyboard(order, include_cancel=True),
        )
        return True
    except Exception:
        logging.debug("Не удалось отправить напоминание по заказу %s пользователю %s", order["id"], order["user_id"])
        return False


async def check_pending(bot: Bot) -> None:
    """Проверяет неоплаченные заказы: закрывает просроченные, подтверждает оплаты и шлёт напоминания."""
    now = time.time()
    rem_sec = remind_after_minutes() * 60
    rem_max_age = max(60, PAY_INIT_TTL - 120)
    pending = list_pending_orders()
    still_pending: set[str] = set()

    for stub in pending:
        oid = stub["id"]
        async with order_lock(oid):
            order = get_order(oid)
            if not order or order["status"] != "pending":
                continue
            age = now - order["created"]
            if age > ORDER_TTL or (not order.get("pay") and age > PAY_WINDOW):
                update_order_status(oid, "expired")
                continue
            if order.get("pay"):
                method = await order_paid_via(order)
                if method:
                    fresh = get_order(oid)
                    if fresh and fresh["status"] == "pending":
                        await mark_paid(bot, fresh, method)
                    continue
            if rem_sec > 0 and not order.get("reminded") and rem_sec <= age < rem_max_age:
                await send_abandoned_reminder(bot, order)
            still_pending.add(oid)

    cleanup_order_locks(still_pending)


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


async def check_review_prompts(bot: Bot) -> int:
    """Через заданную паузу после оплаты мягко просит покупателя оценить заказ (1–5 звёзд)."""
    delay_min = review_delay_minutes()
    if delay_min <= 0:
        return 0
    sent = 0
    for o in list_orders_needing_review(delay_min * 60):
        oid = o["id"]
        mark_order_review_asked(oid)
        items_str = ", ".join(f"{html.escape(i['name'])} × {i['qty']}" for i in o.get("items", [])) or f"заказ №{oid}"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"{r}⭐", callback_data=f"rev:rate:{oid}:{r}") for r in range(1, 6)],
            [InlineKeyboardButton(text="Пропустить", callback_data=f"rev:skip:{oid}")],
        ])
        try:
            await bot.send_message(
                o["user_id"],
                f"💬 <b>Как прошла покупка по заказу №{oid}?</b>\n"
                f"Товар: {items_str}\n\n"
                "Поставьте оценку — это займёт пару секунд и поможет другим покупателям:",
                reply_markup=kb,
            )
            sent += 1
        except Exception:
            logging.debug("Не удалось отправить запрос отзыва по заказу %s пользователю %s", oid, o["user_id"])
    return sent


async def payment_watcher(bot: Bot) -> None:
    """Запасная проверка: вебхуки могут не дойти. С вебхуками хватает раза в минуту."""
    while True:
        await asyncio.sleep(60 if WEBHOOK_ON else 20)
        try:
            await check_pending(bot)
        except Exception:
            logging.exception("Ошибка проверки оплат")
        try:
            await check_review_prompts(bot)
        except Exception:
            logging.exception("Ошибка отправки запросов на отзывы")


def new_order_id() -> str:
    oid = secrets.token_hex(3)
    while order_exists(oid):
        oid = secrets.token_hex(3)
    return oid


async def place_order(message: Message, bot: Bot, data: dict) -> None:
    buyer = message.from_user
    blocked, m_reason = is_maintenance_blocked(buyer.id)
    if blocked:
        await message.answer(f"🔧 {html.escape(m_reason)}")
        return
    if not check_rate_limit("order", buyer.id, 5, 60):
        await message.answer("Слишком много заказов подряд. Подождите минуту и попробуйте снова.")
        return
    catalog, _ = await read_catalog()
    try:
        order_text, total, items = build_order(data, catalog)
    except OutOfStock as e:
        await message.answer(f"К сожалению, «{html.escape(str(e))}» закончился или осталось меньше, чем в вашей корзине.")
        return
    except (ValueError, KeyError, TypeError, OverflowError):
        logging.exception("Некорректный заказ")
        await message.answer("Не получилось прочитать заказ. Откройте магазин и попробуйте ещё раз.")
        return

    clean_name = " ".join((buyer.full_name or "").split())
    who = f'<a href="tg://user?id={buyer.id}">{html.escape(clean_name) or buyer.id}</a> (ID <code>{buyer.id}</code>)'
    if buyer.username:
        who += f" (@{buyer.username})"

    stars = stars_total(items)
    if not methods_for({"stars": stars}):  # способов оплаты нет: заказ сразу уходит продавцу
        try:
            await bot.send_message(ADMIN_ID, f"🆕 <b>Новый заказ</b> от {who}\n\n{order_text}")
        except Exception:
            logging.exception("Заказ не доставлен администратору. Проверьте ADMIN_ID:\n%s", order_text)
            await message.answer("Не удалось передать заказ продавцу. Попробуйте позже.")
            return
        await message.answer(f"✅ Заказ принят! Мы скоро свяжемся с вами.\n\n{order_text}", reply_markup=shop_keyboard())
        return

    if count_user_pending_orders(buyer.id) >= MAX_PENDING_PER_USER:
        await message.answer(
            f"У вас уже есть {MAX_PENDING_PER_USER} неоплаченных заказа. "
            "Оплатите или отмените один из них (в Кабинете мини-аппа или в напоминании), прежде чем оформлять новый."
        )
        return

    order_id = new_order_id()
    order = {
        "id": order_id,
        "user_id": buyer.id,
        "who": who,
        "text": order_text,
        "total": total,
        "items": items,
        "stars": stars,
        "promo": "",
        "discount": 0,
        "status": "pending",
        "created": time.time(),
        "pay": [],
        "delivered": [],
        "reminded": False,
    }
    save_order(order)
    await message.answer(
        f"🧾 Заказ <b>№{order_id}</b> оформлен.\n\n{order_text}\n\nВыберите способ оплаты:",
        reply_markup=pay_keyboard(order),
    )
