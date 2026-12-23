import csv
import hashlib
import html
import io
import logging
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from aiogram import Bot

from shop.storage import (
    ORDER_TTL,
    PAY_SIGN,
    RESERVE_TTL,
    active_reserved_counts,
    all_raw_stocks,
    insert_delivery_items,
    set_order_reserved_until,
    stock_count,
)

MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_XLSX_UNZIP = 20 * 1024 * 1024
MAX_RESERVE_WINDOW = 60 * 60   # мягкий резерв нельзя бесконечно продлевать дальше 1 ч от создания заказа
ACCOUNT_DELIMS = ("\t", ";", "|", ":")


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


def ensure_order_reserve(order: dict) -> str | None:
    """Проверяет остаток перед выставлением счёта и продлевает мягкий резерв (не дольше 1 ч от создания)."""
    asked: dict[str, int] = {}
    names: dict[str, str] = {}
    for item in order.get("items", []):
        pid = item["id"]
        asked[pid] = asked.get(pid, 0) + int(item["qty"])
        names[pid] = item["name"]
    reserved = active_reserved_counts(exclude_order_id=order["id"])
    for pid, need in asked.items():
        total_keys = stock_of(pid)
        if total_keys is not None and need > max(0, total_keys - reserved.get(pid, 0)):
            return names[pid]
    now = time.time()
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
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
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
                    ref = c_el.attrib.get("r", "")
                    col_idx = _col_index_from_ref(ref) if ref else next_idx
                    next_idx = col_idx + 1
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
                    row_vals[col_idx] = val.strip()
                if row_vals:
                    max_col = max(row_vals)
                    arr = [row_vals.get(i, "") for i in range(max_col + 1)]
                    while arr and not arr[-1]:
                        arr.pop()
                    if any(arr):
                        rows.append(arr)
            if rows:
                result.append((sname, rows))
        return result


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
    """Читает загруженную таблицу (.xlsx, .csv, .tsv, .txt) и раскладывает аккаунты по товарам."""
    ext = Path(filename or "").suffix.lower()
    if ext == ".xls":
        raise ValueError("Старый формат .xls не поддерживается — пересохраните таблицу в Excel как .xlsx или .csv.")
    if ext == ".xlsx":
        sheets = parse_xlsx_sheets(raw)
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
