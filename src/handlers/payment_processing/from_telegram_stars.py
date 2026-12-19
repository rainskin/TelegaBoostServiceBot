import re

from aiogram import F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from busines_logic.balance_recharge import apply_payment_credit as _add_balance
from busines_logic.balance_recharge import payment_receipt_text
from core.db import users
from core.db.admin import admin, build_payment_info
from core.localisation.texts import messages
from core.storage import storage
from handlers.new_order.st4_make_order import get_internal_order_id
from loader import bot, dp
from utils import states
from utils.callback_templates import balance_recharge_template
from utils.currencies import usd
from utils.currencies.telegram_stars import convert_to_stars
from utils.navigation import return_to_menu
from utils.payment_methods.telegram_stars.methods import send_invoice

template = balance_recharge_template()


@dp.callback_query(F.data == 'payment_method_telegram_stars', states.Payment.choosing_method)
async def handle_payment(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    key = StorageKey(bot.id, user_id, user_id)
    data = await storage.get_data(key)
    amount_in_rub = data.get('invoice_amount_rub')
    amount_in_rub_with_commission = data.get('credited_amount_rub')
    if (query.message.chat.id != user_id or data.get('payment_purpose') != 'balance_recharge'
            or data.get('payment_message_id') != query.message.message_id or not data.get('quote_token')
            or amount_in_rub is None or amount_in_rub_with_commission is None):
        await query.answer(messages.action_is_not_available[lang], show_alert=True)
        return
    amount_in_stars = await convert_to_stars(amount_in_rub)
    if amount_in_stars is None:
        await query.answer(messages.currency_rate_unavailable[lang], show_alert=True)
        return

    internal_order_id = await get_internal_order_id(user_id)
    payment_id = f'S{internal_order_id}'

    title = messages.balance_recharge_invoice_title[lang]
    description = messages.balance_recharge_invoice_description[lang].format(amount=amount_in_rub_with_commission,
                                                                             currency='RUB')
    if data.get('input_currency') == 'USD':
        description = messages.balance_recharge_invoice_description[lang].format(
            amount=data['credited_amount_display'], currency='USD')
    payload = f'{template}{payment_id}'

    msg = await send_invoice(user_id, title, description, payload, amount_in_stars)

    payment_info = build_payment_info(user_id, amount_in_rub_with_commission, 'XTR', amount_original=amount_in_stars,
                                      payment_url=msg.message_id, balance_recharge=True)
    payment_info.update(usd.quote_fields(data))
    await admin.save_payment(payment_id, payment_info)
    await storage.delete_data(key)
    await state.set_state(None)
    await query.answer()
    await query.message.delete()


@dp.callback_query(F.data.in_({'payment_method_card', 'payment_method_telegram_stars'}))
async def reject_stale_recharge_method(query: types.CallbackQuery):
    lang = await users.get_user_lang(query.from_user.id) or 'ru'
    await query.answer(messages.action_is_not_available[lang], show_alert=True)


@dp.pre_checkout_query()
async def pre_checkout_query_handler(pre_checkout_query: types.PreCheckoutQuery):
    payload = pre_checkout_query.invoice_payload
    payment_id = payload.removeprefix(template)
    payment = (await admin.get_payment_info(payment_id)
               if payload.startswith(template) and re.fullmatch(r'S[A-Za-z0-9_-]+', payment_id) else None)
    valid = bool(payment and payment.get('user_id') == pre_checkout_query.from_user.id
                 and payment.get('currency') == pre_checkout_query.currency == 'XTR'
                 and payment.get('amount_original') == pre_checkout_query.total_amount
                 and payment.get('status') not in ('successful', 'success'))
    if valid:
        current_stars = await convert_to_stars(payment.get('invoice_amount_rub', payment.get('amount_rub')))
        valid = current_stars is not None and pre_checkout_query.total_amount >= current_stars
    if valid:
        valid = await admin.reserve_stars_checkout(
            payment_id, pre_checkout_query.id, pre_checkout_query.from_user.id,
            pre_checkout_query.currency, pre_checkout_query.total_amount,
        )
    lang = await users.get_user_lang(pre_checkout_query.from_user.id) or 'ru'
    try:
        await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=valid,
                                           error_message=None if valid else messages.invalid_payment_invoice[lang])
    except TelegramBadRequest as e:
        print(f"Error answering pre-checkout query: {e}")


@dp.message(F.successful_payment)
async def successful_payment_handler(msg: types.Message, state: FSMContext):
    if msg.from_user is None:
        return
    payment_event = msg.successful_payment
    if payment_event is None:
        return
    telegram_payment_charge_id = payment_event.telegram_payment_charge_id
    payload = payment_event.invoice_payload
    payment_id = payload.removeprefix(template)
    if not payload.startswith(template) or not re.fullmatch(r'S[A-Za-z0-9_-]+', payment_id):
        return
    payment_info = await admin.get_payment_info(payment_id)

    user_id = msg.from_user.id
    if not payment_info or payment_info.get('user_id') != user_id:
        return
    if (payment_info.get('currency') != 'XTR' or payment_event.currency != 'XTR'
            or payment_info.get('amount_original') != payment_event.total_amount):
        return
    if payment_info.get('status') in ('successful', 'success'):
        return
    if not await admin.bind_telegram_charge(telegram_payment_charge_id, payment_id, user_id):
        return
    amount_rub = payment_info.get('amount_rub')

    await _add_balance(user_id, amount_rub, payment_id)

    status = 'successful'
    await admin.update_payment_status(payment_id, status, telegram_payment_charge_id)
    await admin.move_to_successful_payments(payment_id)

    lang = await users.get_user_lang(user_id) or 'ru'
    await msg.answer(
        payment_receipt_text(payment_info, lang),
        message_effect_id='5104841245755180586')

    await return_to_menu(user_id, state)
    try:
        invoice_message = int(payment_info.get('payment_url'))
        await bot.delete_message(user_id, invoice_message)
    except (TypeError, ValueError, TelegramBadRequest):
        pass
