from aiogram import Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

router = Router()


@router.message(Command("id"))
async def show_id(message: Message) -> None:
    await message.answer(f"Ваш ID: <code>{message.from_user.id}</code>")


@router.message(Command("paysupport"))
async def paysupport(message: Message) -> None:
    await message.answer("Вопросы по оплате: опишите проблему командой /support, мы ответим и при необходимости вернём деньги.")


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")
