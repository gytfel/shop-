import asyncio
import html
import logging
import re
import secrets
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import ADMIN_ID, WEBHOOK_SECRET
from shop.accounts import (
    ACCOUNT_DELIMS,
    MAIL_BASE_MAIN,
    MAIL_BASE_SERVICES,
    MAIL_BASE_SHEET_CANON,
    MAX_IMPORT_BYTES,
    account_fields,
    account_hash,
    add_accounts_to_product,
    build_mail_base_ods,
    build_template_xlsx,
    build_xlsx_bytes,
    extract_headerless_mail_rows,
    extract_headerless_mail_rows_from_sheets,
    extract_headerless_mail_rows_from_text,
    extract_simple_mail_rows,
    extract_simple_mail_rows_from_sheets,
    is_mail_base_sheets,
    mail_row_to_entry,
    mask_secret,
    parse_account_line,
    parse_accounts_upload,
    parse_csv_rows,
    parse_mail_base_sheets,
    parse_ods_sheets,
    parse_xlsx_sheets,
    resolve_sheet_product,
    stock_of,
)
from shop.catalog import delete_file, put_file, read_catalog, save_catalog
from shop.payments import CRYPTO_ON, METHOD_LABELS, PLATEGA_ON, WEBHOOK_ON
from shop.state import BACKGROUND, PENDING_IMPORTS, STATE, escape_html_truncate, plain
from shop.storage import (
    PAY_SIGN,
    active_user_ids,
    add_delivery_file,
    admin_dashboard_summary,
    clear_delivery_files,
    clear_mail_base_sync_links,
    clear_product_keys,
    collect_system_health,
    current_stars_rate,
    custom_bot_description,
    delete_delivery_product,
    delete_promo,
    effective_bot_description,
    existing_hashes,
    existing_queued_hashes,
    get_order,
    get_review,
    get_sheet_map,
    is_real_sold_status,
    is_sold_status,
    issued_count,
    last_db_maintenance,
    list_delivery_items,
    list_delivery_summary,
    list_mail_base,
    list_promos,
    list_recent_orders,
    list_recent_reviews,
    low_stock_threshold,
    mail_base_count,
    maintenance_state,
    mark_mail_base_synced,
    ref_percent,
    remind_after_minutes,
    remove_delivery_items_by_hashes,
    reset_issued_history,
    review_channel,
    review_delay_minutes,
    review_summary,
    revoke_referral_promos_for_order,
    run_db_maintenance,
    save_promo,
    send_backup,
    set_bot_description,
    set_delivery_text,
    set_maintenance,
    set_review_status,
    set_setting,
    set_sheet_map,
    set_user_unsub,
    set_welcome_text,
    sources_stats,
    stars_enabled,
    stats_text,
    sub_bonus_config,
    support_contact,
    welcome_text,
    update_order_status,
    upsert_mail_base_rows,
    user_counts,
)

router = Router()
router.message.filter(F.from_user.id == ADMIN_ID)  # админские команды видит только ADMIN_ID
router.callback_query.filter(F.from_user.id == ADMIN_ID)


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


class AddFile(StatesGroup):
    wait = State()


ADMIN_COMMANDS_TEXT = (
    "<b>Все команды админа</b>\n"
    "/admin — кнопочное меню админ-панели\n"
    "/products — список товаров, id и остатки\n"
    "/orders — последние заказы и оплаты\n"
    "/order <code>номер</code> — подробности заказа\n"
    "/stats — выручка, воронка и топ товаров\n"
    "/sources — источники трафика (UTM-метки и рефералы)\n"
    "/reviews — отзывы покупателей и публикация в канал\n"
    "/accounts — аккаунты (логин/пароль) и загрузка таблиц .ods/.xlsx/.csv\n"
    "/base — база почт и ИИ (выгрузить обновлённый .ods, привязать листы к товарам)\n"
    "/template — скачать шаблон Excel (.xlsx) для аккаунтов\n"
    "/delivery — что выдаётся после оплаты; <code>/delivery id текст</code> задаёт текст\n"
    "/keys <code>id</code> — добавить ключи или строки <code>логин:пароль</code>\n"
    "/file <code>id</code> — прикрепить общий файл к товару\n"
    "/refund <code>номер</code> — отметить возврат\n"
    "/promo — промокоды и скидки\n"
    "/refset <code>%</code> — процент реферального промокода (или <code>off</code>)\n"
    "/reviewchan <code>@канал</code> — канал отзывов и пауза (<code>delay мин</code>)\n"
    "/subbonus <code>@канал 10%</code> — промокод за подписку на канал (или <code>off</code>)\n"
    "/broadcast — рассылка пользователям бота\n"
    "/backup — скачать резервную копию SQLite-базы и ключей\n"
    "/starsrate <code>курс</code> — курс ⭐ и вкл/выкл Stars\n"
    "/lowstock <code>число</code> — порог предупреждения о малом остатке (или <code>off</code>)\n"
    "/remind <code>мин</code> — напоминание о неоплаченном заказе (или <code>off</code>)\n"
    "/supportset <code>@ник</code> — аккаунт поддержки (или <code>off</code> для чата в боте)\n"
    "/maintenance <code>on/off [причина]</code> — режим техработ (временно закрыть заказы)\n"
    "/webhooks — адреса для мгновенного подтверждения оплаты\n"
    "/add — добавить товар\n"
    "/price <code>id цена</code> — изменить цену\n"
    "/edit <code>id поле значение</code> — изменить товар (название, описание, подробно, категория, эмодзи, цена, звёзды)\n"
    "/photo <code>id</code> — сменить или убрать фото товара\n"
    "/delete <code>id</code> — удалить товар\n"
    "/shopname <code>название</code> — название магазина\n"
    "/welcome <code>текст</code> — текст приветствия /start (или <code>off</code>)\n"
    "/botdesc <code>текст</code> — описание до нажатия Start (или <code>off</code>)\n"
    "/banner — настроить верхний баннер витрины\n"
    "/caticon <code>категория иконка</code> — иконка категории (эмодзи или фото)\n"
    "/cancel — отменить текущее действие"
)


def _fmt_uptime(secs: float) -> str:
    total = max(0, int(secs))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {mins} м"
    return f"{mins} м"


def _fmt_size(nbytes: int) -> str:
    if nbytes < 1024:
        return f"{nbytes} Б"
    if nbytes < 1024 * 1024:
        return f"{round(nbytes / 1024)} КБ"
    return f"{nbytes / (1024 * 1024):.1f} МБ"


def _render_products_text(catalog: dict) -> str:
    lines = []
    for p in catalog.get("products", []):
        st = stock_of(p["id"])
        st_lbl = " · ∞" if st is None else (f" · 📦 {st} шт." if st > 0 else " · ❌ 0 шт.")
        lines.append(f"<code>{p['id']}</code> · {html.escape(p['name'])} · {p['price']} {catalog['currency']}{st_lbl}")
    return ("\n".join(lines) or "Товаров нет. Добавьте: /add")[:3900]


def _render_orders_text(recent: list[dict]) -> str:
    icons = {"paid": "✅", "pending": "⏳", "expired": "❌", "cancelled": "🚫", "refunded": "↩️"}
    lines = []
    for o in recent:
        amt = f"{o.get('stars', 0)} ⭐" if o.get("paid_via") == "stars" else f"{o['total']} {PAY_SIGN}"
        items = ", ".join(f"{i['name']} ×{i['qty']}" for i in o.get("items", []))[:45]
        buyer = plain(o.get("who", "")).split(" (ID")[0].strip()
        who_part = f" · {html.escape(buyer)}" if buyer else ""
        items_part = f" · {html.escape(items)}" if items else ""
        lines.append(
            f"{icons.get(o['status'], '•')} <code>{o['id']}</code> · {amt}{who_part}{items_part} · "
            f"{time.strftime('%d.%m %H:%M', time.localtime(o['created']))}"
        )
    return ("\n".join(lines) + "\n\nПодробности заказа: <code>/order номер</code>") if lines else "Заказов с оплатой пока нет."


def _render_order_details_text(o: dict) -> str:
    names = {"paid": "✅ оплачен", "pending": "⏳ ждёт оплаты", "expired": "❌ закрыт", "cancelled": "🚫 отменён", "refunded": "↩️ возврат"}
    via = METHOD_LABELS.get(o.get("paid_via", ""), o.get("paid_via", ""))
    via_str = f" ({via})" if via else ""
    amt = f"{o.get('stars', 0)} ⭐" if o.get("paid_via") == "stars" else f"{o['total']} {PAY_SIGN}"
    dt = time.strftime("%d.%m.%Y %H:%M", time.localtime(o.get("paid_at", o["created"])))
    dlv = len(o.get("delivered") or [])
    return (
        f"🧾 <b>Заказ №{o['id']}</b> — {names.get(o['status'], o['status'])}{via_str}\n"
        f"Сумма: <b>{amt}</b> · {dt}\n"
        f"Покупатель: {o.get('who', '—')}\n\n"
        f"{o.get('text', '')}\n\n"
        f"Выдача: {'отправлено (' + str(dlv) + ' сообщ.)' if dlv else 'нет / вручную'}"
    )


def _render_promos_text() -> str:
    lines = []
    now = time.time()
    for p in list_promos():
        code = p["code"]
        lbl = f"-{p['value']}%" if p["kind"] == "pct" else f"-{p['value']} {PAY_SIGN}"
        lim = f"{p.get('used', 0)}/{p['limit']}" if p.get("limit") else f"{p.get('used', 0)}/∞"
        exp = f" · до {time.strftime('%d.%m', time.localtime(p['expires']))}" if p.get("expires") else ""
        dead = " (истёк)" if p.get("expires") and now >= p["expires"] else ""
        lines.append(f"<code>{html.escape(code)}</code> · {lbl} · исп: {lim}{exp}{dead}")
    return (
        ("🎟 <b>Промокоды</b>\n\n" + "\n".join(lines) if lines else "Промокодов пока нет.")
        + "\n\nСоздать: <code>/promo SALE10 10% [лимит [дней]]</code>\n"
        "Скидка в ₽: <code>/promo GIFT 300 [лимит [дней]]</code>\n"
        "Удалить: <code>/promo del SALE10</code>"
    )


def _render_accounts_text(catalog: dict) -> str:
    known = {p["id"]: p for p in catalog.get("products", [])}
    summary = list_delivery_summary()
    lines = []
    for pid, product in known.items():
        cfg = summary.get(pid, {})
        st = "не настроен (ручная выдача)" if cfg.get("stock") is None else f"в наличии: <b>{cfg['stock']}</b> · выдано: {cfg.get('issued', 0)}"
        lines.append(f"<code>{pid}</code> · {html.escape(product['name'])} — {st}")
    return (
        "👤 <b>Аккаунты и загрузка таблиц</b>\n\n"
        + ("\n".join(lines) if lines else "Товаров пока нет. Добавьте первый товар через /add.")
        + "\n\n<b>Как пополнять:</b>\n"
        "1. Скиньте файл <code>.ods</code>, <code>.xlsx</code>, <code>.csv</code> или <code>.txt</code> прямо в чат (или после <code>/accounts id</code>).\n"
        "2. В строке можно передавать <code>логин:пароль</code>, либо колонки таблицы.\n\n"
        "Команды:\n"
        "• /base — база почт и выгрузка обновлённого <code>.ods</code> с проданными\n"
        "• /template — скачать готовый Excel-шаблон <code>.xlsx</code>\n"
        "• <code>/accounts id</code> — загрузить аккаунты в товар\n"
        "• <code>/accounts id list</code> — посмотреть очередь на выдачу\n"
        "• <code>/accounts id export</code> — выгрузить остаток в Excel\n"
        "• <code>/accounts id clear</code> — обнулить остаток\n"
        "• <code>/accounts id reset</code> — сбросить историю дублей (для тестов)"
    )[:3950]


def _render_sources_text() -> str:
    rows = sources_stats(15)
    lines = ["📈 <b>Источники трафика (UTM и рефералы)</b>\n"]
    if rows:
        for r in rows:
            sums = [
                s for s in (
                    f"{r['rub']} {PAY_SIGN}" if r["rub"] or not r["stars"] else "",
                    f"{r['stars']} ⭐" if r["stars"] else "",
                )
                if s
            ]
            lines.append(
                f"• <b>{html.escape(r['source'])}</b> — зашли: {r['users']} · купили: {r['buyers']} "
                f"({r['orders']} зак.) · {' + '.join(sums)}"
            )
    else:
        lines.append("Переходов по UTM-меткам и реферальным ссылкам пока не было.")
    bot_uname = STATE.get("username") or ""
    if bot_uname:
        lines.append(
            "\n<b>Готовые шаблоны ссылок для рекламы:</b>\n"
            f"• <code>https://t.me/{html.escape(bot_uname)}?start=src_channel</code>\n"
            f"• <code>https://t.me/{html.escape(bot_uname)}?start=src_ads</code>\n"
            "<i>Вместо channel/ads можно писать любую метку из латиницы, цифр, «_» и «-».</i>"
        )
    return "\n".join(lines)[:3950]


def _render_reviews_view(from_panel: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    summary = review_summary()
    recent = list_recent_reviews(8)
    chan = review_channel()
    delay = review_delay_minutes()
    lines = [
        "⭐ <b>Отзывы покупателей</b>\n",
        f"Всего: <b>{summary['count']}</b> · Средняя оценка: <b>{summary['avg']}/5</b> · В канале: <b>{summary['published']}</b>",
        f"Канал: {html.escape(chan) if chan else 'не задан (<code>/reviewchan @канал</code>)'}",
        f"Запрос после оплаты: {f'через {delay} мин.' if delay > 0 else 'выкл'}\n",
    ]
    pub_btns = []
    if recent:
        for r in recent:
            badge = "📢" if r["published"] else ("🙈" if r["hidden"] else "🆕")
            dt = time.strftime("%d.%m", time.localtime(r["created"]))
            comm = f" — «{html.escape(r['comment'][:80])}{'…' if len(r['comment']) > 80 else ''}»" if r["comment"] else ""
            lines.append(
                f"{badge} #{r['id']} · {'⭐' * r['rating']} · {html.escape(r['author'] or 'Покупатель')} "
                f"({html.escape(r['items_text'][:35])}) · {dt}{comm}"
            )
            if not r["published"] and not r["hidden"] and len(pub_btns) < 3:
                cb_act = "publist" if from_panel else "pub"
                pub_btns.append(InlineKeyboardButton(text=f"📢 Опубликовать #{r['id']}", callback_data=f"admrev:{cb_act}:{r['id']}"))
    else:
        lines.append("Отзывов пока нет.")

    kb_rows = []
    if pub_btns:
        kb_rows.append(pub_btns)
    if from_panel:
        kb_rows.append([
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:reviews"),
            InlineKeyboardButton(text="← Маркетинг", callback_data="adm:marketing"),
        ])
    return "\n".join(lines)[:3950], InlineKeyboardMarkup(inline_keyboard=kb_rows)


def _render_marketing_text() -> str:
    pct = ref_percent()
    sub = sub_bonus_config()
    sub_lbl = f"-{sub['value']}%" if sub["kind"] == "pct" else f"-{sub['value']} {PAY_SIGN}"
    sub_s = f"{html.escape(sub['channel'])} ({sub_lbl})" if sub["channel"] else "не настроен"
    ref_s = f"{pct}% от заказа друга" if pct > 0 else "выкл"
    chan = review_channel()
    delay = review_delay_minutes()
    delay_s = f"{delay} мин." if delay > 0 else "выкл"
    rev = review_summary()
    srcs = sources_stats(15)
    return (
        "📣 <b>Маркетинг и удержание</b>\n\n"
        f"👥 Реферальный промокод: <b>{ref_s}</b>\n"
        f"🎁 Бонус за подписку: <b>{sub_s}</b>\n"
        f"⭐ Отзывы: <b>{rev['count']}</b> (ср. {rev['avg']}/5) · канал: {html.escape(chan) if chan else 'не задан'} · "
        f"запрос: {delay_s}\n"
        f"📈 Источников трафика: <b>{len(srcs)}</b>\n\n"
        "<b>Команды настройки:</b>\n"
        "• <code>/refset 5</code> — % реферального промокода (или <code>off</code>)\n"
        "• <code>/subbonus @канал 10%</code> — скидка за подписку (или <code>off</code>)\n"
        "• <code>/reviewchan @канал</code> — канал для отзывов\n"
        "• <code>/reviewchan delay 120</code> — пауза запроса отзыва в минутах\n"
        "• /sources — аналитика по UTM-меткам · /reviews — отзывы"
    )


def _render_settings_text() -> str:
    dash = admin_dashboard_summary()
    gateways = [
        name for name, on in (("Platega", PLATEGA_ON), ("CryptoBot", CRYPTO_ON), ("Stars", stars_enabled())) if on
    ]
    st_stars = f"включены (1 ⭐ = {current_stars_rate():g} {PAY_SIGN})" if stars_enabled() else "выключены"
    ls = low_stock_threshold()
    rm = remind_after_minutes()
    rp = ref_percent()
    rd = review_delay_minutes()
    sup_label, sup_url = support_contact()
    sup_s = html.escape(sup_label) if sup_url else "чат с ботом"
    maint = maintenance_state()
    maint_s = (
        f"<b>ВКЛЮЧЕНЫ</b>" + (f" ({html.escape(maint['reason'])})" if maint["reason"] else "")
        if maint["on"] else "выкл"
    )
    uptime = _fmt_uptime(time.time() - float(STATE.get("started_at") or time.time()))
    ram_s = f" · RAM: {dash['ram_mb']} МБ" if dash.get("ram_mb") is not None else ""
    health_lines = []
    h = STATE.get("health")
    if isinstance(h, dict):
        d = h.get("disk") or {}
        disk_s = (
            f"{d['free_mb']} МБ ({d['free_pct']}%)"
            if d.get("free_mb") is not None else "н/д"
        )
        db_ok = "✅" if (h.get("db") or {}).get("ok") else "⚠️"
        api_ok = "✅" if (h.get("api") or {}).get("ok") else "⚠️"
        ext_h = h.get("ext_api") or {}
        ext_part = (
            f" · HTTPS {'✅' if ext_h.get('ok') else '⚠️'}"
            if ext_h and ext_h.get("detail") not in (None, "", "не задан", "не проверялось")
            else ""
        )
        health_lines.append(f"🩺 Watchdog: диск {disk_s} · БД {db_ok} · API {api_ok}{ext_part}")
        if h.get("issues"):
            health_lines.append("⚠️ Проблемы: " + "; ".join(html.escape(v) for v in h["issues"].values()))
    lm = last_db_maintenance()
    if lm and lm.get("ts"):
        ago = _fmt_uptime(time.time() - float(lm["ts"]))
        health_lines.append(
            f"🧹 Уборка БД ({ago} назад): −{lm.get('orders_pruned', 0)} зак., "
            f"−{lm.get('promos_pruned', 0)} пром."
        )
    extra_health = ("\n" + "\n".join(health_lines)) if health_lines else ""
    return (
        "⚙️ <b>Настройки и состояние бота</b>\n\n"
        f"💳 Оплата: {', '.join(gateways) or 'не настроена (ручной режим)'}\n"
        f"🔔 Вебхуки: {'включены' if WEBHOOK_ON else 'выкл (опрос раз в 20 с)'}\n"
        f"⭐ Telegram Stars: {st_stars}\n"
        f"⚠️ Малый остаток: {f'≤ {ls} шт.' if ls > 0 else 'выкл'}\n"
        f"⏰ Напоминание о неоплате: {f'через {rm} мин.' if rm > 0 else 'выкл'}\n"
        f"💬 Поддержка: {sup_s}\n"
        f"🔧 Техработы: {maint_s}\n"
        f"👥 Рефералы: {f'{rp}%' if rp > 0 else 'выкл'} · ⭐ Отзывы: {f'через {rd} мин.' if rd > 0 else 'выкл'}\n\n"
        f"🖥 Аптайм: {uptime} · База: {_fmt_size(dash['db_bytes'])}{ram_s}{extra_health}\n\n"
        "Команды: <code>/starsrate</code> · <code>/lowstock</code> · <code>/remind</code> · "
        "<code>/supportset</code> · <code>/maintenance</code> · <code>/webhooks</code>"
    )


def _admin_home_view(catalog: dict) -> tuple[str, InlineKeyboardMarkup]:
    dash = admin_dashboard_summary()
    sums = [
        s for s in (
            f"{dash['today_rub']} {PAY_SIGN}" if dash["today_rub"] or not dash["today_stars"] else "",
            f"{dash['today_stars']} ⭐" if dash["today_stars"] else "",
        )
        if s
    ]
    gateways = [
        name for name, on in (("Platega", PLATEGA_ON), ("CryptoBot", CRYPTO_ON), ("Stars", stars_enabled())) if on
    ]
    base_part = (
        f" · 🗂 База почт: {dash['mail_base_main']} (продано {dash['mail_base_sold']})"
        if dash["mail_base_total"] > 0 else ""
    )
    maint = maintenance_state()
    maint_line = "\n🔧 <b>РЕЖИМ ТЕХРАБОТ ВКЛЮЧЁН</b> — новые заказы закрыты (кроме админа)\n" if maint["on"] else ""
    text = (
        f"🛠 <b>Админ-панель — {html.escape(catalog.get('shop_name', 'Магазин'))}</b>\n"
        f"{maint_line}\n"
        f"💰 За 24 ч: <b>{dash['today_paid']}</b> зак. · {' + '.join(sums)}\n"
        f"⏳ Ждут оплаты: <b>{dash['pending']}</b> · 👥 Людей: {dash['users_total']}\n"
        f"📦 Товаров: {len(catalog.get('products', []))}{base_part}\n"
        f"💳 Оплата: {', '.join(gateways) or 'ручная'}" + (" · вебхуки ✅" if WEBHOOK_ON else "")
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
            InlineKeyboardButton(text="🧾 Заказы", callback_data="adm:orders"),
        ],
        [
            InlineKeyboardButton(text="📦 Товары", callback_data="adm:products"),
            InlineKeyboardButton(text="📁 База .ods", callback_data="adm:base"),
        ],
        [
            InlineKeyboardButton(text="👤 Аккаунты", callback_data="adm:accounts"),
            InlineKeyboardButton(text="🎟 Промокоды", callback_data="adm:promos"),
        ],
        [
            InlineKeyboardButton(text="📣 Маркетинг", callback_data="adm:marketing"),
            InlineKeyboardButton(text="⚙️ Настройки", callback_data="adm:settings"),
        ],
        [
            InlineKeyboardButton(text="🗄 Бэкап", callback_data="adm:backup"),
            InlineKeyboardButton(text="📖 Все команды", callback_data="adm:help"),
        ],
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:home"),
        ],
    ])
    return text, kb


async def _safe_edit_admin(call: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            raise


@router.message(Command("admin"))
async def admin_help(message: Message) -> None:
    catalog, _ = await read_catalog()
    text, kb = _admin_home_view(catalog)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("adm:"))
async def admin_panel_callback(call: CallbackQuery, bot: Bot) -> None:
    parts = call.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else "home"

    if action == "backup":
        await call.answer("Собираю резервную копию…")
        try:
            ok = await send_backup(bot, call.from_user.id, "🗄 Резервная копия SQLite-базы, ключей и настроек")
            if not ok:
                await bot.send_message(call.from_user.id, "Файлов базы пока нет.")
        except Exception as e:
            await bot.send_message(call.from_user.id, f"Не удалось собрать бэкап: {html.escape(str(e))}")
        return

    if action == "base_dl":
        if not mail_base_count():
            await call.answer("База почт пока пуста.", show_alert=True)
            return
        await call.answer("Отправляю .ods…")
        await _send_mail_base_ods(
            bot,
            call.from_user.id,
            "📊 Актуальная база (crowmail_pochty_sorted.ods) — проданные строки отмечены статусом, датой и покупателем.",
        )
        return

    if action == "template":
        await call.answer("Отправляю шаблон…")
        catalog, _ = await read_catalog()
        raw = build_template_xlsx(catalog)
        await bot.send_document(
            call.from_user.id,
            BufferedInputFile(raw, filename="shablon-akkauntov.xlsx"),
            caption="📋 Шаблон таблицы аккаунтов (.xlsx).",
        )
        return

    if action == "home":
        catalog, _ = await read_catalog()
        text, kb = _admin_home_view(catalog)
        await call.answer()
        await _safe_edit_admin(call, text, kb)
        return

    if action == "stats":
        total_u, active_u = user_counts()
        text = stats_text() + f"\n👥 Пользователей в базе: {total_u} (подписаны: {active_u})"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:stats"),
            InlineKeyboardButton(text="← Меню", callback_data="adm:home"),
        ]])
        await call.answer()
        await _safe_edit_admin(call, text, kb)
        return

    if action == "orders":
        recent = list_recent_orders(10)
        text = "🧾 <b>Последние заказы</b>\n\n" + _render_orders_text(recent)
        rows = []
        if recent:
            rows.append([
                InlineKeyboardButton(text=f"№{o['id']}", callback_data=f"adm:order:{o['id']}")
                for o in recent[:5]
            ])
        rows.append([
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:orders"),
            InlineKeyboardButton(text="← Меню", callback_data="adm:home"),
        ])
        await call.answer()
        await _safe_edit_admin(call, text, InlineKeyboardMarkup(inline_keyboard=rows))
        return

    if action == "order" and len(parts) == 3:
        o = get_order(parts[2])
        if not o:
            await call.answer("Заказ не найден.", show_alert=True)
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="← Заказы", callback_data="adm:orders"),
            InlineKeyboardButton(text="← Меню", callback_data="adm:home"),
        ]])
        await call.answer()
        await _safe_edit_admin(call, _render_order_details_text(o), kb)
        return

    if action == "products":
        catalog, _ = await read_catalog()
        text = "📦 <b>Товары и остатки</b>\n\n" + _render_products_text(catalog) + "\n\nДобавить: /add · Изменить цену: <code>/price id цена</code>"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:products"),
            InlineKeyboardButton(text="← Меню", callback_data="adm:home"),
        ]])
        await call.answer()
        await _safe_edit_admin(call, text, kb)
        return

    if action == "base":
        catalog, _ = await read_catalog()
        if not mail_base_count():
            text = (
                "📁 <b>База почт и ИИ-аккаунтов</b>\n\n"
                "База пока пуста. Скиньте файл <code>crowmail_pochty_sorted.ods</code> или любой простой список почт "
                "(<code>.ods</code>, <code>.xlsx</code>, <code>.csv</code>, <code>.txt</code>) прямо в чат."
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="← Меню", callback_data="adm:home")]])
        else:
            summary = _mail_base_summary_lines(catalog)
            text = (
                "📁 <b>База почт и ИИ-аккаунтов</b>\n\n"
                + "\n".join(summary)
                + "\n\nПривязать лист: <code>/base map Claude id</code>"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="📥 Скачать .ods", callback_data="adm:base_dl"),
                    InlineKeyboardButton(text="🔄 Синхронизировать", callback_data="adm:base_sync"),
                ],
                [InlineKeyboardButton(text="← Меню", callback_data="adm:home")],
            ])
        await call.answer()
        await _safe_edit_admin(call, text, kb)
        return

    if action == "base_sync":
        if not mail_base_count():
            await call.answer("База почт пока пуста.", show_alert=True)
            return
        catalog, _ = await read_catalog()
        by_id = {p["id"]: p for p in catalog.get("products", [])}
        smap = get_sheet_map()
        out = []
        for svc in MAIL_BASE_SERVICES:
            pid = resolve_sheet_product(svc, catalog, smap)
            if not pid or pid not in by_id:
                removed = _unlist_mail_base_rows(svc, pid=None)
                rem_s = f" (снято со склада: −{removed})" if removed else ""
                out.append(f"• <b>{svc}</b>: не привязан (<code>/base map {svc} id</code>){rem_s}")
                continue
            ready, added, dupes, removed = _sync_mail_base_sheet(svc, pid)
            extra = []
            if dupes:
                extra.append(f"дублей/выдано: {dupes}")
            if removed:
                extra.append(f"снято: −{removed}")
            extra_s = f", {', '.join(extra)}" if extra else ""
            out.append(f"• <b>{svc}</b> → {html.escape(by_id[pid]['name'])}: готово {ready} (+{added}{extra_s})")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="📥 Скачать .ods", callback_data="adm:base_dl"),
                InlineKeyboardButton(text="← База", callback_data="adm:base"),
            ],
            [InlineKeyboardButton(text="← Меню", callback_data="adm:home")],
        ])
        await call.answer("Синхронизировано")
        await _safe_edit_admin(call, "🔄 <b>Синхронизация базы со складом</b>\n\n" + "\n".join(out), kb)
        return

    if action == "accounts":
        catalog, _ = await read_catalog()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📋 Скачать шаблон .xlsx", callback_data="adm:template")],
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:accounts"),
                InlineKeyboardButton(text="← Меню", callback_data="adm:home"),
            ],
        ])
        await call.answer()
        await _safe_edit_admin(call, _render_accounts_text(catalog), kb)
        return

    if action == "promos":
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:promos"),
            InlineKeyboardButton(text="← Меню", callback_data="adm:home"),
        ]])
        await call.answer()
        await _safe_edit_admin(call, _render_promos_text(), kb)
        return

    if action == "marketing":
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="📈 Источники (UTM)", callback_data="adm:sources"),
                InlineKeyboardButton(text="⭐ Отзывы", callback_data="adm:reviews"),
            ],
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:marketing"),
                InlineKeyboardButton(text="← Меню", callback_data="adm:home"),
            ],
        ])
        await call.answer()
        await _safe_edit_admin(call, _render_marketing_text(), kb)
        return

    if action == "sources":
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:sources"),
            InlineKeyboardButton(text="← Маркетинг", callback_data="adm:marketing"),
        ]])
        await call.answer()
        await _safe_edit_admin(call, _render_sources_text(), kb)
        return

    if action == "reviews":
        text, kb = _render_reviews_view(from_panel=True)
        await call.answer()
        await _safe_edit_admin(call, text, kb)
        return

    if action in ("settings", "toggle_stars", "toggle_maint", "db_maint", "health_check"):
        if action == "toggle_stars":
            new_state = not stars_enabled()
            set_setting("stars_on", new_state)
            await call.answer("⭐ Stars включены" if new_state else "Stars выключены")
        elif action == "toggle_maint":
            cur = maintenance_state()
            new_on = not cur["on"]
            set_maintenance(new_on, cur["reason"] if new_on else "")
            await call.answer("🔧 Техработы включены" if new_on else "✅ Техработы выключены")
        elif action == "db_maint":
            res = run_db_maintenance()
            await call.answer(
                f"БД обслужена: −{res['orders_pruned']} зак., −{res['promos_pruned']} пром., "
                f"{_fmt_size(res['size_before'])} → {_fmt_size(res['size_after'])}",
                show_alert=True,
            )
        elif action == "health_check":
            rep = await collect_system_health()
            msg = "✅ Всё в норме" if rep["ok"] else f"⚠️ Найдено проблем: {len(rep['issues'])}"
            await call.answer(msg, show_alert=not rep["ok"])
        else:
            await call.answer()
        stars_btn = "⭐ Выкл Stars" if stars_enabled() else "⭐ Вкл Stars"
        maint_btn = "✅ Выкл техработы" if maintenance_state()["on"] else "🔧 Вкл техработы"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text=stars_btn, callback_data="adm:toggle_stars"),
                InlineKeyboardButton(text=maint_btn, callback_data="adm:toggle_maint"),
            ],
            [
                InlineKeyboardButton(text="🩺 Проверить VPS", callback_data="adm:health_check"),
                InlineKeyboardButton(text="🧹 Обслужить БД", callback_data="adm:db_maint"),
            ],
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:settings"),
                InlineKeyboardButton(text="← Меню", callback_data="adm:home"),
            ],
        ])
        await _safe_edit_admin(call, _render_settings_text(), kb)
        return

    if action == "help":
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="← Меню", callback_data="adm:home")]])
        await call.answer()
        await _safe_edit_admin(call, ADMIN_COMMANDS_TEXT, kb)
        return

    await call.answer()


@router.message(Command("products"))
async def list_products(message: Message) -> None:
    catalog, _ = await read_catalog()
    await message.answer(_render_products_text(catalog))


@router.message(Command("orders"))
async def list_orders(message: Message) -> None:
    await message.answer(_render_orders_text(list_recent_orders(10)))


@router.message(Command("order"))
async def order_details(message: Message, command: CommandObject) -> None:
    oid = (command.args or "").strip().lstrip("№")
    o = get_order(oid)
    if not o:
        await message.answer("Формат: <code>/order номер</code>. Список заказов: /orders")
        return
    await message.answer(_render_order_details_text(o))


def _normalize_channel_target(raw: str) -> str | None:
    s = (raw or "").strip()
    m = re.fullmatch(r"https?://t\.me/([A-Za-z][A-Za-z0-9_]{3,})", s)
    if m:
        return "@" + m.group(1)
    if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,}", s):
        return s
    if re.fullmatch(r"-?\d{5,20}", s):
        return s
    return None


@router.message(Command("sources"))
async def cmd_sources(message: Message) -> None:
    await message.answer(_render_sources_text())


@router.message(Command("reviews"))
async def cmd_reviews(message: Message) -> None:
    text, kb = _render_reviews_view(from_panel=False)
    await message.answer(text, reply_markup=kb if kb.inline_keyboard else None)


@router.message(Command("refset"))
async def cmd_refset(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip().lower().rstrip("%")
    if not arg:
        cur = ref_percent()
        st = f"<b>{cur}%</b> от оплаченного заказа друга (персональный промокод)" if cur > 0 else "<b>выключена</b>"
        await message.answer(
            f"👥 Реферальная программа: {st}\n\n"
            "Изменить процент (1–50%): <code>/refset 5</code>\n"
            "Отключить: <code>/refset off</code>"
        )
        return
    if arg in ("off", "0", "выкл"):
        set_setting("ref_pct", 0)
        await message.answer("Реферальная программа отключена (выданные ранее промокоды продолжают действовать).")
        return
    if not arg.isdigit() or not 1 <= int(arg) <= 50:
        await message.answer("Укажите целое число от 1 до 50 (или <code>off</code>), например: <code>/refset 5</code>")
        return
    val = int(arg)
    set_setting("ref_pct", val)
    await message.answer(f"✅ Реферальный бонус сохранён: <b>{val}%</b> от оплаченного заказа друга.")


async def _set_review_delay(message: Message, raw: str) -> None:
    arg = (raw or "").strip().lower()
    if arg in ("off", "0", "выкл"):
        set_setting("review_delay_min", 0)
        await message.answer("Автоматические запросы отзывов отключены.")
        return
    if not arg.isdigit() or not 1 <= int(arg) <= 2880:
        await message.answer("Укажите паузу в минутах (от 1 до 2880) или <code>off</code>, например: <code>/reviewchan delay 120</code>")
        return
    mins = int(arg)
    set_setting("review_delay_min", mins)
    await message.answer(f"✅ Запрос отзыва будет отправляться через <b>{mins} мин.</b> после оплаты.")


@router.message(Command("reviewdelay"))
async def cmd_reviewdelay(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    if not arg:
        cur = review_delay_minutes()
        st = f"через <b>{cur} мин.</b> после оплаты" if cur > 0 else "<b>выключены</b>"
        await message.answer(
            f"💬 Запросы отзывов: {st}\n\n"
            "Изменить: <code>/reviewdelay 120</code> · Выключить: <code>/reviewdelay off</code>"
        )
        return
    await _set_review_delay(message, arg)


@router.message(Command("reviewchan"))
async def cmd_reviewchan(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    if not raw:
        chan = review_channel()
        delay = review_delay_minutes()
        await message.answer(
            "⭐ <b>Настройки отзывов</b>\n\n"
            f"Канал для публикации: <b>{html.escape(chan) if chan else 'не задан'}</b>\n"
            f"Запрос после оплаты: <b>{f'через {delay} мин.' if delay > 0 else 'выкл'}</b>\n\n"
            "Указать канал: <code>/reviewchan @my_reviews</code> (или ID <code>-100...</code>)\n"
            "Убрать канал: <code>/reviewchan off</code>\n"
            "Изменить паузу: <code>/reviewchan delay 120</code> (или <code>/reviewchan delay off</code>)"
        )
        return
    parts = raw.split()
    if parts[0].lower() in ("delay", "пауза"):
        if len(parts) < 2:
            await message.answer("Формат: <code>/reviewchan delay 120</code> (минут) или <code>/reviewchan delay off</code>")
            return
        await _set_review_delay(message, parts[1])
        return
    if parts[0].lower() in ("off", "выкл", "none", "del"):
        set_setting("review_channel", "")
        await message.answer("Канал для публикации отзывов отключён (сами отзывы по-прежнему сохраняются в /reviews).")
        return
    target = _normalize_channel_target(parts[0])
    if not target:
        await message.answer(
            "Укажите публичный канал (<code>@username</code> / ссылка <code>https://t.me/...</code>) "
            "или числовой ID канала (<code>-100...</code>)."
        )
        return
    set_setting("review_channel", target)
    await message.answer(
        f"✅ Канал отзывов сохранён: <code>{html.escape(target)}</code>.\n\n"
        "Добавьте бота в администраторы этого канала с правом публикации сообщений — тогда кнопка "
        "«📢 Опубликовать в канал» под отзывами сможет отправлять их туда."
    )


@router.message(Command("subbonus"))
async def cmd_subbonus(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    if not raw:
        cfg = sub_bonus_config()
        if cfg["channel"]:
            lbl = f"-{cfg['value']}%" if cfg["kind"] == "pct" else f"-{cfg['value']} {PAY_SIGN}"
            link_s = f"\nСсылка: {html.escape(cfg['link'])}" if cfg["link"] else ""
            st = f"<b>включён</b> · канал: <code>{html.escape(cfg['channel'])}</code> · скидка: <b>{lbl}</b>{link_s}"
        else:
            st = "<b>не настроен</b>"
        await message.answer(
            f"🎁 <b>Бонус за подписку на канал</b>\nСтатус: {st}\n\n"
            "Включить (публичный канал):\n<code>/subbonus @my_channel 10%</code>\n"
            "Скидка в рублях:\n<code>/subbonus @my_channel 100</code>\n"
            "Закрытый канал (ID + инвайт-ссылка):\n<code>/subbonus -1001234567890 10% https://t.me/+Invite</code>\n"
            "Отключить: <code>/subbonus off</code>"
        )
        return
    parts = raw.split()
    if parts[0].lower() in ("off", "выкл", "none", "del"):
        set_setting("sub_bonus", {"channel": "", "link": "", "kind": "pct", "value": 10})
        await message.answer("Бонус за подписку на канал отключён.")
        return
    target = _normalize_channel_target(parts[0])
    if not target:
        await message.answer("Первый аргумент должен быть каналом: <code>@username</code>, ссылка <code>https://t.me/...</code> или ID <code>-100...</code>.")
        return
    kind, val = "pct", 10
    if len(parts) >= 2:
        spec = parts[1].strip().replace("₽", "").replace("р", "")
        if spec.endswith("%") and spec[:-1].isdigit() and 1 <= int(spec[:-1]) <= 90:
            kind, val = "pct", int(spec[:-1])
        elif spec.isdigit() and 1 <= int(spec) <= 100000:
            kind, val = "fix", int(spec)
        else:
            await message.answer("Укажите скидку как <code>10%</code> (1–90%) или число в рублях, например <code>100</code>.")
            return
    link = ""
    if len(parts) >= 3:
        if parts[2].startswith(("https://", "http://", "tg://")):
            link = parts[2]
        else:
            await message.answer("Ссылка на канал должна начинаться с <code>https://t.me/...</code>.")
            return
    elif target.startswith("@"):
        link = f"https://t.me/{target[1:]}"
    set_setting("sub_bonus", {"channel": target, "link": link, "kind": kind, "value": val})
    lbl = f"-{val}%" if kind == "pct" else f"-{val} {PAY_SIGN}"
    await message.answer(
        f"✅ Бонус за подписку настроен!\n"
        f"Канал: <code>{html.escape(target)}</code> · Скидка: <b>{lbl}</b>"
        + (f"\nКнопка-ссылка: {html.escape(link)}" if link else "")
        + "\n\nВажно: добавьте бота в администраторы канала, чтобы он мог проверять подписку покупателей."
    )


@router.callback_query(F.data.startswith("admrev:"))
async def admin_review_callback(call: CallbackQuery, bot: Bot) -> None:
    parts = call.data.split(":", 2)
    if len(parts) != 3 or not parts[2].isdigit():
        await call.answer()
        return
    act, rid = parts[1], int(parts[2])
    rev = get_review(rid)
    if not rev:
        await call.answer("Отзыв не найден.", show_alert=True)
        return
    if act in ("pub", "publist"):
        if rev["published"]:
            await call.answer("Этот отзыв уже опубликован.", show_alert=True)
            return
        chan = review_channel()
        if not chan:
            await call.answer("Сначала задайте канал командой /reviewchan @канал", show_alert=True)
            return
        stars = "⭐" * rev["rating"]
        author = html.escape(rev["author"] or "Покупатель")
        items = html.escape(rev["items_text"] or "Покупка")
        body = f"\n\n«{html.escape(rev['comment'])}»" if rev.get("comment") else ""
        bot_uname = STATE.get("username") or ""
        footer = f"\n\n🛍 Магазин: @{html.escape(bot_uname)}" if bot_uname else ""
        post_text = f"{stars} <b>Новый отзыв</b>\n\n👤 {author}\n📦 {items}{body}{footer}"
        try:
            await bot.send_message(chan, post_text)
        except Exception as e:
            logging.exception("Не удалось опубликовать отзыв #%s в %s", rid, chan)
            await call.answer(
                f"Не удалось отправить в {chan} (добавьте бота в админы канала): {str(e)[:120]}",
                show_alert=True,
            )
            return
        set_review_status(rid, published=True, hidden=False)
        await call.answer("📢 Опубликовано в канал!")
        if act == "publist":
            text, kb = _render_reviews_view(from_panel=True)
            await _safe_edit_admin(call, text, kb)
        else:
            try:
                cur_text = call.message.html_text if hasattr(call.message, "html_text") else html.escape(call.message.text or "")
                await call.message.edit_text(f"{cur_text}\n\n📢 <b>Опубликовано в {html.escape(chan)}</b>")
            except Exception:
                pass
        return
    if act == "hide":
        set_review_status(rid, hidden=True)
        await call.answer("Отзыв скрыт.")
        try:
            cur_text = call.message.html_text if hasattr(call.message, "html_text") else html.escape(call.message.text or "")
            await call.message.edit_text(f"{cur_text}\n\n🙈 <i>Отзыв скрыт</i>")
        except Exception:
            pass
        return
    await call.answer()


@router.message(Command("supportset"))
async def cmd_supportset(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    if not raw:
        label, url = support_contact()
        st = f"<b>{html.escape(label)}</b> ({html.escape(url)})" if url else "<b>чат внутри бота</b>"
        await message.answer(
            f"💬 <b>Аккаунт поддержки:</b> {st}\n\n"
            "Указать аккаунт: <code>/supportset @gytfelsupport</code>\n"
            "Или ссылкой: <code>/supportset https://t.me/gytfelsupport</code>\n"
            "Вернуть сообщения в бота: <code>/supportset off</code>"
        )
        return
    if raw.lower() in ("off", "выкл", "none", "del", "bot", "бот"):
        set_setting("support_contact", "")
        await message.answer("✅ Кнопка поддержки переключена обратно на сообщения в чате с ботом.")
        return
    val = raw.split()[0]
    m_url = re.fullmatch(r"https?://t\.me/([A-Za-z][A-Za-z0-9_]{3,})", val)
    if m_url:
        saved = "@" + m_url.group(1)
    elif re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,}", val):
        saved = val
    elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", val):
        saved = "@" + val
    elif val.lower().startswith(("https://", "http://", "tg://")):
        saved = val
    else:
        await message.answer("Укажите корректный ник (<code>@username</code>) или ссылку <code>https://t.me/...</code>.")
        return
    set_setting("support_contact", saved)
    label, url = support_contact()
    await message.answer(
        f"✅ Аккаунт поддержки обновлён: <b>{html.escape(label)}</b>\n"
        f"Ссылка: {html.escape(url)}\n\n"
        "Кнопки в мини-приложении и команда /support теперь ведут на него."
    )


@router.message(Command("maintenance"))
async def cmd_maintenance(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    if not raw:
        st = maintenance_state()
        status_s = "<b>ВКЛЮЧЕНЫ</b>" if st["on"] else "<b>выключены</b>"
        reason_s = f"\nПричина: {html.escape(st['reason'])}" if st["on"] and st["reason"] else ""
        await message.answer(
            f"🔧 <b>Режим техработ:</b> {status_s}{reason_s}\n\n"
            "Включить: <code>/maintenance on</code>\n"
            "С причиной: <code>/maintenance on Обновляем цены, вернёмся через 15 минут</code>\n"
            "Выключить: <code>/maintenance off</code>\n\n"
            "<i>Во время техработ новые заказы закрыты для покупателей, но вы (админ) можете тестировать магазин, "
            "а уже купленные товары в Кабинете остаются доступны.</i>"
        )
        return
    parts = raw.split(None, 1)
    head = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if head in ("off", "выкл", "0", "stop", "стоп", "open"):
        set_maintenance(False)
        await message.answer("✅ <b>Режим техработ выключен.</b> Магазин снова принимает заказы.")
        return
    if head in ("on", "вкл", "1", "start", "close"):
        st = set_maintenance(True, rest)
    else:
        st = set_maintenance(True, raw)
    reason_line = f"\nТекст для покупателей: <i>{html.escape(st['reason'])}</i>" if st["reason"] else ""
    await message.answer(
        f"🔧 <b>Режим техработ включён.</b>{reason_line}\n\n"
        "Новые заказы и оплаты временно закрыты (вы как админ можете тестировать, "
        "а Кабинет с уже купленными товарами продолжает работать).\n"
        "Открыть магазин обратно: <code>/maintenance off</code>"
    )


@router.message(Command("starsrate"))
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
        set_setting("stars_on", False)
        await message.answer("Telegram Stars выключены в выборе оплаты.")
        return
    if arg in ("on", "вкл"):
        set_setting("stars_on", True)
        await message.answer(f"⭐ Telegram Stars включены (1 ⭐ = {current_stars_rate():g} {PAY_SIGN}).")
        return
    try:
        rate = float(arg.replace(",", "."))
        if not 0.01 <= rate <= 10000:
            raise ValueError
    except ValueError:
        await message.answer("Формат: <code>/starsrate 2</code> (рублей за 1 ⭐), или <code>off</code>/<code>on</code>.")
        return
    set_setting("stars_rate", rate)
    set_setting("stars_on", True)
    await message.answer(f"✅ Курс Stars сохранён: <b>1 ⭐ = {rate:g} {PAY_SIGN}</b>.")


@router.message(Command("lowstock"))
async def cmd_lowstock(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip().lower()
    if not arg:
        cur = low_stock_threshold()
        st = f"при остатке ≤ <b>{cur} шт.</b>" if cur > 0 else "<b>выключены</b>"
        await message.answer(
            f"⚠️ Предупреждения о малом остатке: {st}\n\n"
            "Изменить порог: <code>/lowstock 5</code>\n"
            "Отключить: <code>/lowstock off</code>"
        )
        return
    if arg in ("off", "0", "выкл"):
        set_setting("low_stock_threshold", 0)
        await message.answer("Предупреждения о малом остатке отключены (о полном окончании 0 шт. бот всё равно сообщит).")
        return
    if not arg.isdigit() or not 1 <= int(arg) <= 1000:
        await message.answer("Укажите целое число от 1 до 1000 или <code>off</code>, например: <code>/lowstock 5</code>")
        return
    val = int(arg)
    set_setting("low_stock_threshold", val)
    await message.answer(f"✅ Буду предупреждать, когда у товара останется <b>≤ {val} шт.</b>")


@router.message(Command("remind"))
async def cmd_remind(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip().lower()
    if not arg:
        cur = remind_after_minutes()
        st = f"через <b>{cur} мин.</b>" if cur > 0 else "<b>выключены</b>"
        await message.answer(
            f"⏰ Напоминание о неоплаченном заказе: {st}\n\n"
            "Изменить задержку (в минутах): <code>/remind 12</code>\n"
            "Отключить: <code>/remind off</code>"
        )
        return
    if arg in ("off", "0", "выкл"):
        set_setting("remind_after_min", 0)
        await message.answer("Напоминания о неоплаченных заказах отключены.")
        return
    if not arg.isdigit() or not 1 <= int(arg) <= 180:
        await message.answer("Укажите количество минут от 1 до 180 или <code>off</code>, например: <code>/remind 12</code>")
        return
    val = int(arg)
    set_setting("remind_after_min", val)
    await message.answer(f"✅ Напоминание о неоплаченном заказе придёт покупателю через <b>{val} мин.</b> (один раз).")


@router.message(Command("webhooks"))
async def cmd_webhooks(message: Message) -> None:
    if not WEBHOOK_ON:
        await message.answer(
            "Сначала задайте в /etc/shopbot.env строку WEBHOOK_SECRET=случайная_строка "
            "и перезапустите бота (команда есть в инструкции)."
        )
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
        "Адреса секретные, никому их не показывайте."
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    total_u, active_u = user_counts()
    await message.answer(stats_text() + f"\n👥 Пользователей в базе: {total_u} (подписаны: {active_u})")


@router.message(Command("backup"))
async def cmd_backup(message: Message, bot: Bot) -> None:
    try:
        ok = await send_backup(bot, message.from_user.id, "🗄 Резервная копия SQLite-базы, ключей и настроек")
    except Exception as e:
        await message.answer(f"Не удалось собрать бэкап: {html.escape(str(e))}")
        return
    if not ok:
        await message.answer("Файлов базы пока нет.")


@router.message(Command("promo"))
async def cmd_promo(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if not parts:
        await message.answer(_render_promos_text())
        return
    if parts[0].lower() in ("del", "delete", "-") and len(parts) >= 2:
        code = parts[1].upper()
        if not delete_promo(code):
            await message.answer("Промокод не найден.")
            return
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
    save_promo({
        "code": code,
        "kind": "pct" if is_pct else "fix",
        "value": val,
        "limit": limit,
        "used": 0,
        "expires": expires,
        "min_total": 0,
    })
    lbl = f"-{val}%" if is_pct else f"-{val} {PAY_SIGN}"
    await message.answer(
        f"✅ Промокод <code>{code}</code> создан: {lbl}"
        + (f", лимит {limit}" if limit else ", без лимита")
        + (f", на {days} дн." if days else "") + "."
    )


@router.message(Command("broadcast"))
async def broadcast_start(message: Message, state: FSMContext) -> None:
    _, active = user_counts()
    if not active:
        await message.answer("Активных получателей пока нет (база пополняется, когда пользователи открывают бота или Mini App).")
        return
    await state.set_state(Broadcast.wait)
    await message.answer(f"Пришлите сообщение для рассылки (текст, фото или файл). Отмена: /cancel\n\nАктивных получателей: <b>{active}</b>")


@router.message(Broadcast.wait)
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
    _, active = user_counts()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"✅ Отправить ({active})", callback_data="bc:send"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="bc:cancel"),
    ]])
    await message.answer("Подтвердите запуск рассылки (к ней автоматически добавится кнопка отписки):", reply_markup=kb)


async def run_broadcast(bot: Bot, payload: dict) -> None:
    targets = active_user_ids()
    unsub_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔕 Отписаться от рассылки", callback_data="unsub:1")]])
    ok, fail = 0, 0
    for uid in targets:
        try:
            if payload["kind"] == "text":
                await bot.send_message(uid, escape_html_truncate(payload["text"], 4000), reply_markup=unsub_kb)
            elif payload["kind"] == "photo":
                cap = escape_html_truncate(payload.get("caption", ""), 1000) or None
                await bot.send_photo(uid, payload["file_id"], caption=cap, reply_markup=unsub_kb)
            else:
                cap = escape_html_truncate(payload.get("caption", ""), 1000) or None
                await bot.send_document(uid, payload["file_id"], caption=cap, reply_markup=unsub_kb)
            ok += 1
        except Exception as e:
            retry = getattr(e, "retry_after", None)
            if retry:
                await asyncio.sleep(float(retry) + 0.5)
                try:
                    if payload["kind"] == "text":
                        await bot.send_message(uid, escape_html_truncate(payload["text"], 4000), reply_markup=unsub_kb)
                    elif payload["kind"] == "photo":
                        cap = escape_html_truncate(payload.get("caption", ""), 1000) or None
                        await bot.send_photo(uid, payload["file_id"], caption=cap, reply_markup=unsub_kb)
                    else:
                        cap = escape_html_truncate(payload.get("caption", ""), 1000) or None
                        await bot.send_document(uid, payload["file_id"], caption=cap, reply_markup=unsub_kb)
                    ok += 1
                    continue
                except Exception:
                    pass
            fail += 1
            if "forbidden" in str(e).lower() or "blocked" in str(e).lower():
                set_user_unsub(uid, True)
        await asyncio.sleep(0.05)
    try:
        await bot.send_message(ADMIN_ID, f"📢 Рассылка завершена: доставлено <b>{ok}</b>, не доставлено/заблокировали <b>{fail}</b>.")
    except Exception:
        logging.exception("Не удалось отправить отчёт о рассылке")


@router.callback_query(F.data.startswith("bc:"))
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


@router.message(Command("delivery"))
async def cmd_delivery(message: Message, command: CommandObject) -> None:
    catalog, _ = await read_catalog()
    known = {p["id"]: p for p in catalog["products"]}
    parts = (command.args or "").split(maxsplit=1)
    if not parts:
        summary = list_delivery_summary()
        lines = []
        for pid, product in known.items():
            cfg = summary.get(pid, {})
            what = []
            if cfg.get("text"):
                what.append("текст")
            if cfg.get("stock") is not None:
                what.append(f"аккаунтов/ключей: {cfg['stock']}")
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
    set_delivery_text(parts[0], "" if parts[1].strip() == "-" else parts[1].strip()[:3500])
    await message.answer("✅ Сохранено. Текст хранится только на сервере, в GitHub он не попадает.")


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


def _unlist_mail_base_rows(sheet: str, pid: str | None = None) -> int:
    """Снимает с очереди продаж строки листа mail_base, которые стали недоступны (пауза/бан/занят/продан и т.п.)."""
    rows = list_mail_base(sheet).get(sheet, [])
    to_remove: list[tuple[str, str]] = []
    unlinked_keys: list[str] = []
    for r in rows:
        if mail_row_to_entry(r) is not None:
            continue
        old_pid = r.get("product_id") or ""
        old_hash = r.get("entry_hash") or ""
        if old_pid and old_hash:
            to_remove.append((old_pid, old_hash))
            if not is_real_sold_status(r.get("status", "")):
                unlinked_keys.append(r["email_key"])
        svc_pw = str(r.get("service_password") or "").strip()
        if pid and svc_pw:
            fallback_hash = account_hash({"login": r["email"], "password": svc_pw})
            to_remove.append((pid, fallback_hash))
    removed = remove_delivery_items_by_hashes(to_remove)
    if unlinked_keys:
        clear_mail_base_sync_links(sheet, unlinked_keys)
    return removed


def _sync_mail_base_sheet(sheet: str, pid: str) -> tuple[int, int, int, int]:
    """Синхронизирует лист mail_base со складом товара: снимает паузу/бан/устаревшее и догружает готовые."""
    rows = list_mail_base(sheet).get(sheet, [])
    entries, links = [], []
    stale_remove: list[tuple[str, str]] = []
    unlinked_keys: list[str] = []
    for r in rows:
        old_pid = r.get("product_id") or ""
        old_hash = r.get("entry_hash") or ""
        entry = mail_row_to_entry(r)
        if not entry:
            if old_pid and old_hash:
                stale_remove.append((old_pid, old_hash))
                if not is_real_sold_status(r.get("status", "")):
                    unlinked_keys.append(r["email_key"])
            svc_pw = str(r.get("service_password") or "").strip()
            if svc_pw:
                stale_remove.append((pid, account_hash({"login": r["email"], "password": svc_pw})))
            continue
        new_hash = account_hash(entry)
        if old_pid and old_hash and (old_pid, old_hash) != (pid, new_hash):
            stale_remove.append((old_pid, old_hash))
        entries.append(entry)
        links.append((r["email_key"], new_hash))

    removed = remove_delivery_items_by_hashes(stale_remove)
    if unlinked_keys:
        clear_mail_base_sync_links(sheet, unlinked_keys)
    if not entries:
        return 0, 0, 0, removed
    added, dupes = add_accounts_to_product(pid, entries)
    mark_mail_base_synced(sheet, pid, links)
    return len(entries), added, dupes, removed


def _mail_base_summary_lines(catalog: dict) -> list[str]:
    base = list_mail_base()
    smap = get_sheet_map()
    by_id = {p["id"]: p for p in catalog.get("products", [])}
    lines = []
    main_rows = base.get(MAIL_BASE_MAIN, [])
    if main_rows:
        lines.append(f"• <b>{MAIL_BASE_MAIN}</b>: {len(main_rows)} почт")
    for svc in MAIL_BASE_SERVICES:
        rows = base.get(svc, [])
        if not rows:
            continue
        sold = sum(1 for r in rows if is_real_sold_status(r.get("status", "")))
        paused = sum(1 for r in rows if is_sold_status(r.get("status", "")) and not is_real_sold_status(r.get("status", "")))
        ready = sum(1 for r in rows if mail_row_to_entry(r) is not None)
        pid = resolve_sheet_product(svc, catalog, smap)
        if pid and pid in by_id:
            link = f"→ {html.escape(by_id[pid]['name'])} (<code>{html.escape(pid)}</code>, в продаже: {stock_of(pid) or 0})"
        else:
            link = f"не привязан (<code>/base map {svc} id</code>)"
        pause_s = f" · снято/пауза: {paused}" if paused else ""
        lines.append(f"• <b>{svc}</b>: {len(rows)} строк · готово: {ready} · продано: {sold}{pause_s} · {link}")
    return lines


def _build_simple_mail_import_report(fname: str, rows: list[dict]) -> str:
    """Дописывает простой список почт в «Почты» и создаёт черновики на листах Claude / Gemini / ChatGPT."""
    st = upsert_mail_base_rows(MAIL_BASE_MAIN, rows, preserve_existing_status=True)
    new_rows = st["new_rows"]
    svc_added: list[str] = []
    if new_rows:
        drafts = [
            {
                "row_num": r["row_num"],
                "email": r["email"],
                "mail_password": r["mail_password"],
                "service_password": "",
                "plan": "",
                "status": "",
                "date_info": "",
                "buyer": "",
                "note": "",
            }
            for r in new_rows
        ]
        for svc in MAIL_BASE_SERVICES:
            sst = upsert_mail_base_rows(svc, drafts, only_new=True)
            if sst["added"]:
                svc_added.append(f"{svc} (+{sst['added']})")
    num_range = ""
    if st["added"] and st["first_num"]:
        num_range = f" (№{st['first_num']})" if st["first_num"] == st["last_num"] else f" (№{st['first_num']}–№{st['last_num']})"
    extra_parts = []
    if st["updated"]:
        extra_parts.append(f"обновлено: {st['updated']}")
    if st["dupes"]:
        extra_parts.append(f"дублей пропущено: {st['dupes']}")
    if st["kept_sold"]:
        extra_parts.append(f"проданных не тронуто: {st['kept_sold']}")
    extra_s = f", {', '.join(extra_parts)}" if extra_parts else ""
    lines = [
        f"• <b>{MAIL_BASE_MAIN}</b>: +{st['added']} новых{num_range}{extra_s} → всего {st['total_in_sheet']} шт.",
    ]
    if svc_added:
        lines.append(f"• Черновики на листах ИИ: {', '.join(svc_added)}")
    elif not st["added"]:
        lines.append("• Новых почт не было — существующие записи и отметки о продажах сохранены.")
    return (
        f"📥 <b>Почты из {html.escape(fname)} добавлены в базу</b>\n\n"
        + "\n".join(lines)
        + "\n\nСкачать объединённый файл (чтобы дописать пароли ИИ): /base"
    )


async def _handle_mail_base_import(message: Message, fname: str, sheets: list[tuple[str, list[list[str]]]], catalog: dict) -> None:
    parsed = parse_mail_base_sheets(sheets)
    if not parsed:
        await message.answer(f"В файле «{html.escape(fname)}» не нашлось строк с почтами.")
        return
    smap = get_sheet_map()
    by_id = {p["id"]: p for p in catalog.get("products", [])}
    lines = []
    main_new_rows: list[dict] = []
    if MAIL_BASE_MAIN in parsed:
        st = upsert_mail_base_rows(MAIL_BASE_MAIN, parsed[MAIL_BASE_MAIN])
        main_new_rows = st["new_rows"]
        num_range = ""
        if st["added"] and st["first_num"]:
            num_range = f" №{st['first_num']}" if st["first_num"] == st["last_num"] else f" №{st['first_num']}–№{st['last_num']}"
        parts_info = [f"+{st['added']} новых{num_range}"]
        if st["updated"]:
            parts_info.append(f"обновл.: {st['updated']}")
        if st["kept_sold"]:
            parts_info.append(f"проданных не тронуто: {st['kept_sold']}")
        lines.append(f"• <b>{MAIL_BASE_MAIN}</b>: {st['total']} строк ({', '.join(parts_info)}) → всего {st['total_in_sheet']} шт.")
    unmapped = []
    for svc in MAIL_BASE_SERVICES:
        svc_in_file = parsed.get(svc)
        if svc_in_file is None and not main_new_rows:
            continue
        explicit_keys = {str(r.get("email") or "").strip().lower() for r in (svc_in_file or [])}
        draft_from_main = [
            {
                "row_num": r["row_num"],
                "email": r["email"],
                "mail_password": r["mail_password"],
                "service_password": "",
                "plan": "",
                "status": "",
                "date_info": "",
                "buyer": "",
                "note": "",
            }
            for r in main_new_rows
            if r["email"].strip().lower() not in explicit_keys
        ]
        cloned_added = 0
        st = {"total": 0, "added": 0, "updated": 0, "kept_sold": 0, "total_in_sheet": 0}
        if svc_in_file is not None:
            st = upsert_mail_base_rows(svc, svc_in_file)
        if draft_from_main:
            cst = upsert_mail_base_rows(svc, draft_from_main, only_new=True)
            cloned_added = cst["added"]
            st["total_in_sheet"] = cst["total_in_sheet"]
        if svc_in_file is None and not cloned_added:
            continue
        rows = list_mail_base(svc).get(svc, [])
        ready = sum(1 for r in rows if mail_row_to_entry(r) is not None)
        sold = sum(1 for r in rows if is_real_sold_status(r.get("status", "")))
        paused = sum(1 for r in rows if is_sold_status(r.get("status", "")) and not is_real_sold_status(r.get("status", "")))
        pid = resolve_sheet_product(svc, catalog, smap)
        clone_s = f", черновиков из «{MAIL_BASE_MAIN}»: +{cloned_added}" if cloned_added else ""
        pause_s = f" · пауза/бан: {paused}" if paused else ""
        if pid and pid in by_id:
            _, added, dupes, removed = _sync_mail_base_sheet(svc, pid)
            extra = []
            if dupes:
                extra.append(f"дублей/выдано: {dupes}")
            if removed:
                extra.append(f"снято с продажи: −{removed}")
            extra_s = f", {', '.join(extra)}" if extra else ""
            lines.append(
                f"• <b>{svc}</b> → {html.escape(by_id[pid]['name'])} (<code>{html.escape(pid)}</code>): "
                f"{len(rows)} шт. · готово: {ready} (+{added}{extra_s}) · продано: {sold}{pause_s}{clone_s}"
            )
        else:
            removed = _unlist_mail_base_rows(svc, pid=None)
            rem_s = f" · снято с продажи: −{removed}" if removed else ""
            if ready > 0:
                unmapped.append(f"<code>/base map {svc} id</code>")
            lines.append(
                f"• <b>{svc}</b>: {len(rows)} шт. · готово: {ready} · продано: {sold}{pause_s}{rem_s}{clone_s}"
                + (f" (пароль {svc} заполнен — привяжите товар)" if ready else f" (заполните «Пароль {svc}»)")
            )
    note = ""
    if unmapped:
        note = "\n\nПривязать листы к товарам:\n" + "\n".join(unmapped)
    await message.answer(
        f"📥 <b>База {html.escape(fname)} сохранена</b>\n\n"
        + "\n".join(lines)
        + note
        + "\n\nСкачать актуальную таблицу с отметками: /base"
    )


async def _send_mail_base_ods(bot: Bot, chat_id: int, caption: str) -> None:
    base = list_mail_base()
    smap = get_sheet_map()
    live_queued: dict[str, set[str]] = {}
    for rows in base.values():
        for r in rows:
            pid = r.get("product_id") or ""
            if pid and pid not in live_queued:
                live_queued[pid] = existing_queued_hashes(pid)
    raw = build_mail_base_ods(base, live_queued, smap)
    await bot.send_document(
        chat_id,
        BufferedInputFile(raw, filename="crowmail_pochty_sorted.ods"),
        caption=caption,
    )


@router.message(Command("base"))
async def cmd_base(message: Message, command: CommandObject, bot: Bot) -> None:
    catalog, _ = await read_catalog()
    by_id = {p["id"]: p for p in catalog.get("products", [])}
    parts = (command.args or "").split()
    sub = parts[0].lower() if parts else ""

    if sub == "map":
        if len(parts) != 3:
            await message.answer(
                "Формат: <code>/base map Claude id_товара</code>\n"
                "Листы: Claude, Gemini, ChatGPT. Отвязать: <code>/base map Claude off</code>\n"
                "Список id товаров: /products"
            )
            return
        canon = MAIL_BASE_SHEET_CANON.get(parts[1].lower())
        if canon not in MAIL_BASE_SERVICES:
            await message.answer("Укажите лист: <code>Claude</code>, <code>Gemini</code> или <code>ChatGPT</code>.")
            return
        target = parts[2].strip()
        if target.lower() in ("off", "clear", "-"):
            set_sheet_map(canon, None)
            await message.answer(f"✅ Лист <b>{canon}</b> отвязан от товара.")
            return
        if target not in by_id:
            await message.answer("Нет товара с таким id. Список: /products")
            return
        set_sheet_map(canon, target)
        ready, added, dupes, removed = _sync_mail_base_sheet(canon, target)
        extra = []
        if dupes:
            extra.append(f"дублей/выдано: {dupes}")
        if removed:
            extra.append(f"снято: −{removed}")
        extra_s = f", {', '.join(extra)}" if extra else ""
        await message.answer(
            f"✅ Лист <b>{canon}</b> привязан к «{html.escape(by_id[target]['name'])}» (<code>{html.escape(target)}</code>).\n"
            f"Готовых строк: {ready} · добавлено в склад: +{added}{extra_s}."
        )
        return

    if sub == "sync":
        if not mail_base_count():
            await message.answer("База пока пуста. Скиньте файл <code>crowmail_pochty_sorted.ods</code> в этот чат.")
            return
        smap = get_sheet_map()
        out = []
        for svc in MAIL_BASE_SERVICES:
            pid = resolve_sheet_product(svc, catalog, smap)
            if not pid or pid not in by_id:
                removed = _unlist_mail_base_rows(svc, pid=None)
                rem_s = f" (снято со склада: −{removed})" if removed else ""
                out.append(f"• <b>{svc}</b>: не привязан (<code>/base map {svc} id</code>){rem_s}")
                continue
            ready, added, dupes, removed = _sync_mail_base_sheet(svc, pid)
            extra = []
            if dupes:
                extra.append(f"дублей/выдано: {dupes}")
            if removed:
                extra.append(f"снято: −{removed}")
            extra_s = f", {', '.join(extra)}" if extra else ""
            out.append(f"• <b>{svc}</b> → {html.escape(by_id[pid]['name'])}: готово {ready} (+{added}{extra_s})")
        await message.answer("🔄 <b>Синхронизация базы со складом</b>\n\n" + "\n".join(out))
        return

    if not mail_base_count():
        await message.answer(
            "База почт пока пуста.\n\n"
            "Скиньте файл <code>crowmail_pochty_sorted.ods</code> или любой простой список почт "
            "(<code>.ods</code>, <code>.xlsx</code>, <code>.csv</code>, <code>.txt</code>) прямо в этот чат.\n"
            "Бот сохранит все строки, пронумерует их по порядку, будет продавать те, где заполнен «Пароль Claude / Gemini / ChatGPT», и отмечать проданные.\n\n"
            "Привязать лист к товару: <code>/base map Claude id</code>"
        )
        return

    summary = _mail_base_summary_lines(catalog)
    await _send_mail_base_ods(
        bot,
        message.from_user.id,
        "📊 Актуальная база (crowmail_pochty_sorted.ods) — проданные строки отмечены статусом, датой и покупателем.",
    )
    await message.answer(
        "📊 <b>База почт и ИИ-аккаунтов</b>\n\n"
        + "\n".join(summary)
        + "\n\nКоманды:\n"
        "• /base — скачать обновлённый <code>.ods</code>\n"
        "• <code>/base map Claude id</code> — привязать лист к товару\n"
        "• /base sync — догрузить готовые аккаунты в склад"
    )


async def _handle_table_import(message: Message, bot: Bot, target_pid: str | None = None, auto_commit: bool = False) -> None:
    doc = message.document
    fname = doc.file_name or "accounts.xlsx"
    ext = Path(fname).suffix.lower()
    mail_candidates: list[dict] | None = None
    try:
        raw = await _download_doc(message, bot)
        catalog, _ = await read_catalog()
        if target_pid is None:
            if ext in (".ods", ".xlsx"):
                sheets = parse_ods_sheets(raw) if ext == ".ods" else parse_xlsx_sheets(raw)
                if is_mail_base_sheets(sheets):
                    await _handle_mail_base_import(message, fname, sheets, catalog)
                    return
                simple_mail = extract_simple_mail_rows_from_sheets(sheets)
                if simple_mail:
                    await message.answer(_build_simple_mail_import_report(fname, simple_mail))
                    return
                mail_candidates = extract_headerless_mail_rows_from_sheets(sheets)
            elif ext in (".csv", ".tsv"):
                csv_rows = parse_csv_rows(raw)
                simple_mail = extract_simple_mail_rows(csv_rows)
                if simple_mail:
                    await message.answer(_build_simple_mail_import_report(fname, simple_mail))
                    return
                mail_candidates = extract_headerless_mail_rows(csv_rows)
            else:
                mail_candidates = extract_headerless_mail_rows_from_text(raw)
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
            seen = set(existing_hashes(pid))
            fresh = 0
            for x in items:
                if account_fields(x):
                    h = account_hash(x)
                    if h not in seen:
                        seen.add(h)
                        fresh += 1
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
        if not prods and not mail_candidates:
            await message.answer(f"В таблице {len(unassigned)} аккаунтов, но в каталоге пока нет товаров. Добавьте товар через /add и отправьте файл снова.")
            return
        payload = {"mode": "pick", "unassigned": unassigned, "unknown": unknown}
        if mail_candidates:
            payload["mail_rows"] = mail_candidates
            payload["fname"] = fname
        tok = _store_pending_import(payload)
        rows = []
        if mail_candidates:
            rows.append([InlineKeyboardButton(
                text=f"📥 В базу почт ({len(mail_candidates)} шт. → Почты + ИИ)",
                callback_data=f"imp:mail:{tok}",
            )])
        rows += [[InlineKeyboardButton(
            text=f"{p['name']} ({stock_of(p['id']) if stock_of(p['id']) is not None else '∞'})",
            callback_data=f"imp:pick:{tok}:{p['id']}",
        )] for p in prods[:20]]
        rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data=f"imp:cancel:{tok}")])
        note = "\n<i>Показаны первые 20 товаров. Для остальных используйте /accounts id.</i>" if len(prods) > 20 else ""
        await message.answer(
            f"📊 В файле <b>{html.escape(fname)}</b> найдено позиций: <b>{len(unassigned)}</b>.\n"
            + ("Куда добавить эти почты?" if mail_candidates else "Колонка «Товар» не найдена — выберите товар, куда их загрузить:")
            + note,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return

    hint = ""
    if unknown:
        unk = ", ".join(f"{html.escape(k)} ({v})" for k, v in list(unknown.items())[:8])
        hint = f"\n\nНе найдены товары из таблицы: {unk}\nДобавьте их через /add или укажите точные ID/названия."
    await message.answer(f"В файле <b>{html.escape(fname)}</b> не удалось найти аккаунты.{hint}\nСкачать готовый шаблон: /template")


@router.message(Command("template"))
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


@router.message(Command("accounts", "import"))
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
        await message.answer(_render_accounts_text(catalog))
        return

    pid = parts[0]
    if pid not in known:
        await message.answer("Нет товара с таким id. Список: /products")
        return
    sub = parts[1].lower() if len(parts) >= 2 else ""

    if sub == "list":
        total_left = stock_of(pid) or 0
        issued = issued_count(pid)
        pool = list_delivery_items(pid, limit=10)
        if not pool:
            await message.answer(f"У «{html.escape(known[pid]['name'])}» сейчас нет аккаунтов в очереди (выдано всего: {issued}).")
            return
        preview = []
        for i, entry in enumerate(pool, 1):
            fields = account_fields(entry)
            if isinstance(entry, dict) and fields:
                shown = [
                    f"{html.escape(lbl)}: <code>{html.escape(mask_secret(val) if 'пароль' in lbl.lower() else val)}</code>"
                    for lbl, val in fields
                ]
                preview.append(f"{i}. " + " · ".join(shown))
            else:
                preview.append(f"{i}. <code>{html.escape(str(entry))}</code>")
        more = f"\n… и ещё {total_left - len(pool)} шт." if total_left > len(pool) else ""
        await message.answer(
            f"📦 <b>{html.escape(known[pid]['name'])}</b> — в наличии {total_left} шт. (выдано: {issued}):\n\n"
            + "\n".join(preview) + more
        )
        return

    if sub == "export":
        pool = list_delivery_items(pid)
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
        await bot.send_document(
            message.from_user.id,
            BufferedInputFile(raw, filename=f"ostatok-{pid}.xlsx"),
            caption=f"📦 Невыданный остаток «{html.escape(known[pid]['name'])}»: {len(pool)} шт.",
        )
        return

    if sub == "clear":
        clear_product_keys(pid, disable_tracking=False)
        await message.answer(
            f"✅ Остаток товара «{html.escape(known[pid]['name'])}» обнулён (0 шт.).\n"
            f"Чтобы сделать товар безлимитным (ручная выдача): <code>/keys {pid} clear</code>"
        )
        return

    if sub in ("reset", "clear_history"):
        removed = reset_issued_history(pid)
        await message.answer(f"🧹 История уже выданных аккаунтов для «{html.escape(known[pid]['name'])}» очищена (было записей: {removed}).")
        return

    rest = args[len(pid):].strip()
    if rest and ("\n" in (command.args or "") or any(sep in rest for sep in ACCOUNT_DELIMS)):
        entries = [parse_account_line(ln) for ln in rest.splitlines() if ln.strip()]
        entries = [e for e in entries if e]
        await message.answer(_commit_import({pid: entries}, {}, catalog))
        return

    await state.set_state(AccountsWait.wait)
    await state.update_data(pid=pid)
    await message.answer(
        f"Пришлите файл <code>.ods</code>, <code>.xlsx</code>, <code>.csv</code> или <code>.txt</code> со списком аккаунтов "
        f"для «<b>{html.escape(known[pid]['name'])}</b>» — либо вставьте строки сюда в формате:\n"
        "<code>логин:пароль</code> (по одной строке на аккаунт).\n\nОтмена: /cancel"
    )


@router.message(AccountsWait.wait, F.document)
async def accounts_wait_doc(message: Message, state: FSMContext, bot: Bot) -> None:
    pid = (await state.get_data()).get("pid")
    await state.clear()
    await _handle_table_import(message, bot, target_pid=pid, auto_commit=True)


@router.message(AccountsWait.wait, F.text)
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


@router.message(AccountsWait.wait)
async def accounts_wait_invalid(message: Message) -> None:
    await message.answer("Нужен файл (.ods, .xlsx, .csv, .txt) или текст со строками аккаунтов. Отмена: /cancel")


@router.callback_query(F.data.startswith("imp:"))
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
    if action == "mail" and data.get("mail_rows"):
        report = _build_simple_mail_import_report(data.get("fname") or "pochty", data["mail_rows"])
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


@router.message(Command("keys"))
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
        await message.answer(
            "Формат:\n/keys id\nключ1 (или логин:пароль)\nключ2\nОчистить: /keys id clear\n"
            "Для таблиц Excel/CSV удобнее: /accounts или просто скиньте файл в чат."
        )
        return
    first = lines[0].split(maxsplit=1)
    pid, keys = first[0], ([first[1]] if len(first) > 1 else []) + lines[1:]
    catalog, _ = await read_catalog()
    if pid not in {p["id"] for p in catalog["products"]}:
        await message.answer("Нет товара с таким id. Список: /products")
        return
    if keys == ["clear"]:
        clear_product_keys(pid, disable_tracking=True)
        await message.answer("✅ Ключи/аккаунты убраны (товар без ограничения по остатку).")
        return
    entries = [parse_account_line(k) for k in keys]
    entries = [e for e in entries if e]
    added, dupes = add_accounts_to_product(pid, entries)
    left = stock_of(pid)
    dup_note = f" Пропущено дублей/уже выданных: {dupes}." if dupes else ""
    await message.answer(f"✅ Добавлено: {added}.{dup_note} Всего в наличии: {left}. Они хранятся только на сервере.")


@router.message(Command("file"))
async def cmd_file(message: Message, command: CommandObject, state: FSMContext) -> None:
    parts = (command.args or "").split()
    catalog, _ = await read_catalog()
    if not parts or parts[0] not in {p["id"] for p in catalog["products"]}:
        await message.answer("Формат: /file id (после этого пришлите файл документом). Убрать файлы: /file id clear")
        return
    if parts[1:] == ["clear"]:
        clear_delivery_files(parts[0])
        await message.answer("✅ Файлы убраны.")
        return
    await state.set_state(AddFile.wait)
    await state.update_data(pid=parts[0])
    await message.answer("Пришлите файл документом (скрепка → Файл). Отмена: /cancel")


@router.message(AddFile.wait, F.document)
async def got_file(message: Message, state: FSMContext) -> None:
    pid = (await state.get_data())["pid"]
    await state.clear()
    total_files = add_delivery_file(pid, message.document.file_id)
    await message.answer(f"✅ Файл прикреплён. Файлов у товара: {total_files}. Ещё один: снова /file {pid}")


@router.message(AddFile.wait)
async def not_a_file(message: Message) -> None:
    await message.answer("Нужен файл, отправленный документом. Отмена: /cancel")


@router.message(Command("refund"))
async def cmd_refund(message: Message, command: CommandObject, bot: Bot) -> None:
    order = get_order((command.args or "").strip().lstrip("№"))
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
    update_order_status(order["id"], "refunded", refunded_at=time.time())
    revoked = revoke_referral_promos_for_order(order["id"])
    revoked_note = (
        f" Аннулирован реф. промокод: {', '.join(f'<code>{html.escape(c)}</code>' for c in revoked)}."
        if revoked else ""
    )
    await message.answer(f"↩️ Заказ №{order['id']} отмечен как возвращённый. {note}{revoked_note}")
    try:
        await bot.send_message(order["user_id"], f"↩️ По заказу №{order['id']} оформлен возврат. Вопросы: /support")
    except Exception:
        logging.exception("Не удалось уведомить покупателя о возврате заказа %s", order["id"])


@router.message(Command("price"))
async def set_price(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) < 1:
        await message.answer("Формат: /price id цена (целое число от 1)\nНапример: /price tshirt 1500")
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


@router.message(Command("delete"))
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
    delete_delivery_product(pid)
    await message.answer(f"🗑 Удалено: {html.escape(product['name'])}")


@router.message(Command("photo"))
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


@router.message(AddPhoto.wait, Command("skip"))
@router.message(AddPhoto.wait, F.photo | F.text)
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


@router.message(AddPhoto.wait)
async def photo_invalid(message: Message) -> None:
    await message.answer("Пришлите фото или эмодзи. Убрать фото: /skip, отмена: /cancel")


@router.message(Command("shopname"))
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


@router.message(Command("welcome"))
async def cmd_welcome(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    if not arg:
        cur = welcome_text()
        if cur:
            await message.answer(
                f"👋 <b>Текущее приветствие /start (свой текст):</b>\n\n{html.escape(cur)}\n\n"
                "Изменить: <code>/welcome Новый текст</code> (можно вставить <code>{shop_name}</code>)\n"
                "Вернуть стандартное приветствие: <code>/welcome off</code>"
            )
        else:
            await message.answer(
                "👋 Сейчас включено <b>стандартное приветствие /start</b> с блоком преимуществ, бонусами и кнопками магазина.\n\n"
                "Задать свой текст: <code>/welcome Ваш текст</code>\n"
                "<i>Поддерживается подстановка <code>{shop_name}</code> и переносы строк.</i>"
            )
        return
    if arg.lower() in ("off", "default", "reset", "-"):
        set_welcome_text("")
        await message.answer("✅ Возвращено стандартное приветствие /start.")
        return
    saved = set_welcome_text(arg)
    catalog, _ = await read_catalog()
    preview = html.escape(saved).replace("{shop_name}", html.escape(catalog.get("shop_name", "Магазин")))
    await message.answer(
        f"✅ Приветствие /start обновлено:\n\n{preview}\n\n"
        "<i>Вернуть стандартный вариант: /welcome off</i>"
    )


@router.message(Command("botdesc"))
async def cmd_botdesc(message: Message, command: CommandObject, bot: Bot) -> None:
    arg = (command.args or "").strip()
    if not arg:
        cur = effective_bot_description()
        kind = "свой текст" if custom_bot_description() else "стандартный текст"
        await message.answer(
            f"📌 <b>Описание до нажатия Start ({kind}):</b>\n\n{html.escape(cur)}\n\n"
            "Изменить (до 512 символов): <code>/botdesc Ваш текст</code>\n"
            "Вернуть стандартное описание: <code>/botdesc off</code>"
        )
        return
    reset = arg.lower() in ("off", "default", "reset", "-")
    set_bot_description("" if reset else arg)
    desc = effective_bot_description()
    try:
        await bot.set_my_description(description=desc)
        set_setting("synced_bot_desc", desc)
    except Exception as e:
        await message.answer(
            f"Сохранено в базе, но Telegram временно не принял обновление: {html.escape(str(e))}\n"
            "Применится автоматически при следующем перезапуске."
        )
        return
    if reset:
        await message.answer(f"✅ Возвращено стандартное описание до нажатия Start:\n\n{html.escape(desc)}")
    else:
        await message.answer(
            f"✅ Описание до нажатия Start обновлено в Telegram:\n\n{html.escape(desc)}\n\n"
            "<i>Вернуть стандартный вариант: /botdesc off</i>"
        )


@router.message(Command("banner"))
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
    banner = {
        "title": title,
        "text": (parts[1] if len(parts) > 1 else "")[:140],
        "button": (parts[2] if len(parts) > 2 else "")[:24] or "Выбрать →",
        "icon": (parts[3] if len(parts) > 3 else "")[:8] or "🔥",
    }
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


@router.message(Command("caticon"))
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


EDIT_FIELDS = {
    "название": ("name", 60),
    "описание": ("description", 120),
    "категория": ("category", 30),
    "эмодзи": ("emoji", 8),
    "цена": ("price", 0),
    "звёзды": ("stars", 0),
    "подробно": ("details", 600),
}


@router.message(Command("edit"))
async def edit_product(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split(maxsplit=2)
    if len(parts) != 3 or parts[1].lower() not in EDIT_FIELDS:
        await message.answer(
            "Формат: /edit id поле значение\n"
            "Поля: название, описание, подробно, категория, эмодзи, цена, звёзды\n"
            "Убрать «подробно» или «звёзды»: поставьте <code>-</code>\n"
            "Сменить фото: <code>/photo id</code>"
        )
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
        if not value.isdigit() or int(value) < 1:
            await message.answer("Нужно целое число больше 0, например 1500")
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


@router.message(Command("add"))
async def add_start(message: Message, state: FSMContext) -> None:
    await state.set_state(Add.name)
    await message.answer("Название товара? (отмена: /cancel)")


@router.message(Add.name, F.text)
async def add_name(message: Message, state: FSMContext) -> None:
    await state.update_data(name=message.text.strip()[:60])
    await state.set_state(Add.price)
    await message.answer("Цена в рублях целым числом, например 1500")


@router.message(Add.price, F.text)
async def add_price(message: Message, state: FSMContext) -> None:
    raw_price = message.text.strip()
    if not raw_price.isdigit() or int(raw_price) < 1:
        await message.answer("Нужно целое число больше 0, например 1500")
        return
    await state.update_data(price=int(raw_price))
    await state.set_state(Add.category)
    catalog, _ = await read_catalog()
    categories = ", ".join(sorted({p["category"] for p in catalog["products"]}))
    await message.answer(f"Категория? Уже есть: {html.escape(categories)}. Можно написать новую.")


@router.message(Add.category, F.text)
async def add_category(message: Message, state: FSMContext) -> None:
    await state.update_data(category=message.text.strip()[:30])
    await state.set_state(Add.description)
    await message.answer("Короткое описание для карточки, например «Подписка на 1 месяц»")


@router.message(Add.description, F.text)
async def add_description(message: Message, state: FSMContext) -> None:
    await state.update_data(description=message.text.strip()[:120])
    await state.set_state(Add.details)
    await message.answer("Подробное описание для страницы товара (можно в несколько строк) или /skip:")


@router.message(Add.details, Command("skip"))
@router.message(Add.details, F.text)
async def add_details(message: Message, state: FSMContext) -> None:
    details = "" if (message.text or "").startswith("/") else message.text.strip()[:600]
    await state.update_data(details=details)
    await state.set_state(Add.picture)
    await message.answer("Пришлите фото товара или эмодзи (например 🔑). Без картинки: /skip")


@router.message(Add.picture, Command("skip"))
@router.message(Add.picture, F.photo | F.text)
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
            "id": pid,
            "name": data["name"],
            "description": data["description"],
            "price": data["price"],
            "category": data["category"],
            "emoji": emoji,
            "image": image,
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


def extract_reply_user_id(quoted: str) -> int | None:
    """Извлекает Telegram ID строго из служебных строк бота, игнорируя имя и текст пользователя."""
    lines = [ln.strip() for ln in (quoted or "").splitlines()]
    if len(lines) < 2:
        return None
    if lines[0].startswith("💬"):
        m = re.fullmatch(r"ID:\s*(\d+)", lines[1])
        return int(m.group(1)) if m else None
    if lines[0].startswith("💰") and lines[1].startswith("Покупатель:"):
        m = re.search(r"\(ID\s+(\d+)\)(?:\s+\(@[A-Za-z0-9_]+\))?$", lines[1])
        return int(m.group(1)) if m else None
    return None


@router.message(StateFilter(None), F.reply_to_message)
async def support_reply(message: Message, bot: Bot) -> None:
    r_from = getattr(message.reply_to_message, "from_user", None)
    if r_from is not None and not getattr(r_from, "is_bot", False):
        await message.answer("Ответить можно только на сообщения «💬» или уведомления о заказах «💰» от бота (через Reply).")
        return
    quoted = message.reply_to_message.text or message.reply_to_message.caption or ""
    uid = extract_reply_user_id(quoted)
    if not uid:
        await message.answer("Ответить можно только на сообщения «💬» или уведомления о заказах «💰» (через Reply).")
        return
    try:
        if message.text:
            prefix = "💬 <b>Ответ продавца:</b>\n\n"
            await bot.send_message(uid, prefix + escape_html_truncate(message.text, 4000 - len(prefix)))
        elif message.photo:
            prefix = "💬 <b>Ответ продавца</b>"
            body = escape_html_truncate(message.caption or "", 1000 - len(prefix) - 2)
            cap = f"{prefix}\n\n{body}" if body else prefix
            await bot.send_photo(uid, message.photo[-1].file_id, caption=cap)
        elif message.document:
            prefix = "💬 <b>Ответ продавца</b>"
            body = escape_html_truncate(message.caption or "", 1000 - len(prefix) - 2)
            cap = f"{prefix}\n\n{body}" if body else prefix
            await bot.send_document(uid, message.document.file_id, caption=cap)
        else:
            await bot.send_message(uid, "💬 <b>Ответ продавца:</b>")
            await message.copy_to(uid)
        await message.answer("✅ Отправлено.")
    except Exception as e:
        await message.answer(f"Не удалось отправить: {html.escape(str(e))}")


@router.message(StateFilter(None), F.document, ~F.reply_to_message)
async def admin_document_drop(message: Message, bot: Bot) -> None:
    if (message.caption or "").startswith("/"):
        return
    fname = message.document.file_name or ""
    ext = Path(fname).suffix.lower()
    if ext not in (".ods", ".xlsx", ".csv", ".tsv", ".txt", ".xls"):
        await message.answer(
            "Для пополнения аккаунтов пришлите таблицу <code>.ods</code>, <code>.xlsx</code>, <code>.csv</code> или <code>.txt</code> "
            "(шаблон: /template, база почт: /base).\nЧтобы прикрепить файл к товару — используйте <code>/file id</code>."
        )
        return
    await _handle_table_import(message, bot, target_pid=None, auto_commit=False)
