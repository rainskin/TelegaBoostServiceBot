from aiogram import F, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.db import users
from core.localisation.texts import messages
from core.storage import storage
from loader import bot, dp
from utils.currencies import usd
from utils.navigation import return_to_menu


@dp.callback_query(F.data == 'change_currency')
async def choose_currency(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    await state.clear()
    await storage.delete_data(StorageKey(bot.id, query.message.chat.id, user_id))
    current = await users.get_user_currency(user_id)
    builder = InlineKeyboardBuilder()
    for currency in ('RUB', 'USD'):
        builder.button(text=f'{"✓ " if currency == current else ""}{currency}',
                       callback_data=f'select_currency:{currency}')
    await query.message.answer(messages.choose_currency[lang], reply_markup=builder.adjust(2).as_markup())
    await query.answer()
    await query.message.delete()


@dp.callback_query(F.data.startswith('select_currency:'))
async def select_currency(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    currency = query.data.removeprefix('select_currency:')
    if currency not in ('RUB', 'USD'):
        await query.answer()
        return
    if currency == 'USD':
        try:
            await usd.to_rub_rate()
        except usd.RateUnavailable:
            await query.answer(messages.currency_rate_unavailable[lang], show_alert=True)
            return
    await state.clear()
    await storage.delete_data(StorageKey(bot.id, query.message.chat.id, user_id))
    await users.switch_currency(user_id, currency)
    await query.answer(messages.currency_changed[lang])
    await query.message.delete()
    await return_to_menu(user_id, state)
