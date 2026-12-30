import asyncio
import hashlib
import html
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiogram.types import MenuButtonWebApp, ReplyKeyboardRemove, WebAppInfo

from config import ADMIN_ID, WEBAPP_URL

ROOT_DIR = Path(__file__).resolve().parent.parent
CATALOG_FILE = ROOT_DIR / "products.json"
INDEX_FILE = ROOT_DIR / "index.html"

STATE: dict = {"username": "", "started_at": time.time()}   # имя бота, экземпляр Bot, флаги вебхука
ORDER_LOCKS: dict[str, asyncio.Lock] = {}
BACKGROUND: set = set()
ERROR_ALERTS: dict[str, float] = {}
ERROR_COOLDOWN = 900
PENDING_IMPORTS: dict[str, dict] = {}
RATE_BUCKETS: dict[tuple[str, object], list[float]] = {}
_RATE_PRUNE_AT: float = 0.0
_INDEX_VER_CACHE: dict = {"sig": None, "ver": ""}
_http_session: aiohttp.ClientSession | None = None


def get_http_session() -> aiohttp.ClientSession:
    """Общая HTTP-сессия (keep-alive пул) для GitHub, Platega и CryptoBot."""
    global _http_session
    if _http_session is None or _http_session.closed:
        _http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    return _http_session


async def close_http_session() -> None:
    global _http_session
    if _http_session is not None:
        if not _http_session.closed:
            await _http_session.close()
        _http_session = None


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


def index_version() -> str:
    """Короткий MD5-хеш index.html с кэшированием по (mtime_ns, size)."""
    try:
        st = INDEX_FILE.stat()
        sig = (st.st_mtime_ns, st.st_size)
        if sig != _INDEX_VER_CACHE["sig"]:
            ver = hashlib.md5(INDEX_FILE.read_bytes()).hexdigest()[:8]
            _INDEX_VER_CACHE.update({"sig": sig, "ver": ver})
        return _INDEX_VER_CACHE["ver"]
    except Exception:
        return ""


def webapp_menu_url(tab: str | None = None) -> str:
    """Добавляет версию index.html (и опционально стартовую вкладку) к ссылке Mini App для сброса кэша WebView."""
    ver = index_version()
    if not ver and not tab:
        return WEBAPP_URL
    u = urlsplit(WEBAPP_URL)
    path = u.path if (u.path.endswith("/") or u.path.endswith(".html")) else (u.path + "/")
    params = [p for p in (u.query or "").split("&") if p]
    if tab:
        params.append(f"tab={tab}")
    if ver:
        params.append(f"v={ver}")
    return u._replace(path=path, query="&".join(params)).geturl()


async def sync_menu_button(bot, force: bool = False) -> bool:
    """Обновляет нижнюю кнопку Open, если index.html изменился (без рестарта бота)."""
    ver = index_version()
    if not force and (not ver or STATE.get("menu_ver") == ver):
        return False
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Open", web_app=WebAppInfo(url=webapp_menu_url())))
    STATE["menu_ver"] = ver
    return True


async def menu_watcher(bot) -> None:
    """Раз в минуту проверяет изменение index.html и обновляет кнопку Open."""
    while True:
        await asyncio.sleep(60)
        try:
            if await sync_menu_button(bot):
                logging.info("Кнопка Open обновлена под новую версию index.html (?v=%s)", STATE.get("menu_ver"))
        except Exception:
            logging.exception("Не удалось обновить кнопку Open")


def shop_keyboard() -> ReplyKeyboardRemove:
    # Кнопки клавиатуры больше нет: магазин открывается кнопкой Open (меню).
    # ReplyKeyboardRemove убирает старую кнопку у тех, у кого она ещё осталась.
    return ReplyKeyboardRemove()


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def escape_html_truncate(text: str, max_len: int) -> str:
    """Экранирует HTML и безопасно обрезает до max_len символов, не разрывая HTML-сущности."""
    s = str(text or "")
    if max_len <= 0 or not s:
        return ""
    escaped = html.escape(s)
    if len(escaped) <= max_len:
        return escaped
    out: list[str] = []
    cur = 0
    for ch in s:
        esc = html.escape(ch)
        if cur + len(esc) > max_len:
            break
        out.append(esc)
        cur += len(esc)
    return "".join(out)


def order_lock(order_id: str) -> asyncio.Lock:
    return ORDER_LOCKS.setdefault(order_id, asyncio.Lock())


def cleanup_order_locks(active_order_ids: set[str]) -> None:
    """Удаляет замки уже закрытых заказов, чтобы словарь не рос бесконечно."""
    for oid in list(ORDER_LOCKS):
        if oid not in active_order_ids and not ORDER_LOCKS[oid].locked():
            ORDER_LOCKS.pop(oid, None)


def prune_runtime_caches(now_wall: float | None = None, now_mono: float | None = None) -> int:
    """Подчищает устаревшие временные записи в памяти (rate-limit, старые импорты, старые алерты)."""
    wall = time.time() if now_wall is None else now_wall
    mono = time.monotonic() if now_mono is None else now_mono
    removed = 0
    for bk in list(RATE_BUCKETS):
        kept = [t for t in RATE_BUCKETS[bk] if mono - t < 300.0]
        if kept:
            RATE_BUCKETS[bk] = kept
        else:
            RATE_BUCKETS.pop(bk, None)
            removed += 1
    for tok in [k for k, v in list(PENDING_IMPORTS.items()) if wall - float(v.get("ts", 0)) > 1800]:
        PENDING_IMPORTS.pop(tok, None)
        removed += 1
    for akey in [k for k, ts in list(ERROR_ALERTS.items()) if wall - ts > 86400]:
        ERROR_ALERTS.pop(akey, None)
        removed += 1
    return removed


async def alert_admin(key: str, text: str, cooldown: float | None = None) -> bool:
    bot = STATE.get("bot")
    if not ADMIN_ID or not bot:
        return False
    now = time.time()
    cd = ERROR_COOLDOWN if cooldown is None else float(cooldown)
    if now - ERROR_ALERTS.get(key, 0) < cd:
        return False
    ERROR_ALERTS[key] = now
    try:
        await bot.send_message(ADMIN_ID, f"⚠️ <b>Сбой:</b> {html.escape(text[:700])}")
        return True
    except Exception:
        logging.exception("Не удалось отправить алерт админу")
        return False


async def notify_admin_recovery(key: str, text: str) -> bool:
    ERROR_ALERTS.pop(key, None)
    bot = STATE.get("bot")
    if not ADMIN_ID or not bot:
        return False
    try:
        await bot.send_message(ADMIN_ID, f"✅ <b>Восстановлено:</b> {html.escape(text[:700])}")
        return True
    except Exception:
        logging.exception("Не удалось отправить уведомление о восстановлении админу")
        return False
