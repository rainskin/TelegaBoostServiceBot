from aiogram import F, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from core.db import users
from core.localisation.texts import messages
from core.storage import storage
from loader import dp, bot
from utils import states
from utils.currencies import usd
from utils.keyboards import payment_methods
from utils.methods import delete_messages


@dp.callback_query(F.data.startswith('confirm_recharge:'), states.BalanceRecharge.choosing_amount)
async def _(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    key = StorageKey(bot.id, user_id, user_id)
    data = await storage.get_data(key)
    if (query.message.chat.id != user_id or not data.get('quote_token')
            or query.data.removeprefix('confirm_recharge:') != data['quote_token']):
        await query.answer(messages.action_is_not_available[lang], show_alert=True)
        return
    msgs_to_delete = data.get('msgs_to_delete', [])
    text = messages.available_payment_methods[lang].format()

    kb = payment_methods.kb(lang, from_card=True, from_telegram_stars=True).as_markup()
    payment_message = await query.message.answer(text, reply_markup=kb)
    await storage.set_data(key, **usd.quote_fields(data), quote_token=data['quote_token'],
                           payment_purpose='balance_recharge', payment_message_id=payment_message.message_id)
    await state.set_state(states.Payment.choosing_method)
    await query.answer()
    await query.message.delete()
    await delete_messages(user_id, msgs_to_delete)


