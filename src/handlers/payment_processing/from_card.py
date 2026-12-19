import re

from aiogram import F, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from busines_logic.balance_recharge import apply_payment_credit, payment_receipt_text
from core.db import admin, users
from core.db.admin import build_payment_info
from core.localisation.texts import messages
from core.storage import storage
from handlers.new_order.st4_make_order import get_internal_order_id
from loader import bot, dp
from utils import callback_templates, navigation, states
from utils.currencies import usd
from utils.keyboards.payment_methods import card_payment
from utils.payment_methods.SiteAPI import payment_status, payment_url
from utils.payment_methods.SiteAPI.payment_statuses import (
    current_payment_status_translated,
)
from utils.states import Payment


@dp.callback_query(F.data == 'payment_method_card', Payment.choosing_method)
async def create_card_payment(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id

    key = StorageKey(bot.id, user_id, user_id)
    lang = await users.get_user_lang(user_id) or 'ru'

    data = await storage.get_data(key)
    amount = data.get('invoice_amount_rub')
    amount_with_commission = data.get('credited_amount_rub')
    if (query.message.chat.id != user_id or data.get('payment_purpose') != 'balance_recharge'
            or data.get('payment_message_id') != query.message.message_id or not data.get('quote_token')
            or amount is None or amount_with_commission is None):
        await query.answer(messages.action_is_not_available[lang], show_alert=True)
        return

    currency = 'RUB'
    internal_order_id = await get_internal_order_id(user_id)
    payment_id = f'SW{internal_order_id}'
    text = messages.payment_by_card[lang].format(
        transaction_id=payment_id, amount=f'{amount_with_commission: .2f}', currency=currency, )

    url = await payment_url.get(user_id, payment_id, amount)
    payment_info = build_payment_info(user_id, amount_rub=amount_with_commission, currency='RUB',
                                      amount_original=amount,
                                      payment_url=url, balance_recharge=True)

    payment_info.update(usd.quote_fields(data))
    if 'input_currency' in payment_info:
        text = messages.get_recharge_quote_text(lang, payment_info)
    text += '\n\n' + messages.card_rub_invoice[lang]
    await admin.save_payment(payment_id, payment_info)
    await storage.delete_data(key)
    await state.set_state(None)

    kb = card_payment(lang, url, payment_id, balance_recharge=True)
    await query.message.answer(text, reply_markup=kb.as_markup())
    await query.answer()
    await query.message.delete()


# Check Payment

template = callback_templates.balance_recharge()


@dp.callback_query(F.data.startswith(template))
async def check_card_payment(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    payment_id = query.data.replace(template, '')

    if not re.fullmatch(r'SW[A-Za-z0-9_-]+', payment_id):
        await query.answer()
        return
    payment_info = await admin.get_payment_info(payment_id)
    if not payment_info or payment_info.get('user_id') != user_id or payment_info.get('currency') != 'RUB':
        await query.answer(messages.action_is_not_available[lang], show_alert=True)
        return

    try:
        status = await payment_status.get(payment_id)

    except Exception as e:
        print(f'Error checking payment status for {payment_id}: {e}')
        await query.message.answer(messages.cannot_check_payment_status[lang])
        await query.answer()
        return
    status_msg_ids = []

    if not status:
        await query.answer()
        return

    if status != 'successful':
        text = (f'{messages.current_payment_status[lang]}:\n\n'
                f'{current_payment_status_translated[status][lang]}')

        msg = await query.message.answer(text)
        status_msg_ids.append(msg.message_id)
        await query.answer()
        return

    if not await admin.is_not_paid(payment_id):
        text = messages.balance_recharge_already_paid[lang]
        await query.message.answer(text)
        await query.message.delete()
        return

    payment_info = await admin.get_payment_info(payment_id)

    if payment_info:
        amount = payment_info.get('amount_rub')
        await _add_balance(user_id, amount, payment_id)
        await admin.update_payment_status(payment_id, status)
        await admin.move_to_successful_payments(payment_id)
        await query.message.answer(payment_receipt_text(payment_info, lang))
        await query.message.delete()

    if status_msg_ids:
        await bot.delete_messages(user_id, status_msg_ids)

    await navigation.return_to_menu(user_id, state)
    await query.answer()


async def _add_balance(user_id: int, amount: float, payment_id: str):
    await apply_payment_credit(user_id, amount, payment_id)
