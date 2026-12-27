import html

from aiogram import Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from shop.storage import support_contact

router = Router()


@router.message(Command("id"))
async def show_id(message: Message) -> None:
    await message.answer(f"Ваш ID: <code>{message.from_user.id}</code>")


@router.message(Command("paysupport"))
async def paysupport(message: Message) -> None:
    sup_label, sup_url = support_contact()
    if sup_url:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💬 Написать в поддержку", url=sup_url),
        ]])
        await message.answer(
            f"Вопросы по оплате? Напишите в поддержку <b>{html.escape(sup_label)}</b> — мы поможем и при необходимости вернём деньги.",
            reply_markup=kb,
        )
        return
    await message.answer("Вопросы по оплате: опишите проблему командой /support, мы ответим и при необходимости вернём деньги.")


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")
