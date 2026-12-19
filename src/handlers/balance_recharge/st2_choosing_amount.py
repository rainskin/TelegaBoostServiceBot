from aiogram import types, F
from aiogram.enums import ContentType
from aiogram.fsm.storage.base import StorageKey

from uuid import uuid4

from aiogram.utils.keyboard import InlineKeyboardBuilder
from utils.currencies import usd
from core.db import users, admin
from core.localisation.texts import messages
from core.storage import storage
from loader import dp, bot
from utils import states
from core.localisation.texts import buttons


@dp.message(F.content_type == ContentType.TEXT, states.BalanceRecharge.choosing_amount)
async def _(msg: types.Message):
    if msg.from_user is None:
        return
    user_id = msg.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    chat_id = msg.chat.id
    key = StorageKey(bot.id, chat_id, user_id)
    text = msg.text
    data = await storage.get_data(key)
    msgs_to_delete = data.get('msgs_to_delete', [])

    try:
        value = usd.money(text)
        if value <= 0:
            raise ValueError('Invalid amount')
    except ValueError as e:
        msg_wrong_amount = await msg.answer(messages.balance_recharge_wrong_amount[lang])
        msgs_to_delete += [msg.message_id, msg_wrong_amount.message_id]
        await storage.update_data(key, msgs_to_delete=msgs_to_delete)
        return

    currency = data.get('currency', 'RUB')
    minimal_recharge_amount = usd.decimal_amount(data.get('minimal_recharge_amount', 0))
    try:
        rate = await usd.to_rub_rate() if currency == 'USD' else 1
    except usd.RateUnavailable:
        await msg.answer(messages.currency_rate_unavailable[lang])
        return
    minimum_display = usd.minimum_from_rub(minimal_recharge_amount, rate)

    if usd.money(value * usd.decimal_amount(rate)) < minimal_recharge_amount:
        msg_too_small_amount = await msg.answer(messages.balance_recharge_amount_too_small[lang].format(
            minimal_recharge_amount=minimum_display, currency=currency))
        msgs_to_delete += [msg.message_id, msg_too_small_amount.message_id]
        await storage.update_data(key, msgs_to_delete=msgs_to_delete)
        return

    recharge_commission = await admin.get_balance_recharge_commission()
    try:
        quote = usd.build_recharge_quote(value, currency, rate,
                                        recharge_commission, minimal_recharge_amount)
    except ValueError:
        await msg.answer(messages.balance_recharge_wrong_amount[lang])
        return
    token = uuid4().hex
    builder = InlineKeyboardBuilder()
    builder.button(text=buttons.yes_or_no[lang][0], callback_data=f'confirm_recharge:{token}')
    builder.button(text=buttons.yes_or_no[lang][1], callback_data='no')
    service_msg = await msg.answer(messages.get_recharge_quote_text(lang, quote),
                                   reply_markup=builder.adjust(2).as_markup())
    msgs_to_delete += [msg.message_id, service_msg.message_id]
    await storage.update_data(key, **quote, amount=quote['invoice_amount_rub'],
                              amount_with_commission=quote['credited_amount_rub'],
                              minimum_display=str(minimum_display),
                              quote_token=token, msgs_to_delete=msgs_to_delete)
