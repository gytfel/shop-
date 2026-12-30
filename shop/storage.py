import asyncio
import gc
import hashlib
import html
import io
import json
import logging
import os
import secrets
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

import aiohttp
from aiogram import Bot
from aiogram.types import BufferedInputFile

import config
from config import ADMIN_ID, API_PORT, DATA_DIR, LOW_STOCK_THRESHOLD, REMIND_AFTER_MIN, STARS_ON, STARS_RUB_RATE
from shop.state import (
    CATALOG_FILE,
    STATE,
    alert_admin,
    get_http_session,
    notify_admin_recovery,
    plain,
    prune_runtime_caches,
)

ORDER_TTL = 24 * 3600      # неоплаченный заказ закрывается через сутки
RESERVE_TTL = 15 * 60      # мягкий резерв ключей на время оформления оплаты (15 мин)
PAY_INIT_TTL = 45 * 60     # окно для начала оплаты заказа (45 мин + 15 мин резерв = 1 ч максимум)
PAY_WINDOW = 60 * 60       # максимальный горизонт резерва и оплаты заказа (1 ч)
PAY_SIGN = "₽"

_conn: sqlite3.Connection | None = None
_db_path: Path = Path(DATA_DIR) / "shop.db"


def db_path() -> Path:
    return _db_path


def _legacy_dir() -> Path:
    return _db_path.parent


def _entry_hash_for_migration(entry) -> str:
    """Канонический хеш аккаунта/ключа (идентичен shop.accounts.account_hash)."""
    if isinstance(entry, dict):
        login = str(entry.get("login") or "").strip().lower()
        pw = str(entry.get("password") or "").strip()
        extra = "|".join(
            f"{str(k).strip().lower()}={str(v).strip()}"
            for k, v in (entry.get("extra") or [])
            if str(v).strip()
        )
        if login or pw:
            sig = f"acc|{login}|{pw}" + (f"|{extra}" if not pw else "")
        else:
            sig = "raw|" + str(entry.get("raw") or "").strip()
    else:
        sig = "key|" + str(entry).strip()
    return hashlib.sha256(sig.encode("utf-8")).hexdigest()[:24]


def _secure_file(path: Path) -> None:
    """Выставляет права 0600 на файл базы и WAL/SHM (на Linux защищает от чтения другими пользователями VPS)."""
    try:
        if path.exists():
            os.chmod(path, 0o600)
    except OSError:
        pass


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        init_db()
    return _conn


def close_db() -> None:
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        except Exception:
            logging.exception("Ошибка закрытия SQLite")
        _conn = None


def init_db(path: Path | str | None = None) -> sqlite3.Connection:
    """Открывает SQLite (WAL), создаёт схему и один раз бесшовно мигрирует старые JSON-файлы."""
    global _conn, _db_path
    if path is not None:
        close_db()
        _db_path = Path(path)
    elif _conn is not None:
        return _conn

    _db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA journal_size_limit=4194304")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT '',
            joined REAL NOT NULL,
            unsub INTEGER NOT NULL DEFAULT 0,
            referrer_id INTEGER,
            source TEXT NOT NULL DEFAULT '',
            sub_promo TEXT NOT NULL DEFAULT '',
            ref_code TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_users_unsub ON users(unsub);

        CREATE TABLE IF NOT EXISTS promos (
            code TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            value INTEGER NOT NULL,
            limit_cnt INTEGER NOT NULL DEFAULT 0,
            used INTEGER NOT NULL DEFAULT 0,
            expires REAL NOT NULL DEFAULT 0,
            min_total INTEGER NOT NULL DEFAULT 0,
            owner_id INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT '',
            order_id TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            who TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL DEFAULT '',
            total INTEGER NOT NULL DEFAULT 0,
            stars INTEGER NOT NULL DEFAULT 0,
            promo TEXT NOT NULL DEFAULT '',
            discount INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            paid_via TEXT NOT NULL DEFAULT '',
            stars_charge TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL,
            paid_at REAL,
            refunded_at REAL,
            reserved_until REAL,
            reminded INTEGER NOT NULL DEFAULT 0,
            review_asked INTEGER NOT NULL DEFAULT 0,
            ref_rewarded INTEGER NOT NULL DEFAULT 0,
            items_json TEXT NOT NULL DEFAULT '[]',
            pay_json TEXT NOT NULL DEFAULT '[]',
            delivered_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
        CREATE INDEX IF NOT EXISTS idx_orders_user_created ON orders(user_id, created DESC);
        CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created DESC);
        CREATE INDEX IF NOT EXISTS idx_orders_promo_status ON orders(promo, status);

        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT UNIQUE NOT NULL,
            user_id INTEGER NOT NULL,
            author TEXT NOT NULL DEFAULT '',
            items_text TEXT NOT NULL DEFAULT '',
            rating INTEGER NOT NULL,
            comment TEXT NOT NULL DEFAULT '',
            published INTEGER NOT NULL DEFAULT 0,
            hidden INTEGER NOT NULL DEFAULT 0,
            created REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_reviews_created ON reviews(created DESC);

        CREATE TABLE IF NOT EXISTS delivery_products (
            product_id TEXT PRIMARY KEY,
            text TEXT NOT NULL DEFAULT '',
            files_json TEXT NOT NULL DEFAULT '[]',
            keys_enabled INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS delivery_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id TEXT NOT NULL,
            entry_hash TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created REAL NOT NULL,
            UNIQUE(product_id, entry_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_delivery_items_pid_id ON delivery_items(product_id, id);

        CREATE TABLE IF NOT EXISTS delivery_issued (
            product_id TEXT NOT NULL,
            entry_hash TEXT NOT NULL,
            issued_at REAL NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '',
            order_id TEXT NOT NULL DEFAULT '',
            buyer_id INTEGER,
            buyer_label TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (product_id, entry_hash)
        );

        CREATE TABLE IF NOT EXISTS mail_base (
            sheet TEXT NOT NULL,
            email_key TEXT NOT NULL,
            row_num INTEGER NOT NULL DEFAULT 0,
            email TEXT NOT NULL,
            mail_password TEXT NOT NULL DEFAULT '',
            service_password TEXT NOT NULL DEFAULT '',
            plan TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            date_info TEXT NOT NULL DEFAULT '',
            buyer TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            product_id TEXT NOT NULL DEFAULT '',
            entry_hash TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL,
            PRIMARY KEY (sheet, email_key)
        );
        CREATE INDEX IF NOT EXISTS idx_mail_base_pid_hash ON mail_base(product_id, entry_hash);
        """
    )
    for tbl, cols in (
        ("delivery_issued", (
            ("payload_json", "TEXT NOT NULL DEFAULT ''"),
            ("order_id", "TEXT NOT NULL DEFAULT ''"),
            ("buyer_id", "INTEGER"),
            ("buyer_label", "TEXT NOT NULL DEFAULT ''"),
        )),
        ("users", (
            ("referrer_id", "INTEGER"),
            ("source", "TEXT NOT NULL DEFAULT ''"),
            ("sub_promo", "TEXT NOT NULL DEFAULT ''"),
            ("ref_code", "TEXT NOT NULL DEFAULT ''"),
        )),
        ("promos", (
            ("owner_id", "INTEGER NOT NULL DEFAULT 0"),
            ("source", "TEXT NOT NULL DEFAULT ''"),
            ("order_id", "TEXT NOT NULL DEFAULT ''"),
        )),
        ("orders", (
            ("review_asked", "INTEGER NOT NULL DEFAULT 0"),
            ("ref_rewarded", "INTEGER NOT NULL DEFAULT 0"),
        )),
    ):
        existing_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
        for col_name, col_def in cols:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_def}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_users_ref ON users(referrer_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_users_source ON users(source)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_ref_code ON users(ref_code) WHERE ref_code != ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_promos_owner ON promos(owner_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_promos_order_id ON promos(order_id)")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', '3')")
    conn.commit()
    _conn = conn
    _migrate_legacy_json(conn)
    _prune_old_expired(conn)
    for sidecar in (_db_path, _db_path.with_name(_db_path.name + "-wal"), _db_path.with_name(_db_path.name + "-shm")):
        _secure_file(sidecar)
    return conn


def _read_legacy_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        logging.exception("Не удалось прочитать legacy-файл %s при миграции", path)
        return None


def _migrate_legacy_json(conn: sqlite3.Connection) -> None:
    """Один раз импортирует старые JSON-файлы из DATA_DIR в SQLite. Исходные файлы сохраняются на диске."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'migrated_json'").fetchone()
    if row is not None:
        return

    base = _legacy_dir()
    counts = {"settings": 0, "users": 0, "promos": 0, "orders": 0, "delivery": 0, "items": 0}
    now = time.time()

    with conn:
        raw_settings = _read_legacy_json(base / "settings.json")
        if raw_settings:
            for k, v in raw_settings.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                    (str(k), json.dumps(v, ensure_ascii=False)),
                )
                counts["settings"] += 1

        raw_users = _read_legacy_json(base / "users.json")
        if raw_users:
            for uid_s, rec in raw_users.items():
                if not isinstance(rec, dict):
                    continue
                try:
                    uid = int(rec.get("id", uid_s))
                except (TypeError, ValueError):
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO users(id, name, username, joined, unsub) VALUES(?, ?, ?, ?, ?)",
                    (
                        uid,
                        str(rec.get("name") or "")[:80],
                        str(rec.get("username") or "")[:40],
                        float(rec.get("joined") or now),
                        1 if rec.get("unsub") else 0,
                    ),
                )
                counts["users"] += 1

        raw_promos = _read_legacy_json(base / "promos.json")
        if raw_promos:
            for code, rec in raw_promos.items():
                if not isinstance(rec, dict):
                    continue
                c = str(rec.get("code") or code).strip().upper()
                if not c:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO promos(code, kind, value, limit_cnt, used, expires, min_total) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (
                        c,
                        str(rec.get("kind") or "fix"),
                        int(rec.get("value") or 0),
                        int(rec.get("limit") or 0),
                        int(rec.get("used") or 0),
                        float(rec.get("expires") or 0),
                        int(rec.get("min_total") or 0),
                    ),
                )
                counts["promos"] += 1

        raw_orders = _read_legacy_json(base / "orders.json")
        if raw_orders:
            for oid, o in raw_orders.items():
                if not isinstance(o, dict):
                    continue
                order_id = str(o.get("id") or oid)
                conn.execute(
                    "INSERT OR IGNORE INTO orders("
                    "id, user_id, who, text, total, stars, promo, discount, status, paid_via, stars_charge, "
                    "created, paid_at, refunded_at, reserved_until, reminded, items_json, pay_json, delivered_json"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order_id,
                        int(o.get("user_id") or 0),
                        str(o.get("who") or ""),
                        str(o.get("text") or ""),
                        int(o.get("total") or 0),
                        int(o.get("stars") or 0),
                        str(o.get("promo") or ""),
                        int(o.get("discount") or 0),
                        str(o.get("status") or "pending"),
                        str(o.get("paid_via") or ""),
                        str(o.get("stars_charge") or ""),
                        float(o.get("created") or now),
                        float(o["paid_at"]) if o.get("paid_at") is not None else None,
                        float(o["refunded_at"]) if o.get("refunded_at") is not None else None,
                        float(o["reserved_until"]) if o.get("reserved_until") is not None else None,
                        1 if o.get("reminded") else 0,
                        json.dumps(o.get("items") or [], ensure_ascii=False),
                        json.dumps(o.get("pay") or [], ensure_ascii=False),
                        json.dumps(o.get("delivered") or [], ensure_ascii=False),
                    ),
                )
                counts["orders"] += 1

        raw_delivery = _read_legacy_json(base / "delivery.json")
        if raw_delivery:
            for pid, cfg in raw_delivery.items():
                if not isinstance(cfg, dict):
                    continue
                keys = cfg.get("keys")
                keys_enabled = 1 if keys is not None else 0
                conn.execute(
                    "INSERT OR IGNORE INTO delivery_products(product_id, text, files_json, keys_enabled) "
                    "VALUES(?, ?, ?, ?)",
                    (
                        str(pid),
                        str(cfg.get("text") or ""),
                        json.dumps(cfg.get("files") or [], ensure_ascii=False),
                        keys_enabled,
                    ),
                )
                counts["delivery"] += 1
                if isinstance(keys, list):
                    for entry in keys:
                        eh = _entry_hash_for_migration(entry)
                        conn.execute(
                            "INSERT OR IGNORE INTO delivery_items(product_id, entry_hash, payload_json, created) "
                            "VALUES(?, ?, ?, ?)",
                            (str(pid), eh, json.dumps(entry, ensure_ascii=False), now),
                        )
                        counts["items"] += 1
                for h in cfg.get("issued") or []:
                    if h:
                        conn.execute(
                            "INSERT OR IGNORE INTO delivery_issued(product_id, entry_hash, issued_at) VALUES(?, ?, ?)",
                            (str(pid), str(h), now),
                        )

        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('migrated_json', ?)", (str(int(now)),))

    if any(counts.values()):
        logging.info("Миграция JSON → SQLite (%s) завершена: %s", _db_path, counts)


def _prune_old_expired(conn: sqlite3.Connection) -> None:
    cutoff = time.time() - 30 * 86400
    with conn:
        conn.execute("DELETE FROM orders WHERE status = 'expired' AND created < ?", (cutoff,))


# ---------- настройки ----------

def get_setting(key: str, default=None):
    row = get_conn().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except Exception:
        return default


def set_setting(key: str, value) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
            (key, json.dumps(value, ensure_ascii=False)),
        )


def stars_enabled() -> bool:
    return bool(get_setting("stars_on", STARS_ON))


def current_stars_rate() -> float:
    return max(0.01, float(get_setting("stars_rate", STARS_RUB_RATE)))


def low_stock_threshold() -> int:
    return max(0, int(get_setting("low_stock_threshold", LOW_STOCK_THRESHOLD)))


def remind_after_minutes() -> int:
    return max(0, int(get_setting("remind_after_min", REMIND_AFTER_MIN)))


def ref_percent() -> int:
    return max(0, min(50, int(get_setting("ref_pct", 5))))


def review_delay_minutes() -> int:
    return max(0, min(2880, int(get_setting("review_delay_min", 120))))


def review_channel() -> str:
    return str(get_setting("review_channel", "") or "").strip()


def sub_bonus_config() -> dict:
    raw = get_setting("sub_bonus", {})
    if not isinstance(raw, dict):
        return {"channel": "", "link": "", "kind": "pct", "value": 10}
    return {
        "channel": str(raw.get("channel") or "").strip(),
        "link": str(raw.get("link") or "").strip(),
        "kind": "fix" if raw.get("kind") == "fix" else "pct",
        "value": max(1, int(raw.get("value") or 10)),
    }


DEFAULT_SUPPORT_CONTACT = "@gytfelsupport"
DEFAULT_MAINTENANCE_MSG = "Идут технические работы. Оформление новых заказов временно приостановлено — скоро вернёмся."
DEFAULT_BOT_DESCRIPTION = (
    "✨ Готовые доступы, подписки и цифровые товары прямо в Telegram — быстро, удобно и без переплат.\n\n"
    "⚡ Автовыдача 24/7 — данные приходят сразу после оплаты\n"
    "🔐 Только в одни руки — личный доступ закрепляется за вами\n"
    "🎁 Скидки и бонусы — промокоды за друзей и акции внутри\n"
    "💬 Поддержка на связи — поможем с любым вопросом\n\n"
    "Нажмите кнопку ниже, чтобы открыть каталог и актуальное наличие 👇"
)
DEFAULT_BOT_SHORT_DESCRIPTION = (
    "⚡ Цифровые товары и доступы с автовыдачей 24/7 прямо в Telegram. Удобная витрина, бонусы и поддержка."
)


def maintenance_state() -> dict:
    """Текущее состояние режима техработ: {'on': bool, 'reason': str, 'since': float}."""
    raw = get_setting("maintenance", None)
    if not isinstance(raw, dict):
        return {"on": False, "reason": "", "since": 0.0}
    return {
        "on": bool(raw.get("on", False)),
        "reason": str(raw.get("reason") or "").strip()[:240],
        "since": float(raw.get("since") or 0.0),
    }


def set_maintenance(on: bool, reason: str = "") -> dict:
    clean_reason = " ".join(str(reason or "").split())[:240]
    st = {
        "on": bool(on),
        "reason": clean_reason if on else "",
        "since": time.time() if on else 0.0,
    }
    set_setting("maintenance", st)
    return st


def is_maintenance_blocked(user_id: int | None = None) -> tuple[bool, str]:
    """Возвращает (True, сообщение) если включены техработы и пользователь не админ."""
    st = maintenance_state()
    if not st["on"]:
        return False, ""
    admin_id = config.ADMIN_ID or ADMIN_ID
    if admin_id and user_id is not None:
        try:
            if int(user_id) == int(admin_id):
                return False, ""
        except (TypeError, ValueError):
            pass
    return True, st["reason"] or DEFAULT_MAINTENANCE_MSG


def support_contact() -> tuple[str, str]:
    """Возвращает (подпись, url) аккаунта поддержки или ('', ''), если включён встроенный чат с ботом."""
    raw = get_setting("support_contact", None)
    val = DEFAULT_SUPPORT_CONTACT if raw is None else str(raw or "").strip()
    if not val:
        return "", ""
    if val.startswith("@"):
        uname = val[1:].strip()
        return (f"@{uname}", f"https://t.me/{uname}") if uname else ("", "")
    lower = val.lower()
    if lower.startswith(("https://t.me/", "http://t.me/")):
        slug = val.split("t.me/", 1)[1].strip("/").split("?", 1)[0]
        label = f"@{slug}" if slug and not slug.startswith("+") and "/" not in slug else val
        return label, val
    if lower.startswith(("https://", "http://", "tg://")):
        return val, val
    return f"@{val}", f"https://t.me/{val}"


def welcome_text() -> str:
    """Пользовательский текст приветствия /start (пустая строка = шаблон по умолчанию)."""
    return str(get_setting("welcome_text", "") or "").strip()


def set_welcome_text(text: str) -> str:
    clean = str(text or "").strip()[:1500]
    set_setting("welcome_text", clean)
    return clean


def custom_bot_description() -> str:
    """Пользовательское описание до нажатия START (пустая строка = шаблон по умолчанию)."""
    return str(get_setting("bot_description", "") or "").strip()


def effective_bot_description() -> str:
    return (custom_bot_description() or DEFAULT_BOT_DESCRIPTION)[:512]


def set_bot_description(text: str) -> str:
    clean = str(text or "").strip()[:512]
    set_setting("bot_description", clean)
    return clean


async def sync_bot_profile(bot: Bot, force: bool = False) -> None:
    """Обновляет блок «Что умеет этот бот?» (до нажатия START) и «О себе» через Telegram Bot API."""
    desc = effective_bot_description()
    short_desc = DEFAULT_BOT_SHORT_DESCRIPTION[:120]
    if force or get_setting("synced_bot_desc", "") != desc:
        try:
            await bot.set_my_description(description=desc)
            set_setting("synced_bot_desc", desc)
        except Exception:
            logging.exception("Не удалось обновить описание бота (set_my_description)")
    if force or get_setting("synced_bot_short_desc", "") != short_desc:
        try:
            await bot.set_my_short_description(short_description=short_desc)
            set_setting("synced_bot_short_desc", short_desc)
        except Exception:
            logging.exception("Не удалось обновить краткое описание бота (set_my_short_description)")


def get_sheet_map() -> dict[str, str]:
    raw = get_setting("sheet_map", {})
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if k and v}


def set_sheet_map(sheet: str, pid: str | None) -> dict[str, str]:
    cur = get_sheet_map()
    if pid:
        cur[sheet] = pid
    else:
        cur.pop(sheet, None)
    set_setting("sheet_map", cur)
    return cur


SOLD_ONLY_WORDS = ("продан", "продана", "продано", "sold")
ACTIVE_STATUS_WORDS = ("в наличии", "свободен", "свободна", "свободно", "активен", "активна", "active", "available")
SOLD_STATUS_WORDS = (
    *SOLD_ONLY_WORDS,
    "пауза", "pause", "стоп", "stop", "снят", "снята", "снято", "выкл", "off",
    "резерв", "занят", "занята", "использован", "использована",
    "бан", "забанен", "banned", "брак", "недоступен", "недоступна",
    "отмена", "возврат", "закрыт", "закрыта",
)


def is_real_sold_status(val: str) -> bool:
    """True только для фактически проданных строк (защищены от перезаписи при загрузке старого файла)."""
    s = (val or "").strip().lower()
    if not s:
        return False
    return any(w in s for w in SOLD_ONLY_WORDS)


def is_sold_status(val: str) -> bool:
    """True для всех статусов, при которых аккаунт нельзя продавать (продан, пауза, бан, занят и т.д.)."""
    s = (val or "").strip().lower()
    if not s:
        return False
    return any(w in s for w in SOLD_STATUS_WORDS)


def _normalize_import_status(val: str) -> str:
    """Убирает динамическую метку «в наличии» при импорте, чтобы статус склада всегда считался по факту."""
    s = (val or "").strip()
    if s.lower() in ACTIVE_STATUS_WORDS:
        return ""
    return s


# ---------- пользователи ----------

def touch_user(u) -> None:
    if not u:
        return
    uid = int(u["id"] if isinstance(u, dict) else u.id)
    name = (
        " ".join(filter(None, [u.get("first_name"), u.get("last_name")]))
        if isinstance(u, dict)
        else (getattr(u, "full_name", "") or "")
    )[:80]
    uname = ((u.get("username") if isinstance(u, dict) else getattr(u, "username", "")) or "")[:40]
    conn = get_conn()
    row = conn.execute("SELECT name, username FROM users WHERE id = ?", (uid,)).fetchone()
    if row is None:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO users(id, name, username, joined, unsub) VALUES(?, ?, ?, ?, 0)",
                (uid, name, uname, time.time()),
            )
    elif row["name"] != name or row["username"] != uname:
        with conn:
            conn.execute("UPDATE users SET name = ?, username = ? WHERE id = ?", (name, uname, uid))


def set_user_unsub(user_id: int, unsub: bool) -> None:
    conn = get_conn()
    with conn:
        conn.execute("UPDATE users SET unsub = ? WHERE id = ?", (1 if unsub else 0, int(user_id)))


def user_counts() -> tuple[int, int]:
    """Возвращает (всего_пользователей, активных_подписанных)."""
    row = get_conn().execute(
        "SELECT COUNT(*) AS total, SUM(CASE WHEN unsub = 0 THEN 1 ELSE 0 END) AS active FROM users"
    ).fetchone()
    return int(row["total"] or 0), int(row["active"] or 0)


def active_user_ids() -> list[int]:
    rows = get_conn().execute("SELECT id FROM users WHERE unsub = 0").fetchall()
    return [int(r["id"]) for r in rows]


_REF_CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"


def get_or_create_user_ref_code(user_id: int) -> str:
    """Возвращает постоянный короткий реферальный код пользователя (не раскрывает Telegram ID)."""
    uid = int(user_id)
    if uid <= 0:
        return ""
    conn = get_conn()
    row = conn.execute("SELECT ref_code FROM users WHERE id = ?", (uid,)).fetchone()
    if row and (row["ref_code"] or "").strip():
        return str(row["ref_code"]).strip()
    now = time.time()
    with conn:
        if row is None:
            conn.execute(
                "INSERT OR IGNORE INTO users(id, name, username, joined, unsub) VALUES(?, '', '', ?, 0)",
                (uid, now),
            )
        cur_row = conn.execute("SELECT ref_code FROM users WHERE id = ?", (uid,)).fetchone()
        if cur_row and (cur_row["ref_code"] or "").strip():
            return str(cur_row["ref_code"]).strip()
        for length in (8, 8, 8, 8, 10, 12):
            code = "".join(secrets.choice(_REF_CODE_ALPHABET) for _ in range(length))
            try:
                cur = conn.execute(
                    "UPDATE users SET ref_code = ? WHERE id = ? AND (ref_code = '' OR ref_code IS NULL)",
                    (code, uid),
                )
                if cur.rowcount > 0:
                    return code
                again = conn.execute("SELECT ref_code FROM users WHERE id = ?", (uid,)).fetchone()
                if again and (again["ref_code"] or "").strip():
                    return str(again["ref_code"]).strip()
            except sqlite3.IntegrityError:
                continue
    return ""


def resolve_referrer_by_code(code: str) -> int | None:
    """Находит Telegram ID владельца реферальной ссылки по короткому коду r_<code>."""
    c = (code or "").strip().lower()
    if not (4 <= len(c) <= 24) or not c.isalnum():
        return None
    row = get_conn().execute("SELECT id FROM users WHERE ref_code = ?", (c,)).fetchone()
    return int(row["id"]) if row else None


def set_user_referrer(user_id: int, referrer_id: int) -> bool:
    """Фиксирует пригласившего один раз (first-touch): нельзя пригласить себя или привязаться после заказов."""
    uid, rid = int(user_id), int(referrer_id)
    if uid <= 0 or rid <= 0 or uid == rid:
        return False
    conn = get_conn()
    with conn:
        row = conn.execute("SELECT referrer_id FROM users WHERE id = ?", (uid,)).fetchone()
        if row is None or row["referrer_id"] is not None:
            return False
        has_ord = conn.execute("SELECT 1 FROM orders WHERE user_id = ? LIMIT 1", (uid,)).fetchone()
        if has_ord is not None:
            return False
        cur = conn.execute("UPDATE users SET referrer_id = ? WHERE id = ? AND referrer_id IS NULL", (rid, uid))
        return cur.rowcount > 0


def set_user_source(user_id: int, source: str) -> bool:
    """Фиксирует UTM-метку источника (first-touch) при первом заходе по ?start=src_..."""
    tag = (source or "").strip()[:32]
    if not tag:
        return False
    conn = get_conn()
    with conn:
        cur = conn.execute("UPDATE users SET source = ? WHERE id = ? AND (source = '' OR source IS NULL)", (tag, int(user_id)))
        return cur.rowcount > 0


def get_user_marketing(user_id: int) -> dict:
    uid = int(user_id)
    conn = get_conn()
    u = conn.execute("SELECT referrer_id, source, sub_promo FROM users WHERE id = ?", (uid,)).fetchone()
    refs_cnt = int(conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE referrer_id = ?", (uid,)).fetchone()["cnt"] or 0)
    refs_buyers = int(
        conn.execute(
            "SELECT COUNT(DISTINCT o.user_id) AS cnt FROM orders o "
            "JOIN users u ON u.id = o.user_id "
            "WHERE u.referrer_id = ? AND o.status = 'paid'",
            (uid,),
        ).fetchone()["cnt"] or 0
    )
    return {
        "referrer_id": int(u["referrer_id"]) if (u and u["referrer_id"] is not None) else None,
        "source": (u["source"] or "") if u else "",
        "sub_promo": (u["sub_promo"] or "") if u else "",
        "referrals": refs_cnt,
        "referral_buyers": refs_buyers,
    }


def _gen_unique_promo_code(conn: sqlite3.Connection, prefix: str) -> str:
    for _ in range(20):
        code = f"{prefix}-{secrets.token_hex(3).upper()}"
        if conn.execute("SELECT 1 FROM promos WHERE code = ?", (code,)).fetchone() is None:
            return code
    return f"{prefix}-{secrets.token_hex(5).upper()}"


def grant_referral_promo_for_order(order_id: str, now: float | None = None) -> dict | None:
    """Атомарно создаёт личный промокод пригласившему (5% по умолчанию) за оплаченный заказ друга."""
    pct = ref_percent()
    if pct <= 0:
        return None
    now = now or time.time()
    conn = get_conn()
    with conn:
        o = conn.execute(
            "SELECT id, user_id, total, stars, paid_via, status, ref_rewarded FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
        if not o or o["status"] != "paid" or int(o["ref_rewarded"] or 0) != 0:
            return None
        total = int(o["total"] or 0)
        if total <= 0:
            return None
        paid_via = str(o["paid_via"] or "")
        stars_paid = int(o["stars"] or 0)
        base_total = total
        if paid_via == "stars" and stars_paid > 0:
            stars_rub = max(1, round(stars_paid * current_stars_rate()))
            base_total = min(total, stars_rub)
        buyer_id = int(o["user_id"])
        u = conn.execute("SELECT referrer_id FROM users WHERE id = ?", (buyer_id,)).fetchone()
        if not u or u["referrer_id"] is None:
            return None
        referrer_id = int(u["referrer_id"])
        if referrer_id <= 0 or referrer_id == buyer_id:
            return None
        reward = max(1, (base_total * pct) // 100)
        code = _gen_unique_promo_code(conn, "REF")
        expires = now + 60 * 86400
        conn.execute(
            "INSERT INTO promos(code, kind, value, limit_cnt, used, expires, min_total, owner_id, source, order_id) "
            "VALUES(?, 'fix', ?, 1, 0, ?, 0, ?, 'ref', ?)",
            (code, reward, expires, referrer_id, order_id),
        )
        conn.execute("UPDATE orders SET ref_rewarded = 1 WHERE id = ?", (order_id,))
    return {"referrer_id": referrer_id, "code": code, "value": reward, "pct": pct, "order_id": order_id}


def revoke_referral_promos_for_order(order_id: str) -> list[str]:
    """Аннулирует неиспользованные реферальные промокоды, выданные за указанный заказ (при возврате)."""
    oid = (order_id or "").strip()
    if not oid:
        return []
    conn = get_conn()
    with conn:
        rows = conn.execute(
            "SELECT code FROM promos WHERE source = 'ref' AND order_id = ? AND used = 0",
            (oid,),
        ).fetchall()
        codes = [r["code"] for r in rows]
        if codes:
            conn.execute(
                "DELETE FROM promos WHERE source = 'ref' AND order_id = ? AND used = 0",
                (oid,),
            )
    return codes


def claim_sub_bonus_promo(user_id: int, kind: str, value: int, now: float | None = None) -> tuple[str, bool]:
    """Выдаёт один личный промокод пользователю за подписку на канал (повторно возвращает уже выданный)."""
    uid = int(user_id)
    now = now or time.time()
    conn = get_conn()
    with conn:
        row = conn.execute("SELECT sub_promo FROM users WHERE id = ?", (uid,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT OR IGNORE INTO users(id, name, username, joined, unsub) VALUES(?, '', '', ?, 0)",
                (uid, now),
            )
            existing = ""
        else:
            existing = (row["sub_promo"] or "").strip()
        if existing:
            return existing, False
        code = _gen_unique_promo_code(conn, "SUB")
        expires = now + 30 * 86400
        k = "fix" if kind == "fix" else "pct"
        v = max(1, int(value))
        conn.execute(
            "INSERT INTO promos(code, kind, value, limit_cnt, used, expires, min_total, owner_id, source) "
            "VALUES(?, ?, ?, 1, 0, ?, 0, ?, 'sub')",
            (code, k, v, expires, uid),
        )
        conn.execute("UPDATE users SET sub_promo = ? WHERE id = ?", (code, uid))
    return code, True


async def verify_sub_bonus_claim(bot: Bot, user_id: int) -> tuple[str, str, dict]:
    """Проверяет подписку на канал и выдаёт 1-разовый SUB-промокод (единая логика для бота и Mini App)."""
    cfg = sub_bonus_config()
    if not cfg["channel"]:
        return "disabled", "Акция сейчас отключена.", {}
    mkt = get_user_marketing(user_id)
    if mkt["sub_promo"]:
        existing = mkt["sub_promo"]
        p = get_promo(existing)
        if p:
            lbl = f"-{p['value']}%" if p["kind"] == "pct" else f"-{p['value']} {PAY_SIGN}"
        else:
            lbl = f"-{cfg['value']}%" if cfg["kind"] == "pct" else f"-{cfg['value']} {PAY_SIGN}"
        return "already", "Вы уже получали этот промокод.", {"code": existing, "label": lbl, "created": False}
    try:
        member = await bot.get_chat_member(cfg["channel"], int(user_id))
    except Exception as e:
        logging.warning("Не удалось проверить подписку на %s для %s: %s", cfg["channel"], user_id, e)
        await alert_admin(
            "sub_check",
            f"Не удалось проверить подписку на канал {cfg['channel']} (проверьте, что бот добавлен в админы канала): {e}",
        )
        return "error", "Не удалось проверить подписку. Попробуйте чуть позже.", {}
    raw_status = getattr(member, "status", "")
    status = str(getattr(raw_status, "value", raw_status)).lower()
    is_member = status in ("member", "administrator", "creator") or (
        status == "restricted" and bool(getattr(member, "is_member", False))
    )
    if not is_member:
        return "not_member", "Похоже, вы ещё не подписаны на канал. Подпишитесь и нажмите снова.", {}
    code, created = claim_sub_bonus_promo(user_id, cfg["kind"], cfg["value"])
    lbl = f"-{cfg['value']}%" if cfg["kind"] == "pct" else f"-{cfg['value']} {PAY_SIGN}"
    return ("ok" if created else "already"), ("🎉 Промокод выдан!" if created else "Вы уже получали этот промокод."), {
        "code": code,
        "label": lbl,
        "created": created,
    }


# ---------- промокоды ----------

def _row_to_promo(row: sqlite3.Row) -> dict:
    return {
        "code": row["code"],
        "kind": row["kind"],
        "value": int(row["value"]),
        "limit": int(row["limit_cnt"]),
        "used": int(row["used"]),
        "expires": float(row["expires"]),
        "min_total": int(row["min_total"]),
        "owner_id": int(row["owner_id"] or 0),
        "source": row["source"] or "",
        "order_id": row["order_id"] or "",
    }


def get_promo(code: str) -> dict | None:
    row = get_conn().execute("SELECT * FROM promos WHERE code = ?", (code.strip().upper(),)).fetchone()
    return _row_to_promo(row) if row else None


def list_promos(include_personal: bool = False) -> list[dict]:
    if include_personal:
        rows = get_conn().execute("SELECT * FROM promos ORDER BY code ASC").fetchall()
    else:
        rows = get_conn().execute("SELECT * FROM promos WHERE owner_id = 0 ORDER BY code ASC").fetchall()
    return [_row_to_promo(r) for r in rows]


def list_user_personal_promos(user_id: int, now: float | None = None) -> list[dict]:
    now = now or time.time()
    rows = get_conn().execute(
        "SELECT * FROM promos WHERE owner_id = ? "
        "AND (limit_cnt = 0 OR used < limit_cnt) "
        "AND (expires = 0 OR expires > ?) "
        "ORDER BY expires ASC, code ASC",
        (int(user_id), now),
    ).fetchall()
    return [_row_to_promo(r) for r in rows]


def save_promo(promo: dict) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO promos(code, kind, value, limit_cnt, used, expires, min_total, owner_id, source, order_id) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                promo["code"],
                promo["kind"],
                int(promo["value"]),
                int(promo.get("limit", 0)),
                int(promo.get("used", 0)),
                float(promo.get("expires", 0)),
                int(promo.get("min_total", 0)),
                int(promo.get("owner_id", 0)),
                str(promo.get("source") or ""),
                str(promo.get("order_id") or ""),
            ),
        )


def delete_promo(code: str) -> bool:
    conn = get_conn()
    with conn:
        cur = conn.execute("DELETE FROM promos WHERE code = ?", (code.strip().upper(),))
    return cur.rowcount > 0


def promo_reserved(code: str, now: float | None = None, exclude_order_id: str | None = None) -> int:
    """Считает активные pending-заказы, удерживающие промокод (пока заказ можно оплатить или уже выставлен счёт)."""
    now = now or time.time()
    if exclude_order_id:
        row = get_conn().execute(
            "SELECT COUNT(*) AS cnt FROM orders "
            "WHERE status = 'pending' AND promo = ? AND id != ? "
            "AND created + ? > ? "
            "AND (created + ? > ? OR pay_json != '[]')",
            (code, exclude_order_id, ORDER_TTL, now, PAY_WINDOW, now),
        ).fetchone()
    else:
        row = get_conn().execute(
            "SELECT COUNT(*) AS cnt FROM orders "
            "WHERE status = 'pending' AND promo = ? "
            "AND created + ? > ? "
            "AND (created + ? > ? OR pay_json != '[]')",
            (code, ORDER_TTL, now, PAY_WINDOW, now),
        ).fetchone()
    return int(row["cnt"] or 0)


# ---------- заказы ----------

def _row_to_order(row: sqlite3.Row) -> dict:
    order = {
        "id": row["id"],
        "user_id": int(row["user_id"]),
        "who": row["who"],
        "text": row["text"],
        "total": int(row["total"]),
        "stars": int(row["stars"]),
        "promo": row["promo"],
        "discount": int(row["discount"]),
        "status": row["status"],
        "paid_via": row["paid_via"],
        "stars_charge": row["stars_charge"],
        "created": float(row["created"]),
        "reminded": bool(row["reminded"]),
        "items": json.loads(row["items_json"] or "[]"),
        "pay": json.loads(row["pay_json"] or "[]"),
        "delivered": json.loads(row["delivered_json"] or "[]"),
    }
    if row["paid_at"] is not None:
        order["paid_at"] = float(row["paid_at"])
    if row["refunded_at"] is not None:
        order["refunded_at"] = float(row["refunded_at"])
    if row["reserved_until"] is not None:
        order["reserved_until"] = float(row["reserved_until"])
    return order


def order_exists(order_id: str) -> bool:
    row = get_conn().execute("SELECT 1 FROM orders WHERE id = ?", (order_id,)).fetchone()
    return row is not None


def get_order(order_id: str) -> dict | None:
    row = get_conn().execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    return _row_to_order(row) if row else None


def save_order(order: dict) -> None:
    conn = get_conn()
    with conn:
        _upsert_order_in_tx(conn, order)


def _upsert_order_in_tx(conn: sqlite3.Connection, order: dict) -> None:
    conn.execute(
        "INSERT INTO orders("
        "id, user_id, who, text, total, stars, promo, discount, status, paid_via, stars_charge, "
        "created, paid_at, refunded_at, reserved_until, reminded, items_json, pay_json, delivered_json"
        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "user_id=excluded.user_id, who=excluded.who, text=excluded.text, total=excluded.total, "
        "stars=excluded.stars, promo=excluded.promo, discount=excluded.discount, status=excluded.status, "
        "paid_via=excluded.paid_via, stars_charge=excluded.stars_charge, created=excluded.created, "
        "paid_at=excluded.paid_at, refunded_at=excluded.refunded_at, reserved_until=excluded.reserved_until, "
        "reminded=excluded.reminded, items_json=excluded.items_json, pay_json=excluded.pay_json, "
        "delivered_json=excluded.delivered_json",
        (
            order["id"],
            int(order["user_id"]),
            str(order.get("who") or ""),
            str(order.get("text") or ""),
            int(order.get("total") or 0),
            int(order.get("stars") or 0),
            str(order.get("promo") or ""),
            int(order.get("discount") or 0),
            str(order.get("status") or "pending"),
            str(order.get("paid_via") or ""),
            str(order.get("stars_charge") or ""),
            float(order["created"]),
            float(order["paid_at"]) if order.get("paid_at") is not None else None,
            float(order["refunded_at"]) if order.get("refunded_at") is not None else None,
            float(order["reserved_until"]) if order.get("reserved_until") is not None else None,
            1 if order.get("reminded") else 0,
            json.dumps(order.get("items") or [], ensure_ascii=False),
            json.dumps(order.get("pay") or [], ensure_ascii=False),
            json.dumps(order.get("delivered") or [], ensure_ascii=False),
        ),
    )


def list_orders_needing_review(delay_sec: int, now: float | None = None, limit: int = 20) -> list[dict]:
    now = now or time.time()
    rows = get_conn().execute(
        "SELECT * FROM orders WHERE status = 'paid' AND review_asked = 0 "
        "AND COALESCE(paid_at, created) <= ? AND COALESCE(paid_at, created) >= ? "
        "ORDER BY COALESCE(paid_at, created) ASC LIMIT ?",
        (now - max(0, int(delay_sec)), now - 7 * 86400, int(limit)),
    ).fetchall()
    return [_row_to_order(r) for r in rows]


def mark_order_review_asked(order_id: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute("UPDATE orders SET review_asked = 1 WHERE id = ?", (order_id,))


# ---------- отзывы и источники трафика ----------

def _row_to_review(r: sqlite3.Row) -> dict:
    return {
        "id": int(r["id"]),
        "order_id": r["order_id"],
        "user_id": int(r["user_id"]),
        "author": r["author"] or "",
        "items_text": r["items_text"] or "",
        "rating": int(r["rating"]),
        "comment": r["comment"] or "",
        "published": bool(r["published"]),
        "hidden": bool(r["hidden"]),
        "created": float(r["created"]),
    }


def save_review(
    order_id: str,
    user_id: int,
    author: str,
    items_text: str,
    rating: int,
    comment: str = "",
) -> dict:
    now = time.time()
    rval = max(1, min(5, int(rating)))
    conn = get_conn()
    with conn:
        conn.execute(
            "INSERT INTO reviews(order_id, user_id, author, items_text, rating, comment, published, hidden, created) "
            "VALUES(?, ?, ?, ?, ?, ?, 0, 0, ?) "
            "ON CONFLICT(order_id) DO UPDATE SET rating=excluded.rating, "
            "comment=CASE WHEN excluded.comment != '' THEN excluded.comment ELSE reviews.comment END, "
            "author=excluded.author, items_text=excluded.items_text",
            (order_id, int(user_id), (author or "")[:80], (items_text or "")[:200], rval, (comment or "")[:600], now),
        )
        conn.execute("UPDATE orders SET review_asked = 1 WHERE id = ?", (order_id,))
        row = conn.execute("SELECT * FROM reviews WHERE order_id = ?", (order_id,)).fetchone()
    return _row_to_review(row)


def get_review(review_id: int) -> dict | None:
    row = get_conn().execute("SELECT * FROM reviews WHERE id = ?", (int(review_id),)).fetchone()
    return _row_to_review(row) if row else None


def get_review_by_order(order_id: str) -> dict | None:
    row = get_conn().execute("SELECT * FROM reviews WHERE order_id = ?", (order_id,)).fetchone()
    return _row_to_review(row) if row else None


def set_review_status(review_id: int, published: bool | None = None, hidden: bool | None = None) -> None:
    conn = get_conn()
    with conn:
        if published is not None:
            conn.execute("UPDATE reviews SET published = ? WHERE id = ?", (1 if published else 0, int(review_id)))
        if hidden is not None:
            conn.execute("UPDATE reviews SET hidden = ? WHERE id = ?", (1 if hidden else 0, int(review_id)))


def list_recent_reviews(limit: int = 10) -> list[dict]:
    rows = get_conn().execute("SELECT * FROM reviews ORDER BY created DESC LIMIT ?", (int(limit),)).fetchall()
    return [_row_to_review(r) for r in rows]


def review_summary() -> dict:
    row = get_conn().execute(
        "SELECT COUNT(*) AS cnt, AVG(rating) AS avg_r, "
        "SUM(CASE WHEN published = 1 THEN 1 ELSE 0 END) AS pub "
        "FROM reviews WHERE hidden = 0"
    ).fetchone()
    cnt = int(row["cnt"] or 0)
    return {
        "count": cnt,
        "avg": round(float(row["avg_r"]), 1) if cnt and row["avg_r"] is not None else 0.0,
        "published": int(row["pub"] or 0),
    }


def list_public_reviews(min_rating: int = 4, limit: int = 20) -> list[dict]:
    """Публичные хорошие отзывы (не скрытые, с оценкой >= min_rating) для витрины Mini App."""
    rows = get_conn().execute(
        "SELECT author, items_text, rating, comment, created FROM reviews "
        "WHERE hidden = 0 AND rating >= ? "
        "ORDER BY (comment != '') DESC, created DESC LIMIT ?",
        (int(min_rating), max(1, min(50, int(limit)))),
    ).fetchall()
    return [
        {
            "author": r["author"] or "Покупатель",
            "items": r["items_text"] or "Покупка",
            "rating": int(r["rating"]),
            "comment": r["comment"] or "",
            "date": int(r["created"]),
        }
        for r in rows
    ]


def public_review_summary(min_rating: int = 4) -> dict:
    row = get_conn().execute(
        "SELECT COUNT(*) AS cnt, AVG(rating) AS avg_r FROM reviews WHERE hidden = 0 AND rating >= ?",
        (int(min_rating),),
    ).fetchone()
    cnt = int(row["cnt"] or 0)
    return {
        "count": cnt,
        "avg": round(float(row["avg_r"]), 1) if cnt and row["avg_r"] is not None else 0.0,
    }


def sources_stats(limit: int = 15) -> list[dict]:
    """Аналитика по UTM-меткам (?start=src_...) и реферальным переходам."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT u.source AS src, "
        "COUNT(DISTINCT u.id) AS users, "
        "COUNT(DISTINCT CASE WHEN o.status = 'paid' THEN o.user_id END) AS buyers, "
        "SUM(CASE WHEN o.status = 'paid' THEN 1 ELSE 0 END) AS orders, "
        "COALESCE(SUM(CASE WHEN o.status = 'paid' AND o.paid_via != 'stars' THEN o.total ELSE 0 END), 0) AS rub, "
        "COALESCE(SUM(CASE WHEN o.status = 'paid' AND o.paid_via = 'stars' THEN o.stars ELSE 0 END), 0) AS stars "
        "FROM users u LEFT JOIN orders o ON o.user_id = u.id "
        "WHERE u.source != '' "
        "GROUP BY u.source "
        "ORDER BY rub DESC, orders DESC, users DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    out = [
        {
            "source": r["src"],
            "users": int(r["users"] or 0),
            "buyers": int(r["buyers"] or 0),
            "orders": int(r["orders"] or 0),
            "rub": int(r["rub"] or 0),
            "stars": int(r["stars"] or 0),
        }
        for r in rows
    ]
    ref_row = conn.execute(
        "SELECT COUNT(DISTINCT u.id) AS users, "
        "COUNT(DISTINCT CASE WHEN o.status = 'paid' THEN o.user_id END) AS buyers, "
        "SUM(CASE WHEN o.status = 'paid' THEN 1 ELSE 0 END) AS orders, "
        "COALESCE(SUM(CASE WHEN o.status = 'paid' AND o.paid_via != 'stars' THEN o.total ELSE 0 END), 0) AS rub, "
        "COALESCE(SUM(CASE WHEN o.status = 'paid' AND o.paid_via = 'stars' THEN o.stars ELSE 0 END), 0) AS stars "
        "FROM users u LEFT JOIN orders o ON o.user_id = u.id "
        "WHERE u.referrer_id IS NOT NULL"
    ).fetchone()
    if ref_row and int(ref_row["users"] or 0) > 0:
        out.append({
            "source": "👥 Рефералы",
            "users": int(ref_row["users"] or 0),
            "buyers": int(ref_row["buyers"] or 0),
            "orders": int(ref_row["orders"] or 0),
            "rub": int(ref_row["rub"] or 0),
            "stars": int(ref_row["stars"] or 0),
        })
    return out


def list_pending_orders() -> list[dict]:
    rows = get_conn().execute("SELECT * FROM orders WHERE status = 'pending' ORDER BY created ASC").fetchall()
    return [_row_to_order(r) for r in rows]


def count_user_pending_orders(user_id: int, now: float | None = None) -> int:
    """Сколько активных (не просроченных) pending-заказов сейчас открыто у пользователя."""
    now = now or time.time()
    row = get_conn().execute(
        "SELECT COUNT(*) AS cnt FROM orders WHERE user_id = ? AND status = 'pending' AND created + ? > ?",
        (int(user_id), ORDER_TTL, now),
    ).fetchone()
    return int(row["cnt"] or 0)


def list_recent_orders(limit: int = 10) -> list[dict]:
    rows = get_conn().execute("SELECT * FROM orders ORDER BY created DESC LIMIT ?", (int(limit),)).fetchall()
    return [_row_to_order(r) for r in rows]


def list_user_orders(user_id: int, limit: int = 30, paid_only: bool = False) -> list[dict]:
    if paid_only:
        rows = get_conn().execute(
            "SELECT * FROM orders WHERE user_id = ? AND status = 'paid' "
            "ORDER BY COALESCE(paid_at, created) DESC LIMIT ?",
            (int(user_id), int(limit)),
        ).fetchall()
    else:
        rows = get_conn().execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY created DESC LIMIT ?",
            (int(user_id), int(limit)),
        ).fetchall()
    return [_row_to_order(r) for r in rows]


def update_order_status(order_id: str, status: str, refunded_at: float | None = None) -> None:
    conn = get_conn()
    with conn:
        if refunded_at is not None:
            conn.execute("UPDATE orders SET status = ?, refunded_at = ? WHERE id = ?", (status, refunded_at, order_id))
        else:
            conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))


def mark_order_reminded(order_id: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute("UPDATE orders SET reminded = 1 WHERE id = ?", (order_id,))


def set_order_reserved_until(order_id: str, until: float) -> None:
    conn = get_conn()
    with conn:
        conn.execute("UPDATE orders SET reserved_until = ? WHERE id = ?", (float(until), order_id))


def append_order_pay(order: dict, pay_entry: dict) -> None:
    """Атомарно добавляет счёт в pay_json, перечитывая актуальный список в транзакции (защита от lost update)."""
    conn = get_conn()
    with conn:
        row = conn.execute("SELECT pay_json FROM orders WHERE id = ?", (order["id"],)).fetchone()
        current = json.loads(row["pay_json"] or "[]") if row else list(order.get("pay") or [])
        if not any(p.get("m") == pay_entry.get("m") and p.get("id") == pay_entry.get("id") for p in current):
            current.append(pay_entry)
        conn.execute(
            "UPDATE orders SET pay_json = ? WHERE id = ?",
            (json.dumps(current, ensure_ascii=False), order["id"]),
        )
    order["pay"] = current


def active_reserved_counts(exclude_order_id: str | None = None, now: float | None = None) -> dict[str, int]:
    """Возвращает {product_id: qty} по всем активным резервам pending-заказов за один SQL-запрос."""
    now = now or time.time()
    if exclude_order_id:
        rows = get_conn().execute(
            "SELECT items_json FROM orders WHERE status = 'pending' AND id != ? "
            "AND MIN(created + ?, COALESCE(reserved_until, created + ?)) > ?",
            (exclude_order_id, ORDER_TTL, RESERVE_TTL, now),
        ).fetchall()
    else:
        rows = get_conn().execute(
            "SELECT items_json FROM orders WHERE status = 'pending' "
            "AND MIN(created + ?, COALESCE(reserved_until, created + ?)) > ?",
            (ORDER_TTL, RESERVE_TTL, now),
        ).fetchall()
    counts: dict[str, int] = {}
    for row in rows:
        for item in json.loads(row["items_json"] or "[]"):
            pid = item["id"]
            counts[pid] = counts.get(pid, 0) + int(item["qty"])
    return counts


# ---------- выдача и склад аккаунтов ----------

def get_delivery_product(pid: str) -> dict:
    row = get_conn().execute("SELECT * FROM delivery_products WHERE product_id = ?", (pid,)).fetchone()
    if row is None:
        return {"text": "", "files": [], "keys_enabled": False}
    return {
        "text": row["text"] or "",
        "files": json.loads(row["files_json"] or "[]"),
        "keys_enabled": bool(row["keys_enabled"]),
    }


def list_delivery_summary() -> dict[str, dict]:
    """Возвращает сводку по всем товарам из delivery_products с количеством ключей и выданных."""
    conn = get_conn()
    prods = conn.execute("SELECT * FROM delivery_products").fetchall()
    item_cnts = {
        r["product_id"]: int(r["cnt"])
        for r in conn.execute("SELECT product_id, COUNT(*) AS cnt FROM delivery_items GROUP BY product_id").fetchall()
    }
    issued_cnts = {
        r["product_id"]: int(r["cnt"])
        for r in conn.execute("SELECT product_id, COUNT(*) AS cnt FROM delivery_issued GROUP BY product_id").fetchall()
    }
    out: dict[str, dict] = {}
    for r in prods:
        pid = r["product_id"]
        keys_en = bool(r["keys_enabled"])
        out[pid] = {
            "text": r["text"] or "",
            "files": json.loads(r["files_json"] or "[]"),
            "keys_enabled": keys_en,
            "stock": item_cnts.get(pid, 0) if keys_en else None,
            "issued": issued_cnts.get(pid, 0),
        }
    return out


def set_delivery_text(pid: str, text: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "INSERT INTO delivery_products(product_id, text, files_json, keys_enabled) VALUES(?, ?, '[]', 0) "
            "ON CONFLICT(product_id) DO UPDATE SET text = excluded.text",
            (pid, text),
        )


def add_delivery_file(pid: str, file_id: str) -> int:
    conn = get_conn()
    with conn:
        row = conn.execute("SELECT files_json FROM delivery_products WHERE product_id = ?", (pid,)).fetchone()
        files = json.loads(row["files_json"] or "[]") if row else []
        files.append(file_id)
        conn.execute(
            "INSERT INTO delivery_products(product_id, text, files_json, keys_enabled) VALUES(?, '', ?, 0) "
            "ON CONFLICT(product_id) DO UPDATE SET files_json = excluded.files_json",
            (pid, json.dumps(files, ensure_ascii=False)),
        )
    return len(files)


def clear_delivery_files(pid: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute("UPDATE delivery_products SET files_json = '[]' WHERE product_id = ?", (pid,))


def delete_delivery_product(pid: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM delivery_items WHERE product_id = ?", (pid,))
        conn.execute("DELETE FROM delivery_issued WHERE product_id = ?", (pid,))
        conn.execute("DELETE FROM delivery_products WHERE product_id = ?", (pid,))


def clear_product_keys(pid: str, disable_tracking: bool = False) -> None:
    """Обнуляет остаток (keys_enabled=1) или убирает ограничение по остатку (disable_tracking=True)."""
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM delivery_items WHERE product_id = ?", (pid,))
        if disable_tracking:
            conn.execute("UPDATE delivery_products SET keys_enabled = 0 WHERE product_id = ?", (pid,))
        else:
            conn.execute(
                "INSERT INTO delivery_products(product_id, text, files_json, keys_enabled) VALUES(?, '', '[]', 1) "
                "ON CONFLICT(product_id) DO UPDATE SET keys_enabled = 1",
                (pid,),
            )


def reset_issued_history(pid: str) -> int:
    conn = get_conn()
    with conn:
        cur = conn.execute("DELETE FROM delivery_issued WHERE product_id = ?", (pid,))
    return cur.rowcount


def stock_count(pid: str) -> int | None:
    conn = get_conn()
    row = conn.execute("SELECT keys_enabled FROM delivery_products WHERE product_id = ?", (pid,)).fetchone()
    if row is None or not row["keys_enabled"]:
        return None
    cnt = conn.execute("SELECT COUNT(*) AS cnt FROM delivery_items WHERE product_id = ?", (pid,)).fetchone()
    return int(cnt["cnt"] or 0)


def issued_count(pid: str) -> int:
    row = get_conn().execute("SELECT COUNT(*) AS cnt FROM delivery_issued WHERE product_id = ?", (pid,)).fetchone()
    return int(row["cnt"] or 0)


def existing_hashes(pid: str) -> set[str]:
    conn = get_conn()
    a = {r["entry_hash"] for r in conn.execute("SELECT entry_hash FROM delivery_items WHERE product_id = ?", (pid,)).fetchall()}
    b = {r["entry_hash"] for r in conn.execute("SELECT entry_hash FROM delivery_issued WHERE product_id = ?", (pid,)).fetchall()}
    return a | b


def existing_queued_hashes(pid: str) -> set[str]:
    conn = get_conn()
    return {r["entry_hash"] for r in conn.execute("SELECT entry_hash FROM delivery_items WHERE product_id = ?", (pid,)).fetchall()}


# ---------- база почт и ИИ-аккаунтов (.ods) ----------

def _row_to_mail_base(r: sqlite3.Row) -> dict:
    return {
        "sheet": r["sheet"],
        "email_key": r["email_key"],
        "row_num": int(r["row_num"] or 0),
        "email": r["email"],
        "mail_password": r["mail_password"] or "",
        "service_password": r["service_password"] or "",
        "plan": r["plan"] or "",
        "status": r["status"] or "",
        "date_info": r["date_info"] or "",
        "buyer": r["buyer"] or "",
        "note": r["note"] or "",
        "product_id": r["product_id"] or "",
        "entry_hash": r["entry_hash"] or "",
        "updated_at": float(r["updated_at"] or 0),
    }


def upsert_mail_base_rows(
    sheet: str,
    rows: list[dict],
    only_new: bool = False,
    preserve_existing_status: bool = False,
) -> dict:
    """Сохраняет строки листа в mail_base, продолжая нумерацию и не затирая проданные аккаунты."""
    conn = get_conn()
    now = time.time()
    stats: dict = {
        "total": 0,
        "added": 0,
        "updated": 0,
        "kept_sold": 0,
        "dupes": 0,
        "new_rows": [],
        "first_num": 0,
        "last_num": 0,
        "total_in_sheet": 0,
    }
    with conn:
        num_rows = conn.execute(
            "SELECT row_num FROM mail_base WHERE sheet = ? AND row_num > 0",
            (sheet,),
        ).fetchall()
        used_nums = {int(r["row_num"]) for r in num_rows}
        max_num = max(used_nums, default=0)

        for row in rows:
            email = str(row.get("email") or "").strip()
            if not email:
                continue
            ekey = email.lower()
            stats["total"] += 1
            existing = conn.execute(
                "SELECT * FROM mail_base WHERE sheet = ? AND email_key = ?",
                (sheet, ekey),
            ).fetchone()
            row_num = int(row.get("row_num") or 0)
            mail_pw = str(row.get("mail_password") or "")
            svc_pw = str(row.get("service_password") or "")
            plan = str(row.get("plan") or "")
            status = _normalize_import_status(str(row.get("status") or ""))
            date_info = str(row.get("date_info") or "").strip()
            buyer = str(row.get("buyer") or "").strip()
            note = str(row.get("note") or "").strip()

            if existing is None:
                if row_num > 0 and row_num not in used_nums:
                    assigned_num = row_num
                else:
                    assigned_num = max_num + 1
                used_nums.add(assigned_num)
                if assigned_num > max_num:
                    max_num = assigned_num
                conn.execute(
                    "INSERT INTO mail_base("
                    "sheet, email_key, row_num, email, mail_password, service_password, plan, "
                    "status, date_info, buyer, note, product_id, entry_hash, updated_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?)",
                    (sheet, ekey, assigned_num, email, mail_pw, svc_pw, plan, status, date_info, buyer, note, now),
                )
                stats["added"] += 1
                stats["new_rows"].append({
                    "row_num": assigned_num,
                    "email": email,
                    "mail_password": mail_pw,
                    "service_password": svc_pw,
                    "plan": plan,
                    "status": status,
                    "date_info": date_info,
                    "buyer": buyer,
                    "note": note,
                })
                if not stats["first_num"] or assigned_num < stats["first_num"]:
                    stats["first_num"] = assigned_num
                if assigned_num > stats["last_num"]:
                    stats["last_num"] = assigned_num
                continue

            if only_new:
                stats["dupes"] += 1
                continue

            if is_real_sold_status(existing["status"]):
                stats["kept_sold"] += 1
                continue

            existing_num = int(existing["row_num"] or 0)
            if preserve_existing_status:
                final_num = existing_num if existing_num > 0 else (row_num if row_num > 0 and row_num not in used_nums else max_num + 1)
                final_status = status if status else (existing["status"] or "")
            else:
                final_num = row_num if (row_num > 0 and (row_num == existing_num or row_num not in used_nums)) else existing_num
                final_status = status if status else ""
            if final_num != existing_num and final_num > 0:
                if existing_num in used_nums:
                    used_nums.discard(existing_num)
                used_nums.add(final_num)
                if final_num > max_num:
                    max_num = final_num
            final_plan = plan if plan else (existing["plan"] or "")
            final_date = date_info if date_info else (existing["date_info"] or "")
            final_buyer = buyer if buyer else (existing["buyer"] or "")
            final_note = note if note else (existing["note"] or "")
            final_mpw = mail_pw if mail_pw else (existing["mail_password"] or "")
            final_spw = svc_pw if svc_pw else (existing["service_password"] or "")
            changed = (
                final_num != existing_num
                or final_mpw != (existing["mail_password"] or "")
                or final_spw != (existing["service_password"] or "")
                or final_plan != (existing["plan"] or "")
                or final_status != (existing["status"] or "")
                or final_date != (existing["date_info"] or "")
                or final_buyer != (existing["buyer"] or "")
                or final_note != (existing["note"] or "")
            )
            if changed:
                conn.execute(
                    "UPDATE mail_base SET row_num=?, email=?, mail_password=?, service_password=?, "
                    "plan=?, status=?, date_info=?, buyer=?, note=?, updated_at=? "
                    "WHERE sheet=? AND email_key=?",
                    (
                        final_num, email, final_mpw, final_spw, final_plan,
                        final_status, final_date, final_buyer, final_note, now,
                        sheet, ekey,
                    ),
                )
                stats["updated"] += 1
            else:
                stats["dupes"] += 1
        stats["total_in_sheet"] = int(
            conn.execute("SELECT COUNT(*) AS cnt FROM mail_base WHERE sheet = ?", (sheet,)).fetchone()["cnt"] or 0
        )
    return stats


def list_mail_base(sheet: str | None = None) -> dict[str, list[dict]]:
    conn = get_conn()
    if sheet is not None:
        rows = conn.execute(
            "SELECT * FROM mail_base WHERE sheet = ? ORDER BY (row_num = 0), row_num ASC, email_key ASC",
            (sheet,),
        ).fetchall()
        return {sheet: [_row_to_mail_base(r) for r in rows]}
    rows = conn.execute(
        "SELECT * FROM mail_base ORDER BY sheet ASC, (row_num = 0), row_num ASC, email_key ASC"
    ).fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["sheet"], []).append(_row_to_mail_base(r))
    return out


def mail_base_count() -> int:
    row = get_conn().execute("SELECT COUNT(*) AS cnt FROM mail_base").fetchone()
    return int(row["cnt"] or 0)


def remove_delivery_items_by_hashes(pairs: list[tuple[str, str]]) -> int:
    """Удаляет конкретные (product_id, entry_hash) из очереди продаж (delivery_items) одной транзакцией."""
    uniq = {(str(pid), str(eh)) for pid, eh in pairs if pid and eh}
    if not uniq:
        return 0
    conn = get_conn()
    removed = 0
    with conn:
        for pid, eh in uniq:
            cur = conn.execute(
                "DELETE FROM delivery_items WHERE product_id = ? AND entry_hash = ?",
                (pid, eh),
            )
            removed += cur.rowcount
    return removed


def clear_mail_base_sync_links(sheet: str, email_keys: list[str]) -> None:
    """Сбрасывает entry_hash у снятых с продажи непроданных строк mail_base."""
    if not email_keys:
        return
    conn = get_conn()
    now = time.time()
    with conn:
        for email_key in email_keys:
            ekey = email_key.lower()
            cur = conn.execute(
                "SELECT status FROM mail_base WHERE sheet = ? AND email_key = ?",
                (sheet, ekey),
            ).fetchone()
            if cur is None or is_real_sold_status(cur["status"]):
                continue
            conn.execute(
                "UPDATE mail_base SET entry_hash = '', updated_at = ? WHERE sheet = ? AND email_key = ?",
                (now, sheet, ekey),
            )


def mark_mail_base_synced(sheet: str, pid: str, links: list[tuple[str, str]]) -> None:
    """Привязывает строки листа mail_base к (product_id, entry_hash); статус «в наличии» считается динамически по складу."""
    if not links:
        return
    conn = get_conn()
    now = time.time()
    with conn:
        for email_key, entry_hash in links:
            ekey = email_key.lower()
            cur = conn.execute(
                "SELECT status FROM mail_base WHERE sheet = ? AND email_key = ?",
                (sheet, ekey),
            ).fetchone()
            if cur is None or is_sold_status(cur["status"]):
                continue
            conn.execute(
                "UPDATE mail_base SET product_id = ?, entry_hash = ?, updated_at = ? "
                "WHERE sheet = ? AND email_key = ?",
                (pid, entry_hash, now, sheet, ekey),
            )


def _mark_mail_base_sold_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    entry_hash: str,
    payload,
    order_id: str,
    buyer_label: str,
    now: float,
) -> None:
    dt_full = time.strftime("%d.%m.%Y %H:%M", time.localtime(now))
    dt_short = time.strftime("%d.%m.%Y", time.localtime(now))
    buyer_text = f"{buyer_label} · №{order_id}" if buyer_label else f"Заказ №{order_id}"
    rows = conn.execute(
        "SELECT sheet, email_key, date_info, status FROM mail_base WHERE product_id = ? AND entry_hash = ?",
        (pid, entry_hash),
    ).fetchall()
    if not rows and isinstance(payload, dict) and payload.get("login"):
        ekey = str(payload["login"]).strip().lower()
        rows = conn.execute(
            "SELECT sheet, email_key, date_info, status FROM mail_base "
            "WHERE product_id = ? AND email_key = ?",
            (pid, ekey),
        ).fetchall()
    for r in rows:
        old_date = (r["date_info"] or "").strip()
        new_date = dt_full if not old_date else (old_date if "продано" in old_date.lower() else f"{old_date} · продано {dt_short}")
        conn.execute(
            "UPDATE mail_base SET status = 'продан', date_info = ?, buyer = ?, updated_at = ? "
            "WHERE sheet = ? AND email_key = ?",
            (new_date, buyer_text, now, r["sheet"], r["email_key"]),
        )


def list_delivery_items(pid: str, limit: int | None = None) -> list:
    conn = get_conn()
    if limit is not None:
        rows = conn.execute(
            "SELECT payload_json FROM delivery_items WHERE product_id = ? ORDER BY id ASC LIMIT ?",
            (pid, int(limit)),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT payload_json FROM delivery_items WHERE product_id = ? ORDER BY id ASC",
            (pid,),
        ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


def insert_delivery_items(pid: str, hashed_entries: list[tuple[str, object]]) -> tuple[int, int]:
    """Вставляет (entry_hash, entry) в склад товара одной транзакцией, отсеивая дубли и уже выданные."""
    conn = get_conn()
    now = time.time()
    added, dupes = 0, 0
    with conn:
        conn.execute(
            "INSERT INTO delivery_products(product_id, text, files_json, keys_enabled) VALUES(?, '', '[]', 1) "
            "ON CONFLICT(product_id) DO UPDATE SET keys_enabled = 1",
            (pid,),
        )
        seen = existing_hashes(pid)
        to_insert = []
        for h, entry in hashed_entries:
            if h in seen:
                dupes += 1
                continue
            seen.add(h)
            to_insert.append((pid, h, json.dumps(entry, ensure_ascii=False), now))
            added += 1
        if to_insert:
            conn.executemany(
                "INSERT OR IGNORE INTO delivery_items(product_id, entry_hash, payload_json, created) "
                "VALUES(?, ?, ?, ?)",
                to_insert,
            )
    return added, dupes


def all_raw_stocks() -> dict[str, int]:
    """Возвращает {product_id: total_items} для всех товаров с keys_enabled=1."""
    rows = get_conn().execute(
        "SELECT dp.product_id, COUNT(di.id) AS cnt "
        "FROM delivery_products dp "
        "LEFT JOIN delivery_items di ON di.product_id = dp.product_id "
        "WHERE dp.keys_enabled = 1 "
        "GROUP BY dp.product_id"
    ).fetchall()
    return {r["product_id"]: int(r["cnt"] or 0) for r in rows}


def commit_paid_order(
    order: dict,
    method: str,
    build_parts_fn,
    *,
    enforce_promo: bool = False,
) -> tuple[bool, list[dict], list[str], dict[str, int | None]]:
    """
    Атомарно в одной SQLite-транзакции:
    1) проверяет, что заказ ещё pending;
    2) забирает FIFO-аккаунты/ключи и записывает их хеши в delivery_issued;
    3) атомарно проверяет и увеличивает счётчик использований промокода;
    4) переводит заказ в paid и сохраняет выдачу.
    Возвращает (applied, parts, manual, remaining_stocks).
    """
    conn = get_conn()
    now = time.time()
    with conn:
        row = conn.execute("SELECT status FROM orders WHERE id = ?", (order["id"],)).fetchone()
        if not row or row["status"] != "pending":
            return False, [], [], {}

        pcode = order.get("promo")
        if pcode:
            cur = conn.execute(
                "UPDATE promos SET used = used + 1 WHERE code = ? "
                "AND (limit_cnt = 0 OR used < limit_cnt) "
                "AND (expires = 0 OR expires > ?)",
                (pcode, now),
            )
            if cur.rowcount == 0:
                if enforce_promo:
                    return False, [], [], {}
                conn.execute("UPDATE promos SET used = used + 1 WHERE code = ?", (pcode,))

        order["status"] = "paid"
        order["paid_via"] = method
        order["paid_at"] = now

        def pop_items_in_tx(pid: str, qty: int) -> tuple[dict, list]:
            prow = conn.execute("SELECT * FROM delivery_products WHERE product_id = ?", (pid,)).fetchone()
            if prow is None:
                return {"text": "", "files": [], "keys_enabled": False}, []
            cfg = {
                "text": prow["text"] or "",
                "files": json.loads(prow["files_json"] or "[]"),
                "keys_enabled": bool(prow["keys_enabled"]),
            }
            if not cfg["keys_enabled"]:
                return cfg, []
            irows = conn.execute(
                "SELECT id, entry_hash, payload_json FROM delivery_items "
                "WHERE product_id = ? ORDER BY id ASC LIMIT ?",
                (pid, int(qty)),
            ).fetchall()
            if irows:
                ids = [(int(r["id"]),) for r in irows]
                conn.executemany("DELETE FROM delivery_items WHERE id = ?", ids)
                buyer_label = " ".join(plain(order.get("who", "")).split())[:100]
                buyer_id = int(order["user_id"]) if order.get("user_id") is not None else None
                conn.executemany(
                    "INSERT OR IGNORE INTO delivery_issued("
                    "product_id, entry_hash, issued_at, payload_json, order_id, buyer_id, buyer_label"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?)",
                    [
                        (pid, r["entry_hash"], now, r["payload_json"], str(order["id"]), buyer_id, buyer_label)
                        for r in irows
                    ],
                )
                for r in irows:
                    _mark_mail_base_sold_in_tx(
                        conn, pid, r["entry_hash"], json.loads(r["payload_json"]), str(order["id"]), buyer_label, now
                    )
            return cfg, [json.loads(r["payload_json"]) for r in irows]

        parts, manual = build_parts_fn(order, pop_items_in_tx)
        order["delivered"] = parts
        _upsert_order_in_tx(conn, order)

        rem: dict[str, int | None] = {}
        for item in order.get("items", []):
            pid = item["id"]
            if pid in rem:
                continue
            prow = conn.execute("SELECT keys_enabled FROM delivery_products WHERE product_id = ?", (pid,)).fetchone()
            if prow and prow["keys_enabled"]:
                c = conn.execute("SELECT COUNT(*) AS cnt FROM delivery_items WHERE product_id = ?", (pid,)).fetchone()
                rem[pid] = int(c["cnt"] or 0)
            else:
                rem[pid] = None

    return True, parts, manual, rem


# ---------- статистика ----------

def _pct(num: int, den: int) -> int:
    if den <= 0:
        return 0
    return min(100, round(num * 100 / den))


def _process_rss_mb() -> float | None:
    """Текущее потребление RAM процессом (МБ) из /proc/self/status на Linux."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                return round(kb / 1024, 1)
    except OSError:
        pass
    except (ValueError, IndexError):
        pass
    return None


def db_size_bytes() -> int:
    total = 0
    for p in (_db_path, _db_path.with_name(_db_path.name + "-wal"), _db_path.with_name(_db_path.name + "-shm")):
        try:
            if p.exists():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def admin_dashboard_summary(now: float | None = None) -> dict:
    """Сводные показатели для главной карточки /admin и экрана состояния."""
    now = now or time.time()
    conn = get_conn()
    r24 = conn.execute(
        "SELECT COUNT(*) AS cnt, "
        "COALESCE(SUM(CASE WHEN paid_via != 'stars' THEN total ELSE 0 END), 0) AS rub, "
        "COALESCE(SUM(CASE WHEN paid_via = 'stars' THEN stars ELSE 0 END), 0) AS stars "
        "FROM orders WHERE status = 'paid' AND COALESCE(paid_at, created) >= ?",
        (now - 86400,),
    ).fetchone()
    pend = int(conn.execute("SELECT COUNT(*) AS cnt FROM orders WHERE status = 'pending'").fetchone()["cnt"] or 0)
    users_total, users_active = user_counts()
    mb_rows = conn.execute("SELECT sheet, status FROM mail_base").fetchall()
    mb_main = sum(1 for r in mb_rows if r["sheet"] == "Почты")
    mb_sold = sum(1 for r in mb_rows if r["sheet"] != "Почты" and is_real_sold_status(r["status"] or ""))
    return {
        "today_paid": int(r24["cnt"] or 0),
        "today_rub": int(r24["rub"] or 0),
        "today_stars": int(r24["stars"] or 0),
        "pending": pend,
        "users_total": users_total,
        "users_active": users_active,
        "mail_base_total": len(mb_rows),
        "mail_base_main": mb_main,
        "mail_base_sold": mb_sold,
        "db_bytes": db_size_bytes(),
        "ram_mb": _process_rss_mb(),
    }


def stats_text(now: float | None = None) -> str:
    now = now or time.time()
    conn = get_conn()
    lines = ["📊 <b>Статистика</b>"]
    for label, secs in (("24 часа", 86400), ("7 дней", 7 * 86400), ("30 дней", 30 * 86400), ("всё время", None)):
        if secs is None:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, "
                "COALESCE(SUM(CASE WHEN paid_via != 'stars' THEN total ELSE 0 END), 0) AS rub, "
                "COALESCE(SUM(CASE WHEN paid_via = 'stars' THEN stars ELSE 0 END), 0) AS stars "
                "FROM orders WHERE status = 'paid'"
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, "
                "COALESCE(SUM(CASE WHEN paid_via != 'stars' THEN total ELSE 0 END), 0) AS rub, "
                "COALESCE(SUM(CASE WHEN paid_via = 'stars' THEN stars ELSE 0 END), 0) AS stars "
                "FROM orders WHERE status = 'paid' AND COALESCE(paid_at, created) >= ?",
                (now - secs,),
            ).fetchone()
        cnt, rub, stars = int(row["cnt"] or 0), int(row["rub"] or 0), int(row["stars"] or 0)
        sums = [s for s in (f"{rub} {PAY_SIGN}" if rub or not stars else "", f"{stars} ⭐" if stars else "") if s]
        lines.append(f"{label}: {cnt} зак. · {' + '.join(sums)}")

    # Воронка конверсии
    since30 = now - 30 * 86400
    u_new_30 = int(conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE joined >= ?", (since30,)).fetchone()["cnt"] or 0)
    o30 = conn.execute(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END) AS paid, "
        "SUM(CASE WHEN status IN ('expired', 'cancelled') THEN 1 ELSE 0 END) AS lost, "
        "SUM(CASE WHEN status = 'paid' AND paid_via != 'stars' THEN 1 ELSE 0 END) AS rub_cnt, "
        "COALESCE(SUM(CASE WHEN status = 'paid' AND paid_via != 'stars' THEN total ELSE 0 END), 0) AS rub_sum "
        "FROM orders WHERE created >= ?",
        (since30,),
    ).fetchone()
    o30_all = int(o30["total"] or 0)
    o30_paid = int(o30["paid"] or 0)
    o30_lost = int(o30["lost"] or 0)
    o30_rub_cnt = int(o30["rub_cnt"] or 0)
    o30_rub_sum = int(o30["rub_sum"] or 0)

    u_total = int(conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"] or 0)
    u_ordered = int(conn.execute("SELECT COUNT(DISTINCT user_id) AS cnt FROM orders").fetchone()["cnt"] or 0)
    u_paid = int(conn.execute("SELECT COUNT(DISTINCT user_id) AS cnt FROM orders WHERE status = 'paid'").fetchone()["cnt"] or 0)
    u_base = max(u_total, u_ordered)

    lines.append("\n<b>📈 Воронка</b>")
    lines.append(
        f"30 дней: новых людей {u_new_30} · заказов {o30_all} → оплачено {o30_paid} ({_pct(o30_paid, o30_all)}%)"
        + (f" · отм./проср.: {o30_lost}" if o30_lost else "")
    )
    lines.append(
        f"Всё время: зашли {u_base} → оформили {u_ordered} ({_pct(u_ordered, u_base)}%) → купили {u_paid} ({_pct(u_paid, u_base)}%)"
    )
    if o30_rub_cnt > 0:
        lines.append(f"Средний чек (30 дн.): {round(o30_rub_sum / o30_rub_cnt)} {PAY_SIGN}")

    top: dict[str, list[int]] = {}
    rows = conn.execute(
        "SELECT items_json FROM orders WHERE status = 'paid' AND COALESCE(paid_at, created) >= ?",
        (since30,),
    ).fetchall()
    for r in rows:
        for it in json.loads(r["items_json"] or "[]"):
            bucket = top.setdefault(it["name"], [0, 0])
            bucket[0] += int(it["qty"])
            bucket[1] += int(it["cost"])
    ranked = sorted(top.items(), key=lambda kv: kv[1][1], reverse=True)[:5]
    if ranked:
        lines.append("\n<b>Топ товаров за 30 дней</b>")
        lines += [
            f"{n}. {html.escape(name)} · {qty} шт. · {cost} {PAY_SIGN}"
            for n, (name, (qty, cost)) in enumerate(ranked, 1)
        ]
    pend = int(conn.execute("SELECT COUNT(*) AS cnt FROM orders WHERE status = 'pending'").fetchone()["cnt"] or 0)
    lines.append(f"\n⏳ Ждут оплаты: {pend}")
    return "\n".join(lines)


# ---------- резервные копии SQLite ----------

def has_backup_data() -> bool:
    conn = get_conn()
    for tbl in ("orders", "delivery_products", "delivery_items", "users", "promos", "mail_base", "reviews"):
        if conn.execute(f"SELECT 1 FROM {tbl} LIMIT 1").fetchone():
            return True
    return False


def build_backup_bytes() -> tuple[bytes, int]:
    """Делает консистентный онлайн-снимок SQLite через backup() API и пакует его в .zip вместе с products.json."""
    conn = get_conn()
    buf = io.BytesIO()
    count = 0
    with tempfile.TemporaryDirectory() as td:
        snap = Path(td) / "shop.db"
        dst = sqlite3.connect(str(snap))
        try:
            conn.backup(dst)
        finally:
            dst.close()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if snap.exists():
                zf.write(snap, arcname="shop.db")
                count += 1
            if CATALOG_FILE.exists():
                zf.write(CATALOG_FILE, arcname=CATALOG_FILE.name)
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
            if not ADMIN_ID or time.time() - float(get_setting("last_backup", 0)) < 86400:
                continue
            if not has_backup_data():
                continue
            if await send_backup(bot, ADMIN_ID, "🗄 Ежедневная резервная копия SQLite-базы и ключей"):
                set_setting("last_backup", time.time())
        except Exception:
            logging.exception("Ошибка ежедневного бэкапа")


# ---------- автообслуживание SQLite и самопроверка сервера (Watchdog) ----------

WATCHDOG_INTERVAL = 1800          # проверка каждые 30 минут
WATCHDOG_ALERT_COOLDOWN = 6 * 3600
WATCHDOG_DISK_MIN_MB = 500
WATCHDOG_DISK_MIN_PCT = 10
WATCHDOG_RAM_WARN_MB = 300.0
WATCHDOG_BACKUP_MAX_AGE = 48 * 3600


def last_db_maintenance() -> dict | None:
    raw = get_setting("last_db_maint", None)
    return raw if isinstance(raw, dict) else None


def run_db_maintenance(
    now: float | None = None,
    *,
    dead_order_days: int = 45,
    expired_promo_days: int = 14,
) -> dict:
    """Безопасная уборка SQLite: старые отменённые/просроченные заказы, истёкшие личные промокоды, WAL checkpoint и optimize."""
    now = time.time() if now is None else float(now)
    conn = get_conn()
    size_before = db_size_bytes()
    dead_cutoff = now - max(31, int(dead_order_days)) * 86400
    promo_cutoff = now - max(1, int(expired_promo_days)) * 86400

    with conn:
        cur_o = conn.execute(
            "DELETE FROM orders WHERE status IN ('cancelled', 'expired') AND created < ?",
            (dead_cutoff,),
        )
        orders_pruned = int(cur_o.rowcount or 0)
        cur_p = conn.execute(
            "DELETE FROM promos WHERE owner_id > 0 AND expires > 0 AND expires < ? "
            "AND NOT EXISTS (SELECT 1 FROM orders WHERE promo = promos.code AND status = 'pending')",
            (promo_cutoff,),
        )
        promos_pruned = int(cur_p.rowcount or 0)

    wal_busy = 0
    try:
        conn.execute("PRAGMA optimize")
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row is not None:
            wal_busy = int(row[0] or 0)
    except sqlite3.OperationalError:
        logging.warning("Пропуск wal_checkpoint: база временно занята")

    gc.collect()
    size_after = db_size_bytes()
    summary = {
        "ts": now,
        "orders_pruned": orders_pruned,
        "promos_pruned": promos_pruned,
        "wal_busy": wal_busy,
        "size_before": size_before,
        "size_after": size_after,
    }
    set_setting("last_db_maint", summary)
    return summary


async def collect_system_health(
    *,
    check_api: bool = True,
    check_external: bool | None = None,
    now: float | None = None,
) -> dict:
    """Собирает срез здоровья VPS/базы/API/RAM/бэкапа и список активных проблем."""
    now = time.time() if now is None else float(now)
    issues: dict[str, str] = {}

    # 1. Свободное место на диске, где лежит SQLite
    disk_info = {"ok": True, "free_mb": None, "total_mb": None, "free_pct": None}
    try:
        du = shutil.disk_usage(str(_db_path.parent))
        free_mb = round(du.free / (1024 * 1024))
        total_mb = max(1, round(du.total / (1024 * 1024)))
        free_pct = round(du.free * 100 / du.total) if du.total > 0 else 100
        disk_ok = free_mb >= WATCHDOG_DISK_MIN_MB and free_pct >= WATCHDOG_DISK_MIN_PCT
        disk_info = {"ok": disk_ok, "free_mb": free_mb, "total_mb": total_mb, "free_pct": free_pct}
        if not disk_ok:
            issues["disk"] = (
                f"Мало места на диске VPS: свободно {free_mb} МБ ({free_pct}% из {total_mb} МБ). "
                "Очистите логи или расширьте диск."
            )
    except OSError as e:
        disk_info = {"ok": False, "free_mb": None, "total_mb": None, "free_pct": None}
        issues["disk"] = f"Не удалось проверить свободное место на диске: {e}"

    # 2. Целостность SQLite и размер WAL
    wal_path = _db_path.with_name(_db_path.name + "-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
    db_info = {"ok": True, "detail": "ok", "size_bytes": db_size_bytes(), "wal_bytes": wal_bytes}
    try:
        qrow = get_conn().execute("PRAGMA quick_check").fetchone()
        detail = str(qrow[0]) if qrow else "unknown"
        if detail.lower() != "ok":
            db_info["ok"] = False
            db_info["detail"] = detail
            issues["db"] = f"Ошибка целостности SQLite (quick_check): {detail}"
    except Exception as e:
        db_info["ok"] = False
        db_info["detail"] = str(e)
        issues["db"] = f"База SQLite не отвечает: {e}"

    # 3. Расход оперативной памяти (Linux /proc/self/status)
    ram_mb = _process_rss_mb()
    ram_ok = ram_mb is None or ram_mb < WATCHDOG_RAM_WARN_MB
    if not ram_ok:
        issues["ram"] = (
            f"Высокий расход RAM процессом бота: {ram_mb} МБ (порог {WATCHDOG_RAM_WARN_MB:g} МБ)."
        )

    # 4. Локальный HTTP API мини-аппа
    api_info = {"ok": True, "detail": "OK"}
    if STATE.get("api_error"):
        api_info = {"ok": False, "detail": str(STATE["api_error"])}
        issues["api"] = str(STATE["api_error"])
    elif check_api:
        try:
            session = get_http_session()
            async with session.get(
                f"http://127.0.0.1:{API_PORT}/api/health",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status != 200 or not isinstance(data, dict) or not data.get("ok"):
                    api_info = {"ok": False, "detail": f"HTTP {resp.status}"}
                    issues["api"] = f"Локальный API мини-аппа ответил некорректно (HTTP {resp.status})."
        except Exception as e:
            api_info = {"ok": False, "detail": str(e)}
            issues["api"] = f"Локальный API мини-аппа (127.0.0.1:{API_PORT}) не отвечает: {e}"
    else:
        api_info = {"ok": True, "detail": "не проверялось"}

    # 4b. Внешний HTTPS API (Caddy + SSL + DNS) — проверяем, когда локальный API работает
    ext_api_info = {"ok": True, "detail": "не проверялось", "url": ""}
    want_ext = check_api if check_external is None else bool(check_external)
    if want_ext and api_info["ok"]:
        ext_base = ""
        try:
            if CATALOG_FILE.exists():
                cat_raw = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
                if isinstance(cat_raw, dict):
                    ext_base = str(cat_raw.get("api_url") or "").strip().rstrip("/")
        except Exception:
            ext_base = ""
        if ext_base.startswith("https://"):
            ext_url = f"{ext_base}/api/health"
            ext_api_info["url"] = ext_url
            try:
                session = get_http_session()
                async with session.get(
                    ext_url,
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status != 200 or not isinstance(data, dict) or not data.get("ok"):
                        ext_api_info = {"ok": False, "detail": f"HTTP {resp.status}", "url": ext_url}
                        issues["ext_api"] = (
                            f"Внешний HTTPS API ({ext_url}) ответил некорректно (HTTP {resp.status}). "
                            "Проверьте Caddy и SSL-сертификат."
                        )
                    else:
                        ext_api_info = {"ok": True, "detail": "OK", "url": ext_url}
            except Exception as e:
                ext_api_info = {"ok": False, "detail": str(e), "url": ext_url}
                issues["ext_api"] = (
                    f"Внешний HTTPS API ({ext_url}) недоступен (проверьте Caddy, домен и SSL): {e}"
                )
        else:
            ext_api_info = {"ok": True, "detail": "не задан", "url": ""}
    elif not api_info["ok"]:
        ext_api_info = {"ok": False, "detail": "пропущено (локальный API недоступен)", "url": ""}

    # 5. Свежесть ежедневного бэкапа (предупреждаем, только если есть данные и бэкапа не было > 48 ч)
    backup_info = {"ok": True, "age_hours": None}
    try:
        if (config.ADMIN_ID or ADMIN_ID) and has_backup_data():
            last_bk = float(get_setting("last_backup", 0) or 0)
            uptime = now - float(STATE.get("started_at") or now)
            if last_bk > 0:
                age_s = max(0.0, now - last_bk)
                backup_info["age_hours"] = round(age_s / 3600, 1)
                if age_s > WATCHDOG_BACKUP_MAX_AGE:
                    backup_info["ok"] = False
                    issues["backup"] = (
                        f"Резервная копия базы не отправлялась уже {round(age_s / 3600)} ч. "
                        "Проверьте /backup."
                    )
            elif uptime > 26 * 3600:
                backup_info["ok"] = False
                issues["backup"] = "Ежедневная резервная копия базы ещё ни разу не отправилась за сутки."
    except Exception:
        logging.exception("Ошибка проверки статуса бэкапа")

    report = {
        "ts": now,
        "ok": not issues,
        "disk": disk_info,
        "db": db_info,
        "ram_mb": ram_mb,
        "ram_ok": ram_ok,
        "api": api_info,
        "ext_api": ext_api_info,
        "backup": backup_info,
        "issues": issues,
    }
    STATE["health"] = report
    return report


async def run_watchdog_once(bot: Bot, *, check_api: bool = True, now: float | None = None) -> dict:
    """Запускает одну проверку здоровья, шлёт тревоги при сбое и уведомления при восстановлении."""
    report = await collect_system_health(check_api=check_api, now=now)
    active: dict[str, str] = STATE.setdefault("watchdog_active", {})
    for key, msg in report["issues"].items():
        active[key] = msg
        await alert_admin(f"wd:{key}", msg, cooldown=WATCHDOG_ALERT_COOLDOWN)
    for key in [k for k in active if k not in report["issues"]]:
        prev = active.pop(key)
        await notify_admin_recovery(f"wd:{key}", f"Проблема устранена ({prev})")
    prune_runtime_caches()
    return report


async def health_watcher(bot: Bot) -> None:
    """Фоновый Watchdog (раз в 30 мин) + ежесуточное автообслуживание SQLite."""
    await asyncio.sleep(30)
    try:
        await run_watchdog_once(bot)
    except Exception:
        logging.exception("Ошибка стартовой самопроверки Watchdog")
    while True:
        await asyncio.sleep(WATCHDOG_INTERVAL)
        try:
            await run_watchdog_once(bot)
        except Exception:
            logging.exception("Ошибка самопроверки Watchdog")
        try:
            now = time.time()
            last_m = last_db_maintenance()
            uptime = now - float(STATE.get("started_at") or now)
            due = (last_m is None and uptime >= 3600) or (
                last_m is not None and now - float(last_m.get("ts") or 0) >= 86400
            )
            if due:
                res = run_db_maintenance(now=now)
                logging.info(
                    "Автообслуживание SQLite: удалено заказов=%s, промокодов=%s, размер %s -> %s Б",
                    res["orders_pruned"], res["promos_pruned"], res["size_before"], res["size_after"],
                )
        except Exception:
            logging.exception("Ошибка автообслуживания SQLite")
