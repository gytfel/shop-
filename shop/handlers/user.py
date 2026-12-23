import html
import json
import logging
import re
import time

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, PreCheckoutQuery, WebAppInfo

from config import ADMIN_ID
from shop.accounts import available_stock, ensure_order_reserve, send_parts
from shop.catalog import read_catalog
from shop.payments import (
    METHOD_LABELS,
    create_payment,
    mark_paid,
    methods_for,
    place_order,
    send_stars_invoice,
)
from shop.state import alert_admin, check_rate_limit, order_lock, shop_keyboard, webapp_menu_url
from shop.storage import (
    PAY_SIGN,
    get_order,
    list_user_orders,
    set_user_unsub,
    touch_user,
    update_order_status,
)

router = Router()


class Support(StatesGroup):
    msg = State()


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


@router.message(CommandStart(deep_link=True))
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


@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    touch_user(message.from_user)
    catalog, _ = await read_catalog()
    await message.answer(
        f"Добро пожаловать в «{html.escape(catalog['shop_name'])}»!\nНажмите кнопку Open рядом со строкой ввода, чтобы открыть каталог.",
        reply_markup=shop_keyboard(),
    )


@router.message(Command("shop"))
async def shop(message: Message) -> None:
    touch_user(message.from_user)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛍 Открыть магазин", web_app=WebAppInfo(url=webapp_menu_url()))]])
    await message.answer("Нажмите кнопку ниже или кнопку Open рядом со строкой ввода:", reply_markup=kb)


@router.message(Command("my"))
async def my_purchases(message: Message) -> None:
    touch_user(message.from_user)
    mine = list_user_orders(message.from_user.id, limit=10, paid_only=True)
    if not mine:
        await message.answer("Покупок пока нет. Каталог открывается кнопкой Open рядом со строкой ввода.")
        return
    lines = []
    for o in mine:
        names = ", ".join(f"{html.escape(i['name'])} × {i['qty']}" for i in o.get("items", [])) or "заказ"
        amt = f"{o.get('stars', 0)} ⭐" if o.get("paid_via") == "stars" else f"{o['total']} {PAY_SIGN}"
        lines.append(
            f"№{o['id']} · {names} · {amt} · "
            f"{time.strftime('%d.%m.%Y', time.localtime(o.get('paid_at', o['created'])))}"
        )
    rows = [
        [InlineKeyboardButton(text=f"📥 Получить №{o['id']} ещё раз", callback_data=f"again:{o['id']}")]
        for o in mine if o.get("delivered")
    ]
    await message.answer(
        "🛍 <b>Ваши покупки</b>\n\n" + "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
    )


@router.callback_query(F.data.startswith("again:"))
async def again_button(call: CallbackQuery, bot: Bot) -> None:
    order = get_order(call.data.split(":", 1)[1])
    if not order or order["user_id"] != call.from_user.id or order["status"] != "paid" or not order.get("delivered"):
        await call.answer("Не нашёл выдачу по этому заказу.", show_alert=True)
        return
    if (
        not check_rate_limit("resend_ord", (call.from_user.id, order["id"]), 1, 20)
        or not check_rate_limit("resend_usr", call.from_user.id, 4, 60)
    ):
        await call.answer("Подождите 20 секунд перед повторной отправкой.", show_alert=True)
        return
    await call.answer("Отправляю…")
    await send_parts(bot, call.from_user.id, order["delivered"])


@router.message(Command("support"))
async def support_start(message: Message, state: FSMContext) -> None:
    touch_user(message.from_user)
    await state.set_state(Support.msg)
    await message.answer("Напишите ваш вопрос или приложите скриншот/файл одним сообщением, мы ответим сюда. Отмена: /cancel")


@router.message(Support.msg)
async def support_send(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        await message.answer("Вы сейчас в режиме обращения в поддержку. Напишите вопрос или отмените: /cancel")
        return
    await state.clear()
    sender = message.from_user
    clean_name = " ".join((sender.full_name or "").split())
    who = f'<a href="tg://user?id={sender.id}">{html.escape(clean_name) or sender.id}</a>'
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


@router.callback_query(F.data.startswith("unsub:"))
async def unsub_button(call: CallbackQuery) -> None:
    touch_user(call.from_user)
    unsub = call.data.endswith(":1")
    set_user_unsub(call.from_user.id, unsub)
    await call.answer("Вы отписались от рассылки." if unsub else "Вы снова подписаны на рассылку.", show_alert=True)
    try:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="🔔 Подписаться снова" if unsub else "🔕 Отписаться от рассылки",
                callback_data="unsub:0" if unsub else "unsub:1",
            )
        ]])
        await call.message.edit_reply_markup(reply_markup=kb)
    except Exception:
        pass


@router.callback_query(F.data.startswith("cancel_order:"))
async def cancel_order_button(call: CallbackQuery) -> None:
    if not check_rate_limit("cancel", call.from_user.id, 10, 60):
        await call.answer("Слишком много запросов. Подождите немного.", show_alert=True)
        return
    order_id = call.data.split(":", 1)[1]
    order = get_order(order_id)
    if not order or order["user_id"] != call.from_user.id or order["status"] != "pending":
        await call.answer("Заказ уже закрыт или оплачен.", show_alert=True)
        return
    async with order_lock(order_id):
        fresh = get_order(order_id)
        if not fresh or fresh["status"] != "pending":
            await call.answer("Заказ уже закрыт или оплачен.", show_alert=True)
            return
        update_order_status(order_id, "cancelled")
    await call.answer("Заказ отменён.")
    try:
        await call.message.edit_text(f"❌ Заказ <b>№{order_id}</b> отменён.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("pay:"))
async def pay_button(call: CallbackQuery, bot: Bot) -> None:
    if not check_rate_limit("pay", call.from_user.id, 8, 60):
        await call.answer("Слишком много попыток оплаты. Подождите немного.", show_alert=True)
        return
    _, order_id, method = call.data.split(":", 2)
    pre = get_order(order_id)
    if not pre or pre["user_id"] != call.from_user.id or pre["status"] != "pending":
        await call.answer("Заказ уже оплачен, закрыт или не найден.", show_alert=True)
        return
    if method not in dict(methods_for(pre)):
        await call.answer("Этот способ оплаты недоступен.", show_alert=True)
        return
    async with order_lock(order_id):
        order = get_order(order_id)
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


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery) -> None:
    order = get_order(query.invoice_payload)
    ok = bool(
        order
        and order["status"] == "pending"
        and order["user_id"] == query.from_user.id
        and query.currency == "XTR"
        and query.total_amount == order.get("stars")
    )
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


@router.message(F.successful_payment)
async def stars_paid(message: Message, bot: Bot) -> None:
    payment = message.successful_payment
    oid = payment.invoice_payload
    async with order_lock(oid):
        order = get_order(oid)
        if order and order["status"] == "pending":
            order["stars_charge"] = payment.telegram_payment_charge_id
            await mark_paid(bot, order, "stars")
            return

    # деньги пришли, а заказа нет или он уже закрыт: возвращаем Stars автоматически
    try:
        await bot.refund_star_payment(
            user_id=message.from_user.id,
            telegram_payment_charge_id=payment.telegram_payment_charge_id,
        )
        result = "Stars возвращены покупателю автоматически."
    except Exception as e:
        result = f"Вернуть не удалось ({html.escape(str(e))}), сделайте возврат вручную."
    await message.answer("Заказ уже закрыт, поэтому Stars возвращены. Оформите заказ заново.")
    try:
        await bot.send_message(
            ADMIN_ID,
            f"⚠️ Оплата Stars по закрытому заказу №{html.escape(str(oid))} ({payment.total_amount} ⭐). {result}",
        )
    except Exception:
        logging.exception("Не удалось уведомить админа о лишней оплате Stars")


@router.message(F.web_app_data)
async def new_order(message: Message, bot: Bot) -> None:
    try:
        data = json.loads(message.web_app_data.data)
    except ValueError:
        data = {}
    await place_order(message, bot, data)


@router.message()
async def fallback(message: Message) -> None:
    touch_user(message.from_user)
    await message.answer("Каталог открывается кнопкой Open рядом со строкой ввода.", reply_markup=shop_keyboard())
