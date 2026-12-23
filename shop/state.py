import asyncio
import hashlib
import html
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiogram.types import ReplyKeyboardRemove

from config import ADMIN_ID, WEBAPP_URL

ROOT_DIR = Path(__file__).resolve().parent.parent
CATALOG_FILE = ROOT_DIR / "products.json"
INDEX_FILE = ROOT_DIR / "index.html"

STATE: dict = {"username": ""}   # имя бота, экземпляр Bot, флаги вебхука
ORDER_LOCKS: dict[str, asyncio.Lock] = {}
BACKGROUND: set = set()
ERROR_ALERTS: dict[str, float] = {}
ERROR_COOLDOWN = 900
PENDING_IMPORTS: dict[str, dict] = {}
RATE_BUCKETS: dict[tuple[str, object], list[float]] = {}
_RATE_PRUNE_AT: float = 0.0


def check_rate_limit(bucket: str, key, limit: int, window: float, now: float | None = None) -> bool:
    """Sliding-window rate limiter. Возвращает True, если запрос разрешён, False — если лимит превышен."""
    global _RATE_PRUNE_AT
    now = now if now is not None else time.monotonic()
    cutoff = now - window
    if now >= _RATE_PRUNE_AT:
        _RATE_PRUNE_AT = now + 120.0
        for bk in list(RATE_BUCKETS):
            kept = [t for t in RATE_BUCKETS[bk] if now - t < 300.0]
            if kept:
                RATE_BUCKETS[bk] = kept
            else:
                RATE_BUCKETS.pop(bk, None)
    bkey = (bucket, key)
    hits = [t for t in RATE_BUCKETS.get(bkey, ()) if t > cutoff]
    if len(hits) >= limit:
        RATE_BUCKETS[bkey] = hits
        return False
    hits.append(now)
    RATE_BUCKETS[bkey] = hits
    return True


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


def shop_keyboard() -> ReplyKeyboardRemove:
    # Кнопки клавиатуры больше нет: магазин открывается кнопкой Open (меню).
    # ReplyKeyboardRemove убирает старую кнопку у тех, у кого она ещё осталась.
    return ReplyKeyboardRemove()


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def order_lock(order_id: str) -> asyncio.Lock:
    return ORDER_LOCKS.setdefault(order_id, asyncio.Lock())


def cleanup_order_locks(active_order_ids: set[str]) -> None:
    """Удаляет замки уже закрытых заказов, чтобы словарь не рос бесконечно."""
    for oid in list(ORDER_LOCKS):
        if oid not in active_order_ids and not ORDER_LOCKS[oid].locked():
            ORDER_LOCKS.pop(oid, None)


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
