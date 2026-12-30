import html
import json
import logging
import re
import time
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, PreCheckoutQuery, WebAppInfo

from config import ADMIN_ID
from shop.accounts import available_stock, ensure_order_reserve, is_order_pay_expired, send_parts
from shop.catalog import read_catalog
from shop.payments import (
    METHOD_LABELS,
    create_payment,
    mark_paid,
    methods_for,
    place_order,
    send_stars_invoice,
    validate_order_promo,
)
from shop.state import STATE, alert_admin, check_rate_limit, escape_html_truncate, order_lock, webapp_menu_url
from shop.storage import (
    PAY_SIGN,
    get_or_create_user_ref_code,
    get_order,
    get_promo,
    get_review_by_order,
    get_user_marketing,
    is_maintenance_blocked,
    list_user_orders,
    list_user_personal_promos,
    public_review_summary,
    ref_percent,
    resolve_referrer_by_code,
    review_channel,
    save_review,
    set_user_referrer,
    set_user_source,
    set_user_unsub,
    sub_bonus_config,
    support_contact,
    touch_user,
    update_order_status,
    verify_sub_bonus_claim,
    welcome_text,
)

router = Router()


class Support(StatesGroup):
    msg = State()


class Review(StatesGroup):
    comment = State()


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
    args = (command.args or "").strip()
    if args == "support":
        await support_start(message, state)
        return
    if args == "my":
        await state.clear()
        await my_purchases(message)
        return
    if args == "ref":
        await state.clear()
        await cmd_ref(message)
        return
    if args == "bonus":
        await state.clear()
        await cmd_bonus(message)
        return
    if args.startswith("r_"):
        rid = resolve_referrer_by_code(args[2:])
        if rid:
            set_user_referrer(message.from_user.id, rid)
        await start(message, state)
        return
    if args.startswith("ref_"):
        raw_rid = args[4:]
        if raw_rid.isdigit():
            set_user_referrer(message.from_user.id, int(raw_rid))
        await start(message, state)
        return
    if args.startswith("src_"):
        tag = re.sub(r"[^A-Za-z0-9_-]", "", args[4:])[:32]
        if tag:
            set_user_source(message.from_user.id, tag)
        await start(message, state)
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


def _start_keyboard() -> InlineKeyboardMarkup:
    _, sup_url = support_contact()
    sup_btn = (
        InlineKeyboardButton(text="💬 Поддержка", url=sup_url)
        if sup_url
        else InlineKeyboardButton(text="💬 Поддержка", web_app=WebAppInfo(url=webapp_menu_url("support")))
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍 Открыть магазин", web_app=WebAppInfo(url=webapp_menu_url()))],
        [
            InlineKeyboardButton(text="🎁 Бонусы и скидки", web_app=WebAppInfo(url=webapp_menu_url("bonus"))),
            sup_btn,
        ],
    ])


def _build_welcome_text(catalog: dict) -> str:
    shop_name = str(catalog.get("shop_name") or "Магазин").strip()
    custom = welcome_text()
    if custom:
        return html.escape(custom).replace("{shop_name}", html.escape(shop_name))

    lines = [
        f"✨ <b>Добро пожаловать в «{html.escape(shop_name)}»!</b>",
        "",
        "Готовые доступы, подписки и цифровые товары — <b>быстро, удобно и без переплат</b>. "
        "Выбираете нужный вариант, оплачиваете и пользуетесь уже через минуту.",
        "",
        "<blockquote>"
        "⚡ <b>Мгновенная выдача 24/7</b> — данные приходят сразу после оплаты\n"
        "🔐 <b>Только в одни руки</b> — уникальный доступ закрепляется за вами\n"
        "💎 <b>Всё внутри Telegram</b> — витрина, оплата и доступы в личном кабинете\n"
        "💬 <b>Поддержка на связи</b> — быстро поможем с любым вопросом"
        "</blockquote>",
    ]

    pct = ref_percent()
    sub = sub_bonus_config()
    sub_on = bool(sub.get("channel"))
    if sub_on and pct > 0:
        lines.append(
            f"\n🎁 <b>Скидки для вас:</b> промокод <b>{_sub_bonus_label(sub)}</b> за подписку на канал "
            f"и <b>{pct}%</b> промокодом от заказов друзей."
        )
    elif pct > 0:
        lines.append(
            f"\n🎁 <b>Приятный бонус:</b> приглашайте друзей и получайте промокод на <b>{pct}%</b> от каждого их заказа."
        )
    elif sub_on:
        lines.append(
            f"\n🎁 <b>Скидка {_sub_bonus_label(sub)}</b> за подписку на канал — заберите промокод в разделе «Бонусы»."
        )

    rev = public_review_summary()
    if rev["count"] >= 3 and rev["avg"] >= 4.0:
        avg_s = f"{rev['avg']:.1f}".replace(".", ",")
        lines.append(f"⭐ <b>Оценка покупателей:</b> {avg_s} из 5 ({rev['count']} отз.) — отзывы внутри витрины.")

    lines.append("\n👇 Нажмите <b>«Открыть магазин»</b> ниже — актуальный каталог и наличие уже ждут внутри.")
    return "\n".join(lines)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    touch_user(message.from_user)
    catalog, _ = await read_catalog()
    await message.answer(_build_welcome_text(catalog), reply_markup=_start_keyboard())


@router.message(Command("shop"))
async def shop(message: Message) -> None:
    touch_user(message.from_user)
    await message.answer(
        "🛍 <b>Витрина открыта!</b>\n"
        "Нажмите кнопку ниже, чтобы посмотреть товары, цены и актуальное наличие:",
        reply_markup=_start_keyboard(),
    )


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


def _sub_bonus_label(cfg: dict) -> str:
    return f"-{cfg['value']}%" if cfg["kind"] == "pct" else f"-{cfg['value']} {PAY_SIGN}"


def _open_bonus_webapp_btn() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="🎁 Открыть бонусы в магазине", web_app=WebAppInfo(url=webapp_menu_url("bonus")))


def _sub_bonus_keyboard(cfg: dict, include_check: bool = True) -> InlineKeyboardMarkup:
    rows = [[_open_bonus_webapp_btn()]]
    link = (cfg.get("link") or "").strip()
    if link.startswith(("https://", "http://", "tg://")):
        rows.append([InlineKeyboardButton(text="📢 Перейти в канал", url=link)])
    if include_check:
        rows.append([InlineKeyboardButton(text="✅ Проверить подписку и забрать скидку", callback_data="sub:check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("ref"))
async def cmd_ref(message: Message) -> None:
    touch_user(message.from_user)
    uid = message.from_user.id
    mkt = get_user_marketing(uid)
    pct = ref_percent()
    bot_uname = STATE.get("username") or ""
    ref_code = get_or_create_user_ref_code(uid) if bot_uname else ""
    link = f"https://t.me/{bot_uname}?start=r_{ref_code}" if (bot_uname and ref_code) else ""
    promos = list_user_personal_promos(uid)

    lines = ["👥 <b>Реферальная программа и бонусы</b>\n"]
    if pct > 0:
        lines.append(
            f"Делитесь своей ссылкой с друзьями — за каждый их оплаченный заказ вы получите "
            f"персональный промокод на <b>{pct}%</b> от суммы заказа."
        )
        if link:
            lines.append(f"\n🔗 Ваша ссылка (нажмите, чтобы скопировать):\n<code>{html.escape(link)}</code>")
        lines.append(f"\nПриглашено друзей: <b>{mkt['referrals']}</b> · Из них купили: <b>{mkt['referral_buyers']}</b>")
    else:
        lines.append("Реферальная программа сейчас временно приостановлена.")

    if promos:
        lines.append("\n🎟 <b>Ваши активные промокоды:</b>")
        for p in promos[:10]:
            lbl = f"-{p['value']}%" if p["kind"] == "pct" else f"-{p['value']} {PAY_SIGN}"
            exp = f" · до {time.strftime('%d.%m', time.localtime(p['expires']))}" if p.get("expires") else ""
            lines.append(f"• <code>{html.escape(p['code'])}</code> ({lbl}{exp})")
        lines.append("\n<i>Введите код в корзине при следующем заказе — он работает только у вас.</i>")
    else:
        lines.append("\nАктивных персональных промокодов пока нет.")

    kb_rows = [[_open_bonus_webapp_btn()]]
    if pct > 0 and link:
        share_url = (
            "https://t.me/share/url?url="
            + quote(link, safe="")
            + "&text="
            + quote("Загляни в этот магазин 👇", safe="")
        )
        kb_rows.append([InlineKeyboardButton(text="📤 Поделиться ссылкой", url=share_url)])
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))


@router.message(Command("bonus"))
async def cmd_bonus(message: Message) -> None:
    touch_user(message.from_user)
    open_kb = InlineKeyboardMarkup(inline_keyboard=[[_open_bonus_webapp_btn()]])
    cfg = sub_bonus_config()
    if not cfg["channel"]:
        await message.answer(
            "🎁 Акция с бонусом за подписку на канал сейчас не активна. Посмотреть реферальные бонусы можно в магазине:",
            reply_markup=open_kb,
        )
        return
    mkt = get_user_marketing(message.from_user.id)
    if mkt["sub_promo"]:
        code = mkt["sub_promo"]
        p = get_promo(code)
        now = time.time()
        if p and (not p.get("limit") or p.get("used", 0) < p["limit"]) and (not p.get("expires") or now < p["expires"]):
            lbl = f"-{p['value']}%" if p["kind"] == "pct" else f"-{p['value']} {PAY_SIGN}"
            await message.answer(
                f"🎁 Вы уже получили бонус за подписку!\n\n"
                f"🎟 Ваш промокод: <code>{html.escape(code)}</code> ({lbl})\n"
                "Введите его в корзине при оформлении заказа.",
                reply_markup=open_kb,
            )
        else:
            await message.answer(
                f"🎁 Вы уже получали бонусный промокод за подписку (<code>{html.escape(code)}</code>) — "
                "он уже использован или истёк.\nПриглашайте друзей и получайте новые скидки в магазине:",
                reply_markup=open_kb,
            )
        return
    lbl = _sub_bonus_label(cfg)
    await message.answer(
        f"🎁 <b>Бонус за подписку на канал</b>\n\n"
        f"Подпишитесь на наш канал и нажмите кнопку проверки — бот сразу выдаст персональный промокод "
        f"на <b>{lbl}</b> (одноразовый, действует 30 дней).",
        reply_markup=_sub_bonus_keyboard(cfg),
    )


@router.callback_query(F.data == "sub:check")
async def sub_check_button(call: CallbackQuery, bot: Bot) -> None:
    touch_user(call.from_user)
    if not check_rate_limit("sub_check", call.from_user.id, 6, 60):
        await call.answer("Слишком много проверок. Подождите минуту.", show_alert=True)
        return
    status, msg, data = await verify_sub_bonus_claim(bot, call.from_user.id)
    if status not in ("ok", "already"):
        await call.answer(msg, show_alert=True)
        return
    open_kb = InlineKeyboardMarkup(inline_keyboard=[[_open_bonus_webapp_btn()]])
    code = data["code"]
    lbl = data["label"]
    if status == "already" and not data.get("created"):
        await call.answer(msg, show_alert=True)
        try:
            await call.message.edit_text(
                f"🎁 Вы уже получили промокод за подписку: <code>{html.escape(code)}</code>\n"
                "Введите его в корзине при оформлении заказа.",
                reply_markup=open_kb,
            )
        except Exception:
            pass
        return
    await call.answer(msg)
    msg_text = (
        f"🎉 <b>Спасибо за подписку!</b>\n\n"
        f"Ваш персональный промокод на <b>{lbl}</b>:\n"
        f"🎟 <code>{html.escape(code)}</code>\n\n"
        "Код одноразовый, действует 30 дней и работает только у вас — введите его в корзине магазина."
    )
    try:
        await call.message.edit_text(msg_text, reply_markup=open_kb)
    except Exception:
        await call.message.answer(msg_text, reply_markup=open_kb)


async def _notify_admin_review(bot: Bot, rev: dict) -> None:
    stars = "⭐" * rev["rating"]
    comment_s = f"\n\n💬 {html.escape(rev['comment'])}" if rev.get("comment") else "\n\n<i>Без комментария</i>"
    chan = review_channel()
    hint = "" if chan else "\n\n<i>Канал для публикации пока не указан: задайте /reviewchan @канал</i>"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📢 Опубликовать в канал", callback_data=f"admrev:pub:{rev['id']}"),
        InlineKeyboardButton(text="🙈 Скрыть", callback_data=f"admrev:hide:{rev['id']}"),
    ]])
    try:
        await bot.send_message(
            ADMIN_ID,
            f"⭐ <b>Новый отзыв #{rev['id']}</b> ({stars})\n"
            f"Заказ: <code>{html.escape(rev['order_id'])}</code> · "
            f"Покупатель: {html.escape(rev['author'] or 'Покупатель')} (ID <code>{rev['user_id']}</code>)\n"
            f"Товар: {html.escape(rev['items_text'] or '—')}{comment_s}{hint}",
            reply_markup=kb,
        )
    except Exception:
        logging.exception("Не удалось отправить отзыв #%s админу", rev["id"])


@router.callback_query(F.data.startswith("rev:skip:"))
async def review_skip_button(call: CallbackQuery, state: FSMContext) -> None:
    oid = call.data.split(":", 2)[2]
    order = get_order(oid)
    if not order or order["user_id"] != call.from_user.id:
        await call.answer("Заказ не найден.", show_alert=True)
        return
    if await state.get_state() == Review.comment.state:
        await state.clear()
    await call.answer("Хорошо!")
    try:
        await call.message.edit_text("Хорошо, спасибо за покупку! Если появятся вопросы — напишите в /support.")
    except Exception:
        pass


@router.callback_query(F.data.startswith("rev:rate:"))
async def review_rate_button(call: CallbackQuery, state: FSMContext) -> None:
    parts = call.data.split(":", 3)
    if len(parts) != 4 or not parts[3].isdigit():
        await call.answer()
        return
    oid, rating = parts[2], int(parts[3])
    if not 1 <= rating <= 5:
        await call.answer()
        return
    order = get_order(oid)
    if not order or order["user_id"] != call.from_user.id or order["status"] != "paid":
        await call.answer("Не удалось найти оплаченный заказ.", show_alert=True)
        return
    author = (call.from_user.first_name or "Покупатель").strip()[:40]
    items_text = ", ".join(f"{i['name']} × {i['qty']}" for i in order.get("items", []))[:200] or f"Заказ №{oid}"
    rev = save_review(oid, call.from_user.id, author, items_text, rating)
    await state.set_state(Review.comment)
    await state.update_data(review_oid=oid, review_id=rev["id"])
    await call.answer(f"Оценка {rating}⭐ сохранена!")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Отправить без комментария", callback_data=f"rev:done:{oid}"),
    ]])
    try:
        await call.message.edit_text(
            f"Спасибо за оценку <b>{'⭐' * rating}</b> по заказу №{oid}!\n\n"
            "Напишите пару слов о покупке одним сообщением (или нажмите кнопку ниже, чтобы отправить без текста):",
            reply_markup=kb,
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("rev:done:"))
async def review_done_button(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    oid = call.data.split(":", 2)[2]
    rev = get_review_by_order(oid)
    if not rev or rev["user_id"] != call.from_user.id:
        await call.answer("Отзыв не найден.", show_alert=True)
        return
    if await state.get_state() == Review.comment.state:
        await state.clear()
    await call.answer("Спасибо за отзыв!")
    try:
        await call.message.edit_text(
            f"✅ <b>Спасибо за вашу оценку ({'⭐' * rev['rating']})!</b> Будем рады видеть вас снова."
        )
    except Exception:
        pass
    if check_rate_limit("rev_notify", (call.from_user.id, oid), 1, 300):
        await _notify_admin_review(bot, rev)


@router.message(Review.comment)
async def review_comment_received(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        await message.answer("Напишите комментарий к заказу текстом или отмените: /cancel")
        return
    if not message.text or not message.text.strip():
        await message.answer("Пожалуйста, напишите отзыв текстом или нажмите /cancel.")
        return
    data = await state.get_data()
    oid = str(data.get("review_oid") or "")
    await state.clear()
    existing = get_review_by_order(oid) if oid else None
    if not existing or existing["user_id"] != message.from_user.id:
        await message.answer("✅ Спасибо за отзыв!")
        return
    rev = save_review(
        oid,
        message.from_user.id,
        existing["author"],
        existing["items_text"],
        existing["rating"],
        comment=message.text.strip()[:600],
    )
    await message.answer(f"✅ <b>Спасибо за отзыв ({'⭐' * rev['rating']})!</b> Будем рады видеть вас снова.")
    if check_rate_limit("rev_notify", (message.from_user.id, oid), 1, 300):
        await _notify_admin_review(bot, rev)


@router.message(Command("support"))
async def support_start(message: Message, state: FSMContext) -> None:
    touch_user(message.from_user)
    sup_label, sup_url = support_contact()
    if sup_url:
        await state.clear()
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💬 Написать в поддержку", url=sup_url),
        ]])
        await message.answer(
            "💬 <b>Поддержка магазина</b>\n\n"
            f"По вопросам заказов, оплаты или товаров напишите напрямую на наш аккаунт поддержки: "
            f"<b>{html.escape(sup_label)}</b>",
            reply_markup=kb,
        )
        return
    await state.set_state(Support.msg)
    await message.answer("Напишите ваш вопрос или приложите скриншот/файл одним сообщением, мы ответим сюда. Отмена: /cancel")


@router.message(Support.msg)
async def support_send(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.text and message.text.startswith("/"):
        await message.answer("Вы сейчас в режиме обращения в поддержку. Напишите вопрос или отмените: /cancel")
        return
    await state.clear()
    sender = message.from_user
    clean_name = " ".join((sender.full_name or "").split())[:80]
    who = f'<a href="tg://user?id={sender.id}">{html.escape(clean_name) or sender.id}</a>'
    if sender.username:
        who += f" (@{sender.username})"
    head = f"💬 <b>Сообщение от</b> {who}\nID: {sender.id}"
    hint = "\n\n<i>Ответьте на это сообщение (Reply), и ответ уйдёт покупателю.</i>"
    try:
        if message.text:
            body = escape_html_truncate(message.text, max(0, 4000 - len(head) - len(hint) - 2))
            await bot.send_message(ADMIN_ID, f"{head}\n\n{body}{hint}")
        elif message.photo:
            body = escape_html_truncate(message.caption or "", max(0, 980 - len(head) - len(hint) - 2))
            cap = f"{head}\n\n{body}{hint}" if body else f"{head}{hint}"
            await bot.send_photo(ADMIN_ID, message.photo[-1].file_id, caption=cap)
        elif message.document:
            body = escape_html_truncate(message.caption or "", max(0, 980 - len(head) - len(hint) - 2))
            cap = f"{head}\n\n{body}{hint}" if body else f"{head}{hint}"
            await bot.send_document(ADMIN_ID, message.document.file_id, caption=cap)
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
    blocked, m_reason = is_maintenance_blocked(call.from_user.id)
    if blocked:
        await call.answer(m_reason[:200], show_alert=True)
        return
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
        if is_order_pay_expired(order):
            if not order.get("pay"):
                update_order_status(order["id"], "expired")
            await call.answer("Время на оплату заказа истекло. Оформите новый заказ.", show_alert=True)
            return
        promo_err = validate_order_promo(order)
        if promo_err:
            if not order.get("pay"):
                update_order_status(order["id"], "expired")
            await call.answer(promo_err[:200], show_alert=True)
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
    blocked, m_reason = is_maintenance_blocked(query.from_user.id)
    if blocked:
        await query.answer(ok=False, error_message=m_reason[:200])
        return
    oid = query.invoice_payload
    async with order_lock(oid):
        order = get_order(oid)
        ok = bool(
            order
            and order["status"] == "pending"
            and order["user_id"] == query.from_user.id
            and query.currency == "XTR"
            and query.total_amount == order.get("stars")
        )
        err = "Заказ закрыт или не найден. Оформите его заново."
        if ok and is_order_pay_expired(order, for_checkout=True):
            if not order.get("pay"):
                update_order_status(order["id"], "expired")
            ok = False
            err = "Время на оплату заказа истекло. Оформите его заново."
        if ok:
            promo_err = validate_order_promo(order)
            if promo_err:
                if not order.get("pay"):
                    update_order_status(order["id"], "expired")
                ok = False
                err = promo_err
        if ok:
            short = ensure_order_reserve(order)
            if short:
                ok = False
                err = f"К сожалению, «{short}» закончился. Обновите корзину."
    await query.answer(ok=ok, error_message=None if ok else err)


@router.message(F.successful_payment)
async def stars_paid(message: Message, bot: Bot) -> None:
    payment = message.successful_payment
    oid = payment.invoice_payload
    async with order_lock(oid):
        order = get_order(oid)
        if (
            order
            and order["status"] == "pending"
            and order["user_id"] == message.from_user.id
            and payment.currency == "XTR"
            and int(payment.total_amount) == int(order.get("stars") or 0)
        ):
            order["stars_charge"] = payment.telegram_payment_charge_id
            if await mark_paid(bot, order, "stars"):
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
    await message.answer(
        "🛍 Выбрать товар и оформить заказ можно прямо в магазине — нажмите кнопку ниже.\n"
        "Если нужен совет или помощь, напишите в поддержку.",
        reply_markup=_start_keyboard(),
    )
