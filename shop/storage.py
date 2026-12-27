import asyncio
import hashlib
import html
import io
import json
import logging
import os
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

from aiogram import Bot
from aiogram.types import BufferedInputFile

from config import ADMIN_ID, DATA_DIR, LOW_STOCK_THRESHOLD, REMIND_AFTER_MIN, STARS_ON, STARS_RUB_RATE
from shop.state import CATALOG_FILE, plain

ORDER_TTL = 24 * 3600      # неоплаченный заказ закрывается через сутки
RESERVE_TTL = 15 * 60      # мягкий резерв ключей на время оформления оплаты (15 мин)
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
            unsub INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_users_unsub ON users(unsub);

        CREATE TABLE IF NOT EXISTS promos (
            code TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            value INTEGER NOT NULL,
            limit_cnt INTEGER NOT NULL DEFAULT 0,
            used INTEGER NOT NULL DEFAULT 0,
            expires REAL NOT NULL DEFAULT 0,
            min_total INTEGER NOT NULL DEFAULT 0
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
            items_json TEXT NOT NULL DEFAULT '[]',
            pay_json TEXT NOT NULL DEFAULT '[]',
            delivered_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
        CREATE INDEX IF NOT EXISTS idx_orders_user_created ON orders(user_id, created DESC);
        CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created DESC);
        CREATE INDEX IF NOT EXISTS idx_orders_promo_status ON orders(promo, status);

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
    issued_cols = {r["name"] for r in conn.execute("PRAGMA table_info(delivery_issued)").fetchall()}
    for col_name, col_def in (
        ("payload_json", "TEXT NOT NULL DEFAULT ''"),
        ("order_id", "TEXT NOT NULL DEFAULT ''"),
        ("buyer_id", "INTEGER"),
        ("buyer_label", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col_name not in issued_cols:
            conn.execute(f"ALTER TABLE delivery_issued ADD COLUMN {col_name} {col_def}")
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', '2')")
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
    }


def get_promo(code: str) -> dict | None:
    row = get_conn().execute("SELECT * FROM promos WHERE code = ?", (code.strip().upper(),)).fetchone()
    return _row_to_promo(row) if row else None


def list_promos() -> list[dict]:
    rows = get_conn().execute("SELECT * FROM promos ORDER BY code ASC").fetchall()
    return [_row_to_promo(r) for r in rows]


def save_promo(promo: dict) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO promos(code, kind, value, limit_cnt, used, expires, min_total) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                promo["code"],
                promo["kind"],
                int(promo["value"]),
                int(promo.get("limit", 0)),
                int(promo.get("used", 0)),
                float(promo.get("expires", 0)),
                int(promo.get("min_total", 0)),
            ),
        )


def delete_promo(code: str) -> bool:
    conn = get_conn()
    with conn:
        cur = conn.execute("DELETE FROM promos WHERE code = ?", (code.strip().upper(),))
    return cur.rowcount > 0


def promo_reserved(code: str, now: float | None = None) -> int:
    now = now or time.time()
    row = get_conn().execute(
        "SELECT COUNT(*) AS cnt FROM orders "
        "WHERE status = 'pending' AND promo = ? "
        "AND MIN(created + ?, COALESCE(reserved_until, created + ?)) > ?",
        (code, ORDER_TTL, RESERVE_TTL, now),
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
        "INSERT OR REPLACE INTO orders("
        "id, user_id, who, text, total, stars, promo, discount, status, paid_via, stars_charge, "
        "created, paid_at, refunded_at, reserved_until, reminded, items_json, pay_json, delivered_json"
        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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


def commit_paid_order(order: dict, method: str, build_parts_fn) -> tuple[bool, list[dict], list[str], dict[str, int | None]]:
    """
    Атомарно в одной SQLite-транзакции:
    1) проверяет, что заказ ещё pending;
    2) забирает FIFO-аккаунты/ключи и записывает их хеши в delivery_issued;
    3) увеличивает счётчик использований промокода;
    4) переводит заказ в paid и сохраняет выдачу.
    Возвращает (applied, parts, manual, remaining_stocks).
    """
    conn = get_conn()
    now = time.time()
    with conn:
        row = conn.execute("SELECT status FROM orders WHERE id = ?", (order["id"],)).fetchone()
        if not row or row["status"] != "pending":
            return False, [], [], {}

        order["status"] = "paid"
        order["paid_via"] = method
        order["paid_at"] = now

        pcode = order.get("promo")
        if pcode:
            conn.execute("UPDATE promos SET used = used + 1 WHERE code = ?", (pcode,))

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
    for tbl in ("orders", "delivery_products", "delivery_items", "users", "promos", "mail_base"):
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
