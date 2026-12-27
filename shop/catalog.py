import base64
import copy
import html
import json
import logging
import time

from config import GITHUB_BRANCH, GITHUB_REPO, GITHUB_TOKEN
from shop.accounts import available_stock
from shop.state import CATALOG_FILE, get_http_session

CATALOG_TTL = 60.0
MAX_ORDER_POSITIONS = 25
MAX_RAW_ORDER_ITEMS = 100
MAX_ITEM_QTY = 99
CATALOG_CACHE: dict = {"data": None, "sha": None, "etag": None, "ts": 0.0}


class OutOfStock(Exception):
    pass


async def gh(method: str, path: str, **kwargs) -> dict:
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    session = get_http_session()
    async with session.request(method, url, headers=headers, **kwargs) as resp:
        data = await resp.json(content_type=None)
        if resp.status >= 300:
            msg = data.get("message", f"GitHub вернул {resp.status}") if isinstance(data, dict) else f"GitHub вернул {resp.status}"
            raise RuntimeError(msg)
        return data if isinstance(data, dict) else {}


async def gh_get_conditional(path: str, *, etag: str | None = None, **kwargs) -> tuple[dict | None, str | None]:
    """GET-запрос к GitHub Contents API с поддержкой ETag (If-None-Match -> 304 Not Modified без траты лимита)."""
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    if etag:
        headers["If-None-Match"] = etag
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    session = get_http_session()
    async with session.request("GET", url, headers=headers, **kwargs) as resp:
        if resp.status == 304:
            return None, etag
        data = await resp.json(content_type=None)
        if resp.status >= 300:
            msg = data.get("message", f"GitHub вернул {resp.status}") if isinstance(data, dict) else f"GitHub вернул {resp.status}"
            raise RuntimeError(msg)
        new_etag = resp.headers.get("ETag") or resp.headers.get("etag") or etag
        return (data if isinstance(data, dict) else {}), new_etag


async def read_catalog(force: bool = False) -> tuple[dict, str | None]:
    """Каталог и sha файла. Кэшируется на 60 с; при обращении к GitHub использует ETag (304 Not Modified)."""
    if not force and CATALOG_CACHE["data"] is not None and time.time() - CATALOG_CACHE["ts"] < CATALOG_TTL:
        return copy.deepcopy(CATALOG_CACHE["data"]), CATALOG_CACHE["sha"]
    if GITHUB_TOKEN:
        try:
            cur_etag = CATALOG_CACHE.get("etag") if CATALOG_CACHE.get("data") is not None else None
            data, new_etag = await gh_get_conditional("products.json", etag=cur_etag, params={"ref": GITHUB_BRANCH})
            if data is None and CATALOG_CACHE["data"] is not None:
                CATALOG_CACHE["ts"] = time.time()
                return copy.deepcopy(CATALOG_CACHE["data"]), CATALOG_CACHE["sha"]
            if data is not None:
                parsed = json.loads(base64.b64decode(data["content"]))
                CATALOG_CACHE.update({
                    "data": copy.deepcopy(parsed),
                    "sha": data["sha"],
                    "etag": new_etag,
                    "ts": time.time(),
                })
                return parsed, data["sha"]
        except Exception:
            logging.exception("Не удалось прочитать products.json с GitHub")
    parsed = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    if not GITHUB_TOKEN:
        CATALOG_CACHE.update({"data": copy.deepcopy(parsed), "sha": None, "etag": None, "ts": time.time()})
    return parsed, None


async def put_file(path: str, content: bytes, message: str, sha: str | None = None) -> dict:
    body = {"message": message, "content": base64.b64encode(content).decode(), "branch": GITHUB_BRANCH}
    if sha:
        body["sha"] = sha
    return await gh("PUT", path, json=body)


async def delete_file(path: str, message: str) -> None:
    if not GITHUB_TOKEN or not path:
        return
    try:
        info = await gh("GET", path, params={"ref": GITHUB_BRANCH})
    except RuntimeError:
        return
    sha = info.get("sha")
    if sha:
        await gh("DELETE", path, json={"message": message, "sha": sha, "branch": GITHUB_BRANCH})


async def save_catalog(catalog: dict, sha: str | None, message: str) -> None:
    if not sha:
        raise RuntimeError("нет доступа к GitHub, проверьте GITHUB_TOKEN и GITHUB_REPO")
    text = json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
    resp = await put_file("products.json", text.encode(), message, sha)
    new_sha = (resp.get("content") or {}).get("sha") or sha
    CATALOG_CACHE.update({"data": copy.deepcopy(catalog), "sha": new_sha, "etag": None, "ts": time.time()})
    try:
        CATALOG_FILE.write_text(text, encoding="utf-8")
    except Exception:
        pass


def build_order(data: dict, catalog: dict) -> tuple[str, int, list]:
    """Проверяет заказ и собирает текст. Цены берутся только из каталога."""
    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("пустой заказ")
    if len(raw_items) > MAX_RAW_ORDER_ITEMS:
        raise ValueError("слишком много позиций в заказе")

    products = {p["id"]: p for p in catalog["products"]}
    currency = catalog["currency"]
    merged: dict[str, int] = {}

    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("некорректная позиция")
        pid = item["id"]
        if pid not in products:
            raise KeyError(pid)
        raw_qty = item["qty"]
        if isinstance(raw_qty, bool) or (
            not isinstance(raw_qty, int) and not (isinstance(raw_qty, str) and raw_qty.isascii() and raw_qty.isdigit())
        ):
            raise ValueError("недопустимое количество")
        qty = int(raw_qty)
        if not 1 <= qty <= MAX_ITEM_QTY:
            raise ValueError("недопустимое количество")
        total_qty = merged.get(pid, 0) + qty
        if total_qty > MAX_ITEM_QTY:
            raise ValueError("недопустимое количество")
        merged[pid] = total_qty
        if len(merged) > MAX_ORDER_POSITIONS:
            raise ValueError("слишком много разных товаров")

    lines, total, items = [], 0, []
    for pid, qty in merged.items():
        product = products[pid]
        stock = available_stock(pid)
        if stock is not None and qty > stock:
            raise OutOfStock(product["name"])
        cost = product["price"] * qty
        total += cost
        items.append({
            "id": pid,
            "name": product["name"],
            "qty": qty,
            "cost": cost,
            "stars": int(product.get("stars") or 0) * qty,
        })
        lines.append(f"• {html.escape(product['name'])} × {qty} = {cost} {currency}")

    text = "\n".join(lines + [f"\n<b>Итого: {total} {currency}</b>"])
    return text, total, items
