import csv
import hashlib
import html
import io
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape, quoteattr

from aiogram import Bot

from shop.storage import (
    ORDER_TTL,
    PAY_INIT_TTL,
    PAY_SIGN,
    PAY_WINDOW,
    RESERVE_TTL,
    active_reserved_counts,
    all_raw_stocks,
    insert_delivery_items,
    is_real_sold_status,
    is_sold_status,
    set_order_reserved_until,
    stock_count,
)

MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_XLSX_UNZIP = 20 * 1024 * 1024
MAX_XLSX_COLS = 100
MAX_XLSX_ROWS = 20_000
MAX_XLSX_CELLS = 100_000
MAX_XLSX_SHARED_STRINGS = 100_000
MAX_ODS_CELLS = 100_000
MAX_RESERVE_WINDOW = PAY_WINDOW   # мягкий резерв нельзя бесконечно продлевать дальше 1 ч от создания заказа
ACCOUNT_DELIMS = ("\t", ";", "|", ":")
_EMAIL_RE = re.compile(r"^[^@\s:;|]+@[^@\s:;|]+\.[A-Za-z0-9-]+$")
MAIL_BASE_MAIN = "Почты"
MAIL_BASE_SERVICES = ("Claude", "Gemini", "ChatGPT")
MAIL_BASE_SHEETS = (MAIL_BASE_MAIN, *MAIL_BASE_SERVICES)
MAIL_BASE_SHEET_CANON = {s.lower(): s for s in MAIL_BASE_SHEETS}


def stock_of(pid: str) -> int | None:
    """Сколько ключей осталось на складе. None, если товар не на ключах (количество не ограничено)."""
    return stock_count(pid)


def reserved_of(pid: str, exclude_order_id: str | None = None, now: float | None = None) -> int:
    """Сколько ключей сейчас в мягком резерве активными pending-заказами."""
    return active_reserved_counts(exclude_order_id=exclude_order_id, now=now).get(pid, 0)


def available_stock(pid: str, exclude_order_id: str | None = None) -> int | None:
    """Доступный остаток с учётом активных резервов."""
    total_keys = stock_of(pid)
    if total_keys is None:
        return None
    return max(0, total_keys - reserved_of(pid, exclude_order_id=exclude_order_id))


def all_available_stocks() -> dict[str, int]:
    """Остатки всех товаров с учётом активных резервов за два SQL-запроса."""
    raw = all_raw_stocks()
    if not raw:
        return {}
    reserved = active_reserved_counts()
    return {pid: max(0, cnt - reserved.get(pid, 0)) for pid, cnt in raw.items()}


def is_order_pay_expired(order: dict, now: float | None = None, *, for_checkout: bool = False) -> bool:
    """True, если окно оплаты заказа вышло (45 мин для создания счёта, 60 мин для завершения Stars pre_checkout)."""
    now = time.time() if now is None else now
    limit = MAX_RESERVE_WINDOW if for_checkout else PAY_INIT_TTL
    return now >= float(order["created"]) + limit


def ensure_order_reserve(order: dict, now: float | None = None) -> str | None:
    """Проверяет остаток перед выставлением счёта и продлевает мягкий резерв (не дольше 1 ч от создания)."""
    asked: dict[str, int] = {}
    names: dict[str, str] = {}
    for item in order.get("items", []):
        pid = item["id"]
        asked[pid] = asked.get(pid, 0) + int(item["qty"])
        names[pid] = item["name"]
    now = time.time() if now is None else now
    reserved = active_reserved_counts(exclude_order_id=order["id"], now=now)
    for pid, need in asked.items():
        total_keys = stock_of(pid)
        if total_keys is not None and need > max(0, total_keys - reserved.get(pid, 0)):
            return names[pid]
    until = min(order["created"] + MAX_RESERVE_WINDOW, now + RESERVE_TTL)
    if until > now:
        order["reserved_until"] = until
        set_order_reserved_until(order["id"], until)
    return None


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
    """Добавляет новые аккаунты/ключи в склад товара в SQLite, отсеивая дубли и уже выданные."""
    hashed = [(account_hash(e), e) for e in entries if account_fields(e)]
    if not hashed:
        return 0, 0
    return insert_delivery_items(pid, hashed)


def mask_secret(val: str) -> str:
    s = str(val or "")
    if len(s) <= 2:
        return "***"
    if len(s) <= 5:
        return s[0] + "***"
    return s[:2] + "***" + s[-1]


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
    letters = []
    for ch in ref:
        up = ch.upper()
        if "A" <= up <= "Z":
            letters.append(up)
            if len(letters) > 4:
                raise ValueError("Некорректная координата столбца в таблице .xlsx.")
        elif letters:
            break
    if not letters:
        return 0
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
                    if len(shared) >= MAX_XLSX_SHARED_STRINGS:
                        raise ValueError("Слишком много строк в таблице .xlsx.")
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
        total_cells = 0
        total_rows = 0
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
                    total_cells += 1
                    if total_cells > MAX_XLSX_CELLS:
                        raise ValueError("Слишком много ячеек в таблице .xlsx.")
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
                    val = val.strip()
                    ref = c_el.attrib.get("r", "")
                    if not val:
                        if not ref:
                            next_idx += 1
                        continue
                    col_idx = _col_index_from_ref(ref) if ref else next_idx
                    if col_idx >= MAX_XLSX_COLS:
                        raise ValueError(f"Слишком много столбцов в таблице .xlsx (максимум {MAX_XLSX_COLS}).")
                    next_idx = col_idx + 1
                    row_vals[col_idx] = val
                if row_vals:
                    total_rows += 1
                    if total_rows > MAX_XLSX_ROWS:
                        raise ValueError("Слишком много строк в таблице .xlsx.")
                    max_col = max(row_vals)
                    arr = [row_vals.get(i, "") for i in range(max_col + 1)]
                    while arr and not arr[-1]:
                        arr.pop()
                    if any(arr):
                        rows.append(arr)
            if rows:
                result.append((sname, rows))
        return result


def parse_ods_sheets(raw: bytes) -> list[tuple[str, list[list[str]]]]:
    """Читает все листы из .ods (LibreOffice / Calc) без сторонних библиотек."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as e:
        raise ValueError("Файл повреждён или это не настоящий .ods.") from e
    with zf:
        total_unzip = sum(info.file_size for info in zf.infolist())
        if total_unzip > MAX_XLSX_UNZIP:
            raise ValueError("Таблица слишком большая после распаковки.")
        if "content.xml" not in zf.namelist():
            raise ValueError("В файле .ods отсутствует content.xml.")
        root = ET.fromstring(zf.read("content.xml"))

    T = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    TXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
    result: list[tuple[str, list[list[str]]]] = []
    expanded_cells = 0

    for table in root.findall(f".//{T}table"):
        sname = table.attrib.get(f"{T}name", "Лист")
        rows: list[list[str]] = []
        for tr in table.findall(f"{T}table-row"):
            try:
                rep_r = max(1, int(tr.attrib.get(f"{T}number-rows-repeated", "1")))
            except ValueError:
                rep_r = 1
            row: list[str] = []
            for tc in tr:
                if tc.tag not in (f"{T}table-cell", f"{T}covered-table-cell"):
                    continue
                try:
                    rep_c = max(1, int(tc.attrib.get(f"{T}number-columns-repeated", "1")))
                except ValueError:
                    rep_c = 1
                val = "\n".join("".join(p.itertext()) for p in tc.findall(f"{TXT}p")).strip()
                if rep_c > 50 and not val:
                    continue
                if val and len(row) + rep_c > MAX_XLSX_COLS:
                    raise ValueError(f"Слишком много столбцов в таблице .ods (максимум {MAX_XLSX_COLS}).")
                expanded_cells += rep_c
                if expanded_cells > MAX_ODS_CELLS:
                    raise ValueError("Слишком много ячеек в таблице .ods.")
                row.extend([val] * rep_c)
            while row and not row[-1]:
                row.pop()
            if rep_r > 50 and not row:
                continue
            if row:
                if expanded_cells + len(row) * max(0, rep_r - 1) > MAX_ODS_CELLS:
                    raise ValueError("Слишком много строк в таблице .ods.")
                expanded_cells += len(row) * max(0, rep_r - 1)
                for _ in range(rep_r):
                    rows.append(list(row))
        while rows and not rows[-1]:
            rows.pop()
        if rows:
            result.append((sname, rows))
    if not result:
        raise ValueError("В файле .ods не найдено данных.")
    return result


def is_mail_base_sheets(sheets: list[tuple[str, list[list[str]]]]) -> bool:
    """Определяет многолистовую базу почт (Почты / Claude / Gemini / ChatGPT)."""
    for sname, rows in sheets:
        if not rows:
            continue
        if sname.strip().lower() not in MAIL_BASE_SHEET_CANON:
            continue
        norm_hdr = {_norm_col(h) for h in rows[0]}
        has_mail = any(h in ("почта", "email", "e mail", "mail") for h in norm_hdr)
        has_marker = any(
            h in ("пароль почты", "пароль claude", "пароль gemini", "пароль chatgpt", "подписка тариф", "claude", "gemini", "chatgpt")
            for h in norm_hdr
        )
        if has_mail and has_marker:
            return True
    return False


def _match_mail_base_col(col: str, is_main: bool) -> str | None:
    c = _norm_col(col)
    if c in ("№", "no", "num", "#", "номер"):
        return "num"
    if c in ("почта", "email", "e mail", "mail", "почта email"):
        return "email"
    if c in ("пароль почты", "пароль от почты", "mail password", "email password"):
        return "mail_password"
    if not is_main and c in (
        "пароль claude", "пароль gemini", "пароль chatgpt",
        "пароль ии", "пароль сервиса", "service password", "пароль аккаунта", "пароль",
    ):
        return "service_password"
    if is_main and c == "пароль":
        return "mail_password"
    if is_main and c == "claude":
        return "svc_Claude"
    if is_main and c == "gemini":
        return "svc_Gemini"
    if is_main and c == "chatgpt":
        return "svc_ChatGPT"
    if c in ("подписка тариф", "подписка", "тариф", "plan"):
        return "plan"
    if c in ("статус", "status"):
        return "status"
    if c in ("дата срок", "дата", "срок", "date"):
        return "date_info"
    if c in ("покупатель дата", "покупатель", "buyer"):
        return "buyer"
    if c in ("заметка", "примечание", "комментарий", "note"):
        return "note"
    return None


def _match_simple_mail_col(col: str) -> str | None:
    c = _norm_col(col)
    if c in ("№", "no", "num", "#", "номер", "n"):
        return "num"
    if c in ("почта", "email", "e mail", "mail", "почта email"):
        return "email"
    if c in ("пароль", "пароль почты", "пароль от почты", "пасс", "pass", "password", "pwd", "psw", "mail password", "email password"):
        return "mail_password"
    if c in ("статус", "status"):
        return "status"
    if c in ("покупатель дата", "покупатель", "buyer"):
        return "buyer"
    if c in ("заметка", "примечание", "комментарий", "note"):
        return "note"
    return None


def extract_simple_mail_rows(rows: list[list[str]]) -> list[dict] | None:
    """Распознаёт простой список почт с заголовками (например: № | Почта | Пароль), без колонки «Товар»."""
    if len(rows) < 2:
        return None
    hdr = rows[0]
    col_map: dict[str, int] = {}
    for i, h in enumerate(hdr):
        if not (h or "").strip():
            continue
        if _match_header_role(h) == "product":
            return None
        role = _match_simple_mail_col(h)
        if role is None:
            return None
        if role not in col_map:
            col_map[role] = i
    if "email" not in col_map:
        return None

    def cell(row: list[str], key: str) -> str:
        idx = col_map.get(key)
        return row[idx].strip() if (idx is not None and idx < len(row)) else ""

    out: list[dict] = []
    checked = 0
    valid = 0
    for idx, row in enumerate(rows[1:], 1):
        email = cell(row, "email")
        if not email:
            continue
        checked += 1
        if _EMAIL_RE.match(email):
            valid += 1
        raw_num = cell(row, "num")
        try:
            row_num = int(float(raw_num)) if raw_num else idx
        except ValueError:
            row_num = idx
        out.append({
            "row_num": row_num,
            "email": email,
            "mail_password": cell(row, "mail_password"),
            "service_password": "",
            "plan": "",
            "status": cell(row, "status"),
            "date_info": "",
            "buyer": cell(row, "buyer"),
            "note": cell(row, "note"),
        })
    if checked == 0 or valid / checked < 0.8:
        return None
    return out


def extract_simple_mail_rows_from_sheets(sheets: list[tuple[str, list[list[str]]]]) -> list[dict] | None:
    """Извлекает почты из одного или нескольких листов простого файла (.ods/.xlsx)."""
    combined: list[dict] = []
    for sname, rows in sheets:
        if sname.strip().lower() == "товары (справка)":
            continue
        part = extract_simple_mail_rows(rows)
        if not part:
            return None
        combined.extend(part)
    return combined or None


def extract_headerless_mail_rows(rows: list[list[str]]) -> list[dict] | None:
    """Распознаёт список email или email:password без заголовков (для кнопки «В базу почт»)."""
    out: list[dict] = []
    total = 0
    for row in rows:
        vals = [c.strip() for c in row]
        while vals and not vals[-1]:
            vals.pop()
        if not vals:
            continue
        total += 1
        email, mail_pw, row_num = "", "", 0
        if len(vals) == 1:
            s = vals[0]
            if _EMAIL_RE.match(s):
                email = s
            else:
                for sep in ACCOUNT_DELIMS:
                    if sep not in s:
                        continue
                    left, right = s.split(sep, 1)
                    if _EMAIL_RE.match(left.strip()):
                        email, mail_pw = left.strip(), right.strip()
                        break
        elif len(vals) == 2 and _EMAIL_RE.match(vals[0]):
            email, mail_pw = vals[0], vals[1]
        elif len(vals) == 3 and vals[0].isdigit() and _EMAIL_RE.match(vals[1]):
            row_num, email, mail_pw = int(vals[0]), vals[1], vals[2]
        elif len(vals) == 3 and _EMAIL_RE.match(vals[0]) and not vals[2]:
            email, mail_pw = vals[0], vals[1]
        if email:
            out.append({
                "row_num": row_num,
                "email": email,
                "mail_password": mail_pw,
                "service_password": "",
                "plan": "",
                "status": "",
                "date_info": "",
                "buyer": "",
                "note": "",
            })
    if total == 0 or not out or len(out) / total < 0.8:
        return None
    return out


def extract_headerless_mail_rows_from_sheets(sheets: list[tuple[str, list[list[str]]]]) -> list[dict] | None:
    combined: list[dict] = []
    for sname, rows in sheets:
        if sname.strip().lower() == "товары (справка)":
            continue
        part = extract_headerless_mail_rows(rows)
        if not part:
            return None
        combined.extend(part)
    return combined or None


def extract_headerless_mail_rows_from_text(raw: bytes) -> list[dict] | None:
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return None
    rows = [[ln] for ln in text.splitlines() if ln.strip()]
    return extract_headerless_mail_rows(rows)


def parse_mail_base_sheets(sheets: list[tuple[str, list[list[str]]]]) -> dict[str, list[dict]]:
    """Разбирает листы базы почт (Почты, Claude, Gemini, ChatGPT) в нормализованные записи."""
    parsed: dict[str, list[dict]] = {}
    for sname, rows in sheets:
        canon = MAIL_BASE_SHEET_CANON.get(sname.strip().lower())
        if not canon or not rows:
            continue
        is_main = canon == MAIL_BASE_MAIN
        hdr = rows[0]
        col_map: dict[str, int] = {}
        for i, h in enumerate(hdr):
            role = _match_mail_base_col(h, is_main)
            if role and role not in col_map:
                col_map[role] = i
        if "email" not in col_map:
            continue

        def cell(row: list[str], key: str) -> str:
            idx = col_map.get(key)
            return row[idx].strip() if (idx is not None and idx < len(row)) else ""

        out_rows: list[dict] = []
        for idx, row in enumerate(rows[1:], 1):
            email = cell(row, "email")
            if not email:
                continue
            raw_num = cell(row, "num")
            try:
                row_num = int(float(raw_num)) if raw_num else idx
            except ValueError:
                row_num = idx
            if is_main:
                svc_notes = {
                    svc: cell(row, f"svc_{svc}")
                    for svc in MAIL_BASE_SERVICES
                    if cell(row, f"svc_{svc}")
                }
                plan_val = json.dumps(svc_notes, ensure_ascii=False) if svc_notes else ""
                svc_pw = ""
                date_info = ""
            else:
                plan_val = cell(row, "plan")
                svc_pw = cell(row, "service_password")
                date_info = cell(row, "date_info")
            out_rows.append({
                "row_num": row_num,
                "email": email,
                "mail_password": cell(row, "mail_password"),
                "service_password": svc_pw,
                "plan": plan_val,
                "status": cell(row, "status"),
                "date_info": date_info,
                "buyer": cell(row, "buyer"),
                "note": cell(row, "note"),
            })
        parsed[canon] = out_rows
    return parsed


def mail_row_to_entry(row: dict) -> dict | None:
    """Формирует выдаваемый покупателю аккаунт из строки листа ИИ (только если заполнен пароль ИИ и не продан)."""
    email = str(row.get("email") or "").strip()
    svc_pw = str(row.get("service_password") or "").strip()
    if not email or not svc_pw or is_sold_status(str(row.get("status") or "")):
        return None
    extra = []
    mail_pw = str(row.get("mail_password") or "").strip()
    plan = str(row.get("plan") or "").strip()
    date_info = str(row.get("date_info") or "").strip()
    if mail_pw:
        extra.append(("Пароль почты", mail_pw))
    if plan:
        extra.append(("Тариф", plan))
    if date_info:
        extra.append(("Срок", date_info))
    return {"login": email, "password": svc_pw, **({"extra": extra} if extra else {})}


def resolve_sheet_product(sheet: str, catalog: dict, sheet_map: dict[str, str]) -> str | None:
    """Находит товар для листа Claude / Gemini / ChatGPT (привязка → точное совпадение → уникальное вхождение)."""
    prods = catalog.get("products", [])
    by_id = {p["id"]: p["id"] for p in prods}
    mapped = sheet_map.get(sheet)
    if mapped and mapped in by_id:
        return mapped
    sl = sheet.strip().lower()
    if sl in by_id:
        return sl
    for p in prods:
        if p["id"].strip().lower() == sl or p["name"].strip().lower() == sl:
            return p["id"]
    matches = [p["id"] for p in prods if sl in p["id"].lower() or sl in p["name"].lower()]
    return matches[0] if len(matches) == 1 else None


def build_mail_base_ods(
    base_by_sheet: dict[str, list[dict]],
    live_queued_hashes: dict[str, set[str]],
    sheet_map: dict[str, str],
) -> bytes:
    """Собирает валидный 4-листовой .ods (Почты, Claude, Gemini, ChatGPT) с актуальными статусами и продажами."""
    def clean(v: str) -> str:
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(v or ""))

    def effective_svc_status(r: dict) -> str:
        st = (r.get("status") or "").strip()
        if is_sold_status(st):
            return st
        if st:
            return st
        pid = r.get("product_id") or ""
        eh = r.get("entry_hash") or ""
        if pid and eh and eh in live_queued_hashes.get(pid, set()):
            return "в наличии"
        return ""

    svc_index: dict[str, dict[str, dict]] = {}
    for svc in MAIL_BASE_SERVICES:
        svc_index[svc] = {r["email_key"]: r for r in base_by_sheet.get(svc, [])}

    col_defs = [
        ("co_num", "cd_num_0", "0.52in"),
        ("co_email", "cd_txt_0", "2.65in"),
        ("co_pw", "cd_txt_0", "1.65in"),
        ("co_svc_a", "cd_txt_0", "1.55in"),
        ("co_svc_b", "cd_txt_0", "1.45in"),
        ("co_status", "cd_ctr_0", "1.25in"),
        ("co_date", "cd_ctr_0", "1.40in"),
        ("co_buyer", "cd_txt_0", "2.10in"),
        ("co_note", "cd_txt_0", "2.30in"),
    ]

    def cell_style(name: str, bg: str, fg: str = "#0f172a", align: str = "start", bold: bool = False, border: str = "#cbd5e1") -> str:
        wt = "bold" if bold else "normal"
        return (
            f'<style:style style:name="{name}" style:family="table-cell" style:parent-style-name="Default">'
            f'<style:table-cell-properties fo:background-color="{bg}" style:text-align-source="fix" '
            f'fo:wrap-option="no-wrap" fo:border="0.74pt solid {border}" style:vertical-align="middle"/>'
            f'<style:paragraph-properties fo:text-align="{align}" fo:margin-left="0.04in" fo:margin-right="0.04in"/>'
            f'<style:text-properties fo:color="{fg}" style:font-name="Cambria" style:font-size="10.5pt" '
            f'fo:font-weight="{wt}" style:font-size-asian="10.5pt" style:font-weight-asian="{wt}" '
            f'style:font-size-complex="10.5pt" style:font-weight-complex="{wt}"/>'
            f'</style:style>'
        )

    auto_styles = [
        "".join(
            f'<style:style style:name="{cs}" style:family="table-column">'
            f'<style:table-column-properties fo:break-before="auto" style:column-width="{w}"/></style:style>'
            for cs, _, w in col_defs
        ),
        '<style:style style:name="ro_hdr" style:family="table-row">'
        '<style:table-row-properties style:row-height="0.30in" fo:break-before="auto" style:use-optimal-row-height="false"/></style:style>',
        '<style:style style:name="ro_dat" style:family="table-row">'
        '<style:table-row-properties style:row-height="0.22in" fo:break-before="auto" style:use-optimal-row-height="false"/></style:style>',
        '<style:style style:name="ta_main" style:family="table" style:master-page-name="Default">'
        '<style:table-properties table:display="true" style:writing-mode="lr-tb" table:tab-color="#94a3b8"/></style:style>',
        '<style:style style:name="ta_claude" style:family="table" style:master-page-name="Default">'
        '<style:table-properties table:display="true" style:writing-mode="lr-tb" table:tab-color="#d97757"/></style:style>',
        '<style:style style:name="ta_gemini" style:family="table" style:master-page-name="Default">'
        '<style:table-properties table:display="true" style:writing-mode="lr-tb" table:tab-color="#3b82f6"/></style:style>',
        '<style:style style:name="ta_chatgpt" style:family="table" style:master-page-name="Default">'
        '<style:table-properties table:display="true" style:writing-mode="lr-tb" table:tab-color="#10a37f"/></style:style>',
        cell_style("ch_base", "#e2e8f0", "#0f172a", "center", True, "#94a3b8"),
        cell_style("ch_base_l", "#e2e8f0", "#0f172a", "start", True, "#94a3b8"),
        cell_style("ch_claude", "#fde8d8", "#7c2d12", "center", True, "#d97757"),
        cell_style("ch_claude_l", "#fde8d8", "#7c2d12", "start", True, "#d97757"),
        cell_style("ch_gemini", "#dbeafe", "#1e3a8a", "center", True, "#3b82f6"),
        cell_style("ch_gemini_l", "#dbeafe", "#1e3a8a", "start", True, "#3b82f6"),
        cell_style("ch_chatgpt", "#d1fae5", "#065f46", "center", True, "#10a37f"),
        cell_style("ch_chatgpt_l", "#d1fae5", "#065f46", "start", True, "#10a37f"),
        cell_style("cd_num_0", "#ffffff", "#334155", "center"),
        cell_style("cd_num_1", "#f8fafc", "#334155", "center"),
        cell_style("cd_txt_0", "#ffffff", "#0f172a", "start"),
        cell_style("cd_txt_1", "#f8fafc", "#0f172a", "start"),
        cell_style("cd_ctr_0", "#ffffff", "#0f172a", "center"),
        cell_style("cd_ctr_1", "#f8fafc", "#0f172a", "center"),
        cell_style("cd_sold", "#fee2e2", "#991b1b", "center", True, "#fca5a5"),
        cell_style("cd_paused", "#fef3c7", "#92400e", "center", True, "#fcd34d"),
        cell_style("cd_avail", "#dcfce7", "#166534", "center", True, "#86efac"),
    ]

    def text_cell(val: str, st: str) -> str:
        v = clean(val)
        if not v:
            return f'<table:table-cell table:style-name="{st}"/>'
        return (
            f'<table:table-cell table:style-name="{st}" office:value-type="string" calcext:value-type="string">'
            f'<text:p>{xml_escape(v)}</text:p></table:table-cell>'
        )

    def status_style(val: str, base_ctr: str) -> str:
        if is_real_sold_status(val):
            return "cd_sold"
        if is_sold_status(val):
            return "cd_paused"
        if val.strip().lower() == "в наличии":
            return "cd_avail"
        return base_ctr

    def build_table(name: str, tstyle: str, headers: list[str], hstyles: list[str], rows_spec: list[tuple[int, list[tuple[str, str]]]]) -> str:
        parts = [f'<table:table table:name={quoteattr(name)} table:style-name="{tstyle}">']
        for cs, ds, _ in col_defs:
            parts.append(f'<table:table-column table:style-name="{cs}" table:default-cell-style-name="{ds}"/>')
        parts.append('<table:table-row table:style-name="ro_hdr">')
        for h, hs in zip(headers, hstyles):
            parts.append(text_cell(h, hs))
        parts.append('</table:table-row>')
        for num, cells in rows_spec:
            parts.append('<table:table-row table:style-name="ro_dat">')
            z = (num - 1) % 2 if num > 0 else 0
            parts.append(
                f'<table:table-cell table:style-name="cd_num_{z}" office:value-type="float" office:value="{num}" calcext:value-type="float">'
                f'<text:p>{num}</text:p></table:table-cell>'
            )
            for val, st in cells:
                parts.append(text_cell(val, st))
            parts.append('</table:table-row>')
        parts.append('</table:table>')
        return "".join(parts)

    sheet_specs = []
    db_ranges = []
    total_non_empty = 0

    # Overview sheet Почты
    main_rows = base_by_sheet.get(MAIL_BASE_MAIN, [])
    main_spec = []
    for idx, r in enumerate(main_rows, 1):
        z = (idx - 1) % 2
        num = r["row_num"] or idx
        manual_svc = {}
        if r.get("plan"):
            try:
                loaded = json.loads(r["plan"])
                if isinstance(loaded, dict):
                    manual_svc = loaded
            except ValueError:
                pass
        svc_vals = []
        sold_summaries = []
        any_sold = False
        for svc in MAIL_BASE_SERVICES:
            srow = svc_index[svc].get(r["email_key"])
            sv = effective_svc_status(srow) if srow else ""
            if not sv:
                sv = str(manual_svc.get(svc) or "")
            svc_vals.append(sv)
            if srow and is_real_sold_status(srow.get("status", "")):
                any_sold = True
                if srow.get("buyer"):
                    sold_summaries.append(f"{svc}: {srow['buyer']}")
        st_val = (r.get("status") or "").strip() or ("продано" if any_sold else "")
        buyer_val = (r.get("buyer") or "").strip() or "; ".join(sold_summaries)
        cells = [
            (r["email"], f"cd_txt_{z}"),
            (r["mail_password"], f"cd_txt_{z}"),
            (svc_vals[0], status_style(svc_vals[0], f"cd_ctr_{z}")),
            (svc_vals[1], status_style(svc_vals[1], f"cd_ctr_{z}")),
            (svc_vals[2], status_style(svc_vals[2], f"cd_ctr_{z}")),
            (st_val, status_style(st_val, f"cd_ctr_{z}")),
            (buyer_val, f"cd_txt_{z}"),
            (r["note"], f"cd_txt_{z}"),
        ]
        total_non_empty += 1 + sum(1 for v, _ in cells if v)
        main_spec.append((num, cells))
    total_non_empty += 9
    sheet_specs.append(build_table(
        MAIL_BASE_MAIN, "ta_main",
        ["№", "Почта", "Пароль почты", "Claude", "Gemini", "ChatGPT", "Статус", "Покупатель / дата", "Заметка"],
        ["ch_base", "ch_base_l", "ch_base_l", "ch_claude", "ch_gemini", "ch_chatgpt", "ch_base", "ch_base_l", "ch_base_l"],
        main_spec,
    ))
    db_ranges.append(
        f'<table:database-range table:name="__Anonymous_Sheet_DB__0" '
        f'table:target-range-address="{MAIL_BASE_MAIN}.A1:{MAIL_BASE_MAIN}.I{max(1, len(main_spec) + 1)}" '
        f'table:display-filter-buttons="true"/>'
    )

    svc_styles = {
        "Claude": ("ta_claude", "ch_claude", "ch_claude_l"),
        "Gemini": ("ta_gemini", "ch_gemini", "ch_gemini_l"),
        "ChatGPT": ("ta_chatgpt", "ch_chatgpt", "ch_chatgpt_l"),
    }
    for sidx, svc in enumerate(MAIL_BASE_SERVICES, 1):
        ts, hc, hl = svc_styles[svc]
        srows = base_by_sheet.get(svc, [])
        spec = []
        for idx, r in enumerate(srows, 1):
            z = (idx - 1) % 2
            num = r["row_num"] or idx
            st_val = effective_svc_status(r)
            cells = [
                (r["email"], f"cd_txt_{z}"),
                (r["mail_password"], f"cd_txt_{z}"),
                (r["service_password"], f"cd_txt_{z}"),
                (r["plan"], f"cd_ctr_{z}"),
                (st_val, status_style(st_val, f"cd_ctr_{z}")),
                (r["date_info"], f"cd_ctr_{z}"),
                (r["buyer"], f"cd_txt_{z}"),
                (r["note"], f"cd_txt_{z}"),
            ]
            total_non_empty += 1 + sum(1 for v, _ in cells if v)
            spec.append((num, cells))
        total_non_empty += 9
        sheet_specs.append(build_table(
            svc, ts,
            ["№", "Почта", "Пароль почты", f"Пароль {svc}", "Подписка / тариф", "Статус", "Дата / срок", "Покупатель", "Заметка"],
            [hc, hl, hl, hl, hc, hc, hc, hl, hl],
            spec,
        ))
        db_ranges.append(
            f'<table:database-range table:name="__Anonymous_Sheet_DB__{sidx}" '
            f'table:target-range-address="{svc}.A1:{svc}.I{max(1, len(spec) + 1)}" '
            f'table:display-filter-buttons="true"/>'
        )

    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0" '
        'xmlns:calcext="urn:org:documentfoundation:names:experimental:calc:xmlns:calcext:1.0" '
        'office:version="1.3">'
        '<office:scripts/>'
        '<office:font-face-decls>'
        '<style:font-face style:name="Cambria" style:font-family-generic="roman" style:font-pitch="variable"/>'
        '</office:font-face-decls>'
        f'<office:automatic-styles>{"".join(auto_styles)}</office:automatic-styles>'
        '<office:body><office:spreadsheet>'
        f'{"".join(sheet_specs)}'
        '<table:named-expressions/>'
        f'<table:database-ranges>{"".join(db_ranges)}</table:database-ranges>'
        '</office:spreadsheet></office:body></office:document-content>'
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-styles '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" '
        'xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0" '
        'office:version="1.3">'
        '<office:font-face-decls>'
        '<style:font-face style:name="Cambria" style:font-family-generic="roman" style:font-pitch="variable"/>'
        '</office:font-face-decls>'
        '<office:styles>'
        '<style:default-style style:family="table-cell">'
        '<style:text-properties style:font-name="Cambria" style:font-size="10.5pt" fo:color="#0f172a"/>'
        '</style:default-style>'
        '<style:style style:name="Default" style:family="table-cell"/>'
        '</office:styles>'
        '<office:automatic-styles>'
        '<style:page-layout style:name="pm1">'
        '<style:page-layout-properties style:writing-mode="lr-tb" fo:margin-top="0.4in" fo:margin-bottom="0.4in" fo:margin-left="0.4in" fo:margin-right="0.4in"/>'
        '</style:page-layout>'
        '</office:automatic-styles>'
        '<office:master-styles>'
        '<style:master-page style:name="Default" style:page-layout-name="pm1"/>'
        '</office:master-styles>'
        '</office:document-styles>'
    )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    meta_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-meta '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:meta="urn:oasis:names:tc:opendocument:xmlns:meta:1.0" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'office:version="1.3">'
        '<office:meta>'
        '<meta:generator>shopbot</meta:generator>'
        f'<dc:date>{now_iso}</dc:date>'
        f'<meta:document-statistic meta:table-count="4" meta:cell-count="{total_non_empty}" meta:object-count="0"/>'
        '</office:meta></office:document-meta>'
    )

    manifest_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.3">'
        '<manifest:file-entry manifest:full-path="/" manifest:version="1.3" manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>'
        '<manifest:file-entry manifest:full-path="styles.xml" manifest:media-type="text/xml"/>'
        '<manifest:file-entry manifest:full-path="meta.xml" manifest:media-type="text/xml"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        '</manifest:manifest>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", b"application/vnd.oasis.opendocument.spreadsheet", compress_type=zipfile.ZIP_STORED)
        zf.writestr("styles.xml", styles_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("meta.xml", meta_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("content.xml", content_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("META-INF/manifest.xml", manifest_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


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
        ref_rows.append([
            p["id"], p["name"], p["category"],
            f"{p['price']} {catalog.get('currency', PAY_SIGN)}",
            str(st) if st is not None else "без лимита",
        ])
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
    """Читает загруженную таблицу (.ods, .xlsx, .csv, .tsv, .txt) и раскладывает аккаунты по товарам."""
    ext = Path(filename or "").suffix.lower()
    if ext == ".xls":
        raise ValueError("Старый формат .xls не поддерживается — пересохраните таблицу как .ods, .xlsx или .csv.")
    if ext in (".xlsx", ".ods"):
        sheets = parse_ods_sheets(raw) if ext == ".ods" else parse_xlsx_sheets(raw)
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


def build_delivery_parts(order: dict, pop_items_fn) -> tuple[list[dict], list[str]]:
    """Собирает сообщения выдачи по заказу, забирая уникальные аккаунты через pop_items_fn в транзакции SQLite."""
    parts, manual = [], []
    for item in order.get("items", []):
        cfg, got = pop_items_fn(item["id"], int(item["qty"]))
        if not (cfg.get("text") or cfg.get("files") or cfg.get("keys_enabled")):
            manual.append(item["name"])
            continue
        head = f"📦 <b>{html.escape(item['name'])}</b>"
        intro = [html.escape(cfg["text"])] if cfg.get("text") else []
        blocks: list[tuple[str, list[dict]]] = []
        if cfg.get("keys_enabled"):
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
            if len(got) < int(item["qty"]):
                manual.append(f"{item['name']}: не хватило позиций ({int(item['qty']) - len(got)})")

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
