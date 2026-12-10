"""Private Telegram admin menu; GitHub is the catalog source of truth."""
import asyncio
import base64
import html
import io
import json
import logging
import os
import uuid
from pathlib import Path

import aiohttp
from aiogram import F, Bot
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup,
)
from config import ADMIN_ID

TOKEN = os.getenv("GITHUB_TOKEN", "")
REPO = "gytfel/shop-"
BRANCH = "main"
API = f"https://api.github.com/repos/{REPO}/contents"
CATALOG = Path(__file__).with_name("products.json")
LOCK = asyncio.Lock()
FIELDS = {
    "name": ("Название", 100),
    "description": ("Описание", 500),
    "price": ("Цена целым числом в рублях", 12),
    "category": ("Категория", 60),
    "image": ("Фото", 0),
}
ADD_FIELDS = ["name", "description", "price", "category", "image"]


class CatalogError(Exception):
    pass


class AdminFlow(StatesGroup):
    select = State()
    field = State()
    value = State()
    confirm = State()


async def github(method, path, payload=None):
    if not TOKEN:
        raise CatalogError("Не задан GITHUB_TOKEN на сервере.")
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        async with aiohttp.ClientSession(
            headers=headers, timeout=aiohttp.ClientTimeout(total=20)
        ) as session:
            async with session.request(
                method, f"{API}/{path}", json=payload,
                params={"ref": BRANCH} if method == "GET" else None,
            ) as response:
                if response.status not in (200, 201):
                    raise CatalogError(f"GitHub HTTP {response.status}. Проверьте токен и права Contents.")
                return await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise CatalogError("Не удалось связаться с GitHub.") from exc


async def remote_catalog():
    obj = await github("GET", "products.json")
    try:
        data = json.loads(base64.b64decode(obj["content"]).decode("utf-8"))
        if not isinstance(data["products"], list):
            raise ValueError()
        return data, obj["sha"]
    except (KeyError, ValueError, TypeError) as exc:
        raise CatalogError("Некорректный каталог в GitHub.") from exc


async def load_live_catalog():
    if TOKEN:
        data, _ = await remote_catalog()
        return data
    return json.loads(CATALOG.read_text(encoding="utf-8"))


async def put_file(path, content, message, sha=None):
    payload = {
        "message": message, "branch": BRANCH,
        "content": base64.b64encode(content).decode("ascii"),
    }
    if sha:
        payload["sha"] = sha
    await github("PUT", path, payload)


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])


def menu():
    return keyboard([
        [("➕ Добавить товар", "adm:add"), ("📦 Все товары", "adm:list")],
        [("✏️ Изменить", "adm:edit"), ("🗑 Удалить", "adm:delete")],
        [("✖️ Закрыть", "adm:cancel")],
    ])


def cancel_keyboard():
    return keyboard([[("Отмена", "adm:cancel")]])


def prompt(field):
    if field == "image":
        return "Отправьте фотографию обычным фото или '-' для отсутствия фото."
    return f"Введите: {FIELDS[field][0]}."


async def show_menu(message, state):
    await state.clear()
    if not TOKEN:
        await message.answer("Админ-панель установлена. Добавьте GITHUB_TOKEN в /etc/shopbot.env и перезапустите бота.")
        return
    await message.answer("🛠 <b>Управление магазином</b>", reply_markup=menu())


async def list_products(message, data):
    rows = []
    for p in data["products"]:
        rows.append(f"<code>{html.escape(str(p['id']))}</code> — {html.escape(str(p['name']))} · {html.escape(str(p['price']))} ₽")
    if not rows:
        await message.answer("Каталог пуст.")
        return
    chunk = ""
    for row in rows:
        if len(chunk) + len(row) > 3000:
            await message.answer(chunk)
            chunk = ""
        chunk += row + "\n"
    if chunk:
        await message.answer(chunk)


async def save_change(state, value=None):
    info = await state.get_data()
    async with LOCK:
        data, sha = await remote_catalog()
        products = data["products"]
        mode = info["mode"]
        if mode == "add":
            product = dict(info["draft"])
            product["id"] = uuid.uuid4().hex[:12]
            product["emoji"] = "📦"
            products.append(product)
        else:
            product = next((p for p in products if p["id"] == info["original"]["id"]), None)
            if product is None or product != info["original"]:
                raise CatalogError("Товар изменился. Откройте /admin и попробуйте ещё раз.")
            if mode == "delete":
                products.remove(product)
            else:
                product[info["field"]] = value

        encoded = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(encoded) > 900_000:
            raise CatalogError("Каталог слишком большой.")
        await put_file("products.json", encoded, f"Admin: {mode} product", sha)


async def read_value(message: Message, bot: Bot, field):
    if field == "image":
        if message.text and message.text.strip() == "-":
            return ""
        if not message.photo:
            raise ValueError("Отправьте фото или '-'.")
        photo = message.photo[-1]
        if photo.file_size and photo.file_size > 5_000_000:
            raise ValueError("Фото слишком большое (до 5 МБ).")
        stream = io.BytesIO()
        await bot.download(photo, destination=stream)
        content = stream.getvalue()
        if len(content) > 5_000_000 or not content.startswith(b"\xff\xd8"):
            raise ValueError("Отправьте JPEG обычным фото в Telegram, до 5 МБ.")
        path = f"images/{uuid.uuid4().hex}.jpg"
        await put_file(path, content, "Admin: upload product photo")
        return path
    value = (message.text or "").strip()
    if not value or len(value) > FIELDS[field][1]:
        raise ValueError(f"Введите текст до {FIELDS[field][1]} символов.")
    if field == "price":
        if not value.isascii() or not value.isdecimal() or not 0 <= int(value) <= 1_000_000_000:
            raise ValueError("Цена — целое число от 0 до 1000000000.")
        return int(value)
    if field == "category" and value == "Все":
        raise ValueError("Название «Все» зарезервировано. Выберите другое.")
    return value


def register_admin(dp):
    owner = (F.from_user.id == ADMIN_ID) & (F.from_user.id > 0)
    private = F.chat.type == "private"

    @dp.message(Command("admin"), owner, private)
    async def admin(message: Message, state: FSMContext):
        await show_menu(message, state)

    @dp.message(Command("cancel"), owner, private)
    async def cancel(message: Message, state: FSMContext):
        await show_menu(message, state)

    @dp.callback_query(F.data.startswith("adm:"), owner, F.message.chat.type == "private")
    async def action(query: CallbackQuery, state: FSMContext):
        await query.answer()
        message = query.message
        cmd = query.data.split(":", 1)[1]
        try:
            if cmd == "cancel":
                await state.clear()
                await message.answer("Действие отменено. /admin — открыть панель.")
                return
            if cmd in ("list", "edit", "delete", "add"):
                await state.clear()
                if cmd == "add":
                    await state.update_data(mode="add", draft={}, field="name")
                    await state.set_state(AdminFlow.value)
                    await message.answer(prompt("name"), reply_markup=cancel_keyboard())
                    return
                data, _ = await remote_catalog()
                await list_products(message, data)
                if cmd == "list" or not data["products"]:
                    await message.answer("Выберите действие:", reply_markup=menu())
                    return
                await state.update_data(mode=cmd)
                await state.set_state(AdminFlow.select)
                await message.answer("Введите ID товара из списка.", reply_markup=cancel_keyboard())
            elif cmd.startswith("field:") and await state.get_state() == AdminFlow.field.state:
                field = cmd.split(":", 1)[1]
                if field not in FIELDS:
                    return
                await state.update_data(field=field)
                await state.set_state(AdminFlow.value)
                await message.answer(prompt(field), reply_markup=cancel_keyboard())
            elif cmd == "yes" and await state.get_state() == AdminFlow.confirm.state:
                await save_change(state)
                await state.clear()
                await message.answer("✅ Товар удалён из каталога. GitHub Pages обновится после публикации.", reply_markup=menu())
            else:
                await message.answer("Эта кнопка устарела. Откройте /admin.")
        except CatalogError as exc:
            await state.clear()
            await message.answer(html.escape(str(exc)), reply_markup=menu())

    @dp.message(AdminFlow.select, owner, private)
    async def select(message: Message, state: FSMContext):
        try:
            data, _ = await remote_catalog()
            product = next((p for p in data["products"] if p["id"] == (message.text or "").strip()), None)
            if product is None:
                await message.answer("Товар не найден. Введите ID из списка.")
                return
            await state.update_data(original=product)
            info = await state.get_data()
            if info["mode"] == "delete":
                await state.set_state(AdminFlow.confirm)
                await message.answer(
                    f"Удалить «{html.escape(product['name'])}»?",
                    reply_markup=keyboard([[("Да, удалить", "adm:yes"), ("Отмена", "adm:cancel")]]),
                )
            else:
                await state.set_state(AdminFlow.field)
                await message.answer("Что изменить?", reply_markup=keyboard(
                    [[(label, f"adm:field:{key}")] for key, (label, _) in FIELDS.items()]
                    + [[("Отмена", "adm:cancel")]]
                ))
        except CatalogError as exc:
            await state.clear()
            await message.answer(html.escape(str(exc)), reply_markup=menu())

    @dp.message(AdminFlow.value, owner, private)
    async def value_handler(message: Message, state: FSMContext, bot: Bot):
        info = await state.get_data()
        field = info["field"]
        try:
            value = await read_value(message, bot, field)
            if info["mode"] == "add":
                draft = dict(info["draft"])
                draft[field] = value
                index = ADD_FIELDS.index(field)
                await state.update_data(draft=draft)
                if index + 1 < len(ADD_FIELDS):
                    next_field = ADD_FIELDS[index + 1]
                    await state.update_data(field=next_field)
                    await message.answer(prompt(next_field), reply_markup=cancel_keyboard())
                    return
                await save_change(state)
            else:
                await save_change(state, value)
            await state.clear()
            await message.answer("✅ Изменения сохранены в GitHub. В Mini App они появятся после публикации Pages.", reply_markup=menu())
        except ValueError as exc:
            await message.answer(html.escape(str(exc)))
        except CatalogError as exc:
            await state.clear()
            await message.answer(html.escape(str(exc)), reply_markup=menu())
        except Exception:
            logging.exception("Admin operation failed")
            await state.clear()
            await message.answer("Не удалось завершить операцию. Проверьте каталог через /admin.", reply_markup=menu())

    @dp.message(AdminFlow.field, owner, private)
    @dp.message(AdminFlow.confirm, owner, private)
    async def waiting(message: Message):
        await message.answer("Выберите кнопку выше или отправьте /cancel.")
