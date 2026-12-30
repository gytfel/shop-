import asyncio
import hashlib
import hmac
import html
import json
import logging
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from aiohttp import web

import config
from config import ADMIN_ID, API_PORT, BOT_TOKEN, MAX_PENDING_PER_USER, WEBAPP_URL, WEBHOOK_SECRET
from shop.accounts import all_available_stocks, ensure_order_reserve, is_order_pay_expired, send_parts
from shop.catalog import OutOfStock, build_order, read_catalog
from shop.payments import (
    CRYPTO_ON,
    PLATEGA_ON,
    WEBHOOK_ON,
    PromoError,
    apply_order_promo,
    apply_promo,
    check_now,
    create_payment,
    methods_for,
    new_order_id,
    stars_link,
    stars_total,
    validate_order_promo,
)
from shop.state import BACKGROUND, STATE, alert_admin, check_rate_limit, order_lock, plain
from shop.storage import (
    PAY_SIGN,
    count_user_pending_orders,
    get_or_create_user_ref_code,
    get_order,
    get_user_marketing,
    is_maintenance_blocked,
    list_user_orders,
    list_user_personal_promos,
    maintenance_state,
    list_public_reviews,
    public_review_summary,
    ref_percent,
    save_order,
    stars_enabled,
    sub_bonus_config,
    support_contact,
    touch_user,
    update_order_status,
    verify_sub_bonus_claim,
)

ORIGIN = "{0.scheme}://{0.netloc}".format(urlsplit(WEBAPP_URL))
_WEBAPP_SECRET = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()


def verify_init_data(init_data: str) -> dict | None:
    """Проверяет подпись Telegram (initData) и возвращает данные пользователя."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received = pairs.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        expected = hmac.new(_WEBAPP_SECRET, check.encode(), hashlib.sha256).hexdigest()
        age = time.time() - int(pairs["auth_date"])
        if not hmac.compare_digest(expected, received) or age > 86400 or age < -300:
            return None
        return json.loads(pairs["user"])
    except Exception:
        return None


def json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _client_ip(request: web.Request) -> str:
    remote = getattr(request, "remote", None) or "unknown"
    headers = getattr(request, "headers", None) or {}
    if remote in ("127.0.0.1", "::1"):
        xff = str(headers.get("X-Forwarded-For", "") or "").strip()
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                return parts[-1]
    return str(remote)


@web.middleware
async def cors(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as ex:
            resp = ex
    resp.headers.update({
        "Access-Control-Allow-Origin": ORIGIN,
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "600",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })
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
    order = get_order(str(body.get("id", "")))
    return order if order and order["user_id"] == user["id"] else None


async def api_health(request: web.Request) -> web.Response:
    headers = getattr(request, "headers", None) or {}
    is_local_probe = (getattr(request, "remote", None) in ("127.0.0.1", "::1")) and not headers.get("X-Forwarded-For")
    if not is_local_probe and not check_rate_limit("health", _client_ip(request), 60, 60):
        return json_error("Слишком много запросов. Подождите немного.", 429)
    maint = maintenance_state()
    return web.json_response({
        "ok": True,
        "payments": PLATEGA_ON or CRYPTO_ON or stars_enabled(),
        "stars": stars_enabled(),
        "platega": PLATEGA_ON,
        "crypto": CRYPTO_ON,
        "webhooks": WEBHOOK_ON,
        "db": "sqlite",
        "maintenance": maint["on"],
        "maintenance_reason": maint["reason"] if maint["on"] else "",
    })


async def api_promo(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    if not check_rate_limit("promo", user["id"], 12, 60):
        return json_error("Слишком много проверок промокода. Подождите минуту.", 429)
    catalog, _ = await read_catalog()
    try:
        _, subtotal, items = build_order(body, catalog)
    except OutOfStock as e:
        return json_error(f"«{e}» закончился или осталось меньше, чем в корзине.")
    except (ValueError, KeyError, TypeError, OverflowError):
        return json_error("Не удалось прочитать корзину.")
    try:
        code, discount, final_total, label = apply_promo(str(body.get("code", "")), subtotal, user_id=user["id"])
    except PromoError as e:
        return json_error(str(e), 400)
    return web.json_response({
        "code": code,
        "discount": discount,
        "total": final_total,
        "label": label,
        "stars": stars_total(items, final_total=final_total, subtotal=subtotal),
    })


async def api_order(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    blocked, m_reason = is_maintenance_blocked(user["id"])
    if blocked:
        return json_error(m_reason, 503)
    if not check_rate_limit("order", user["id"], 5, 60):
        return json_error("Слишком много заказов подряд. Подождите минуту и попробуйте снова.", 429)
    if count_user_pending_orders(user["id"]) >= MAX_PENDING_PER_USER:
        return json_error(
            f"У вас уже есть {MAX_PENDING_PER_USER} неоплаченных заказа. "
            "Оплатите или отмените один из них в разделе «Кабинет → История заказов».",
            429,
        )
    catalog, _ = await read_catalog()
    if count_user_pending_orders(user["id"]) >= MAX_PENDING_PER_USER:
        return json_error(
            f"У вас уже есть {MAX_PENDING_PER_USER} неоплаченных заказа. "
            "Оплатите или отмените один из них в разделе «Кабинет → История заказов».",
            429,
        )
    try:
        text, subtotal, items = build_order(body, catalog)
        text, total, discount, stars, promo_code = apply_order_promo(
            text, subtotal, items, str(body.get("promo", "")), catalog["currency"], user_id=user["id"]
        )
    except OutOfStock as e:
        return json_error(f"«{e}» закончился или осталось меньше, чем в корзине.")
    except PromoError as e:
        return json_error(str(e), 400)
    except (ValueError, KeyError, TypeError, OverflowError):
        return json_error("Не удалось прочитать корзину. Обновите магазин и попробуйте ещё раз.")
    if not methods_for({"stars": stars}):
        return json_error("Оплата ещё не настроена.", 503)

    name = " ".join(" ".join(filter(None, [user.get("first_name"), user.get("last_name")])).split())
    who = f'<a href="tg://user?id={user["id"]}">{html.escape(name) or user["id"]}</a> (ID <code>{user["id"]}</code>)'
    if user.get("username"):
        who += f" (@{user['username']})"

    order_id = new_order_id()
    order = {
        "id": order_id,
        "user_id": user["id"],
        "who": who,
        "text": text,
        "total": total,
        "items": items,
        "stars": stars,
        "promo": promo_code,
        "discount": discount,
        "status": "pending",
        "created": time.time(),
        "pay": [],
        "delivered": [],
        "reminded": False,
    }
    save_order(order)
    return web.json_response({
        "id": order_id,
        "total": total,
        "stars": stars,
        "discount": discount,
        "promo": promo_code,
        "methods": [{"key": k, "label": label} for k, label in methods_for(order)],
    })


async def api_pay(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    blocked, m_reason = is_maintenance_blocked(user["id"])
    if blocked:
        return json_error(m_reason, 503)
    if not check_rate_limit("pay", user["id"], 8, 60):
        return json_error("Слишком много попыток оплаты. Подождите немного и попробуйте снова.", 429)
    pre, method = own_order(body, user), str(body.get("method", ""))
    if not pre or pre["status"] != "pending" or method not in dict(methods_for(pre)):
        return json_error("Заказ не найден или уже закрыт.", 404)
    oid = pre["id"]
    async with order_lock(oid):
        order = own_order(body, user)
        if not order or order["status"] != "pending" or method not in dict(methods_for(order)):
            return json_error("Заказ не найден или уже закрыт.", 404)
        if is_order_pay_expired(order):
            if not order.get("pay"):
                update_order_status(order["id"], "expired")
            return json_error("Время на оплату заказа истекло. Оформите новый заказ.", 409)
        promo_err = validate_order_promo(order)
        if promo_err:
            if not order.get("pay"):
                update_order_status(order["id"], "expired")
            return json_error(promo_err, 409)
        short = ensure_order_reserve(order)
        if short:
            return json_error(f"К сожалению, «{short}» уже закончился. Оформите новый заказ.", 409)
        buyer = SimpleNamespace(
            id=user["id"],
            username=user.get("username"),
            full_name=" ".join(" ".join(filter(None, [user.get("first_name"), user.get("last_name")])).split()),
        )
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
    if not check_rate_limit("status", user["id"], 45, 60):
        return json_error("Слишком много запросов. Подождите немного.", 429)
    order = own_order(body, user)
    if not order:
        return json_error("Заказ не найден.", 404)
    return web.json_response({"status": order["status"]})


async def api_hook(request: web.Request) -> web.Response:
    """Сигнал от Platega или CryptoBot. Содержимому не верим: он только запускает проверку статуса у платёжки."""
    if not check_rate_limit("hook", _client_ip(request), 60, 60):
        return json_error("Слишком много запросов.", 429)
    secret = request.match_info.get("secret", "")
    kind = request.match_info.get("kind", "")
    if (
        not WEBHOOK_ON
        or not hmac.compare_digest(secret.encode(), WEBHOOK_SECRET.encode())
        or kind not in ("platega", "crypto")
    ):
        return json_error("Не найдено", 404)
    logging.info("Получен вебхук оплаты: %s", kind)
    task = asyncio.create_task(check_now())
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)
    return web.json_response({"ok": True})


async def api_my(request: web.Request) -> web.Response:
    """Покупки пользователя для кабинета мини-аппа: выданные ключи и история заказов."""
    user, _ = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    if not check_rate_limit("my", user["id"], 20, 60):
        return json_error("Слишком много запросов. Подождите немного.", 429)
    mine = list_user_orders(user["id"], limit=30)
    rows = []
    for o in mine:
        paid = o["status"] == "paid"
        delivered = o.get("delivered", []) if paid else []
        row = {
            "id": o["id"],
            "status": o["status"],
            "total": o["total"],
            "stars": o.get("stars", 0),
            "paid_via": o.get("paid_via", ""),
            "date": int(o.get("paid_at", o["created"])),
            "items": [{"name": i["name"], "qty": i["qty"]} for i in o.get("items", [])],
            "access": [plain(p["v"]) for p in delivered if p["t"] == "text"],
            "creds": [c for p in delivered if p["t"] == "text" for c in p.get("creds", [])],
            "files": sum(1 for p in delivered if p["t"] == "file"),
        }
        if o["status"] == "pending":
            row["methods"] = [{"key": k, "label": label} for k, label in methods_for(o)]
        rows.append(row)

    mkt = get_user_marketing(user["id"])
    bot_uname = STATE.get("username") or ""
    ref_code = get_or_create_user_ref_code(user["id"]) if bot_uname else ""
    ref_link = f"https://t.me/{bot_uname}?start=r_{ref_code}" if (bot_uname and ref_code) else ""
    sub_cfg = sub_bonus_config()
    sub_label = f"-{sub_cfg['value']}%" if sub_cfg["kind"] == "pct" else f"-{sub_cfg['value']} {PAY_SIGN}"
    personal_promos = [
        {
            "code": p["code"],
            "label": f"-{p['value']}%" if p["kind"] == "pct" else f"-{p['value']} {PAY_SIGN}",
            "source": p.get("source") or "",
            "expires": int(p["expires"]) if p.get("expires") else 0,
        }
        for p in list_user_personal_promos(user["id"])
    ]
    marketing = {
        "ref_link": ref_link,
        "ref_pct": ref_percent(),
        "referrals": mkt["referrals"],
        "referral_buyers": mkt["referral_buyers"],
        "promos": personal_promos,
        "sub_bonus": {
            "enabled": bool(sub_cfg["channel"]),
            "claimed": bool(mkt["sub_promo"]),
            "code": mkt["sub_promo"],
            "label": sub_label,
            "link": sub_cfg["link"],
        },
    }
    sup_label, sup_url = support_contact()
    maint = maintenance_state()
    admin_id = config.ADMIN_ID or ADMIN_ID
    return web.json_response({
        "orders": rows,
        "marketing": marketing,
        "support_url": sup_url,
        "support_label": sup_label,
        "maintenance": {"on": maint["on"], "reason": maint["reason"] if maint["on"] else ""},
        "is_admin": bool(admin_id and int(user["id"]) == int(admin_id)),
    })


async def api_bonus_claim(request: web.Request) -> web.Response:
    """Проверка подписки на канал и выдача бонусного SUB-промокода прямо внутри мини-аппа."""
    user, _ = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    if not check_rate_limit("sub_check", user["id"], 6, 60):
        return json_error("Слишком много проверок. Подождите минуту.", 429)
    bot = STATE.get("bot")
    if not bot:
        return json_error("Бот сейчас перезапускается. Попробуйте через пару секунд.", 503)
    status, msg, data = await verify_sub_bonus_claim(bot, user["id"])
    if status in ("ok", "already"):
        return web.json_response({
            "ok": True,
            "code": data["code"],
            "label": data["label"],
            "already": status == "already",
            "message": msg,
        })
    http_status = 502 if status == "error" else 400
    return json_error(msg, http_status)


async def api_resend(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    order = own_order(body, user)
    if not order or order["status"] != "paid" or not order.get("delivered"):
        return json_error("Выдача по этому заказу не найдена.", 404)
    if (
        not check_rate_limit("resend_ord", (user["id"], order["id"]), 1, 20)
        or not check_rate_limit("resend_usr", user["id"], 4, 60)
    ):
        return json_error("Подождите 20 секунд перед повторной отправкой выдачи.", 429)
    await send_parts(STATE["bot"], user["id"], order["delivered"])
    return web.json_response({"ok": True})


async def api_stock(request: web.Request) -> web.Response:
    if not check_rate_limit("stock", _client_ip(request), 30, 60):
        return json_error("Слишком много запросов. Подождите немного.", 429)
    return web.json_response(all_available_stocks())


async def api_reviews(request: web.Request) -> web.Response:
    """Хорошие отзывы (4–5⭐, не скрытые) для показа в Mini App без персональных ID."""
    if not check_rate_limit("reviews", _client_ip(request), 30, 60):
        return json_error("Слишком много запросов. Подождите немного.", 429)
    summary = public_review_summary(min_rating=4)
    rows = list_public_reviews(min_rating=4, limit=20)
    return web.json_response({
        "count": summary["count"],
        "avg": summary["avg"],
        "reviews": rows,
    })


async def api_cancel(request: web.Request) -> web.Response:
    user, body = await api_user(request)
    if not user:
        return json_error("Откройте магазин из Telegram.", 401)
    if not check_rate_limit("cancel", user["id"], 10, 60):
        return json_error("Слишком много запросов. Подождите немного.", 429)
    order = own_order(body, user)
    if not order or order["status"] != "pending":
        return json_error("Заказ не найден или уже закрыт.", 404)
    async with order_lock(order["id"]):
        fresh = get_order(order["id"])
        if not fresh or fresh["status"] != "pending":
            return json_error("Заказ уже закрыт.", 409)
        update_order_status(order["id"], "cancelled")
    return web.json_response({"ok": True})


async def start_api() -> web.AppRunner | None:
    app = web.Application(middlewares=[cors], client_max_size=64 * 1024)
    app.add_routes([
        web.get("/api/health", api_health),
        web.post("/api/promo", api_promo),
        web.post("/api/order", api_order),
        web.post("/api/pay", api_pay),
        web.post("/api/status", api_status),
        web.post("/api/cancel", api_cancel),
        web.get("/api/stock", api_stock),
        web.get("/api/reviews", api_reviews),
        web.post("/api/hook/{secret}/{kind}", api_hook),
        web.post("/api/my", api_my),
        web.post("/api/bonus/claim", api_bonus_claim),
        web.post("/api/resend", api_resend),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", API_PORT).start()
        logging.info("API мини-аппа слушает 127.0.0.1:%s", API_PORT)
        return runner
    except OSError as e:
        STATE["api_error"] = f"Не удалось запустить API на порту {API_PORT}: {e}"
        logging.exception("Не удалось запустить API на порту %s (занят?). Оплата в мини-аппе работать не будет", API_PORT)
        await runner.cleanup()
        return None
