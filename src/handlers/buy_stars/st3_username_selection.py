import re

from aiogram import F, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from busines_logic.process_orders.tg_stars_order import calculate_profit, get_stars_price_per_star, price_for_stars
from core.db import users
from core.localisation.texts import messages
from core.storage import storage
from enums.orders.service_type import ServiceType
from handlers.buy_stars.st2_choose_quantity import is_correct_amount
from loader import dp, bot
from utils import states
from utils.currencies import usdt, usd
from utils.keyboards.navigation_kb import yes_or_no_kb


@dp.message(~F.successful_payment, states.BuyStars.waiting_for_username)
async def _(msg: types.Message, state: FSMContext):
    if msg.from_user is None:
        return
    user_id = msg.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    key = StorageKey(bot.id, msg.chat.id, user_id)
    data = await storage.get_data(key)
    selection = get_stars_selection(data)
    if not selection:
        await msg.answer(messages.action_is_not_available[lang])
        return
    quantity = selection['quantity']
    msgs_to_delete = data.get('msgs_to_delete', [])

    await storage.update_data(key, msgs_to_delete=msgs_to_delete + [msg.message_id])
    recipient_username = (msg.text or '').strip()

    if recipient_username.startswith('@'):
        recipient_username = recipient_username[1:]

    if not is_valid_username(recipient_username):
        error_message = await msg.answer(messages.tg_stars_invalid_username[lang])
        msgs_to_delete.append(error_message.message_id)
        await storage.update_data(key, msgs_to_delete=msgs_to_delete + [error_message.message_id])
        return

    usdt_to_rub_rate = await usdt.to_rub_rate()
    if usdt_to_rub_rate is None:
        await msg.answer(messages.currency_rate_unavailable[lang])
        return
    try:
        rate = await get_stars_price_per_star(quantity)
        quote = build_stars_quote(selection, recipient_username, rate, usdt_to_rub_rate)
    except ValueError:
        await msg.answer(messages.action_is_not_available[lang])
        return
    currency, display_rate = await usd.display_context(user_id)
    confirmation_text = messages.tg_stars_confirmation_text[lang].format(quantity=quantity, username=recipient_username, total_price=usd.price_from_rub(quote['total_amount'], display_rate), currency=currency)
    kb = yes_or_no_kb(lang).as_markup()
    confirmation_message = await msg.answer(confirmation_text, reply_markup=kb)

    await storage.update_data(key, stars_confirmation=dict(quote, confirmation_message_id=confirmation_message.message_id),
                              msgs_to_delete=msgs_to_delete + [confirmation_message.message_id])
    await state.set_state(states.BuyStars.confirmation)


def is_valid_username(username: str) -> bool:
    pattern = r'^[a-zA-Z0-9_]{5,32}$'
    return bool(re.match(pattern, username))


def get_stars_selection(data):
    selection = data.get('stars_selection')
    if (not isinstance(selection, dict) or not data.get('stars_draft_id')
            or selection.get('draft_id') != data['stars_draft_id']
            or type(selection.get('quantity')) is not int or not is_correct_amount(selection['quantity'])):
        return None
    return selection


def build_stars_quote(selection, recipient, price_per_star, rate):
    quantity = selection['quantity']
    if not is_correct_amount(quantity) or not is_valid_username(recipient):
        raise ValueError('Invalid Stars selection')
    total_price = price_for_stars(quantity, price_per_star)
    raw_profit = calculate_profit(quantity, total_price, rate)
    if total_price <= 0 or raw_profit < 0:
        raise ValueError('Stars price does not cover cost')
    profit = usd.money(raw_profit)
    return {
        'draft_id': selection['draft_id'],
        'service_type': ServiceType.TG_STARS.value,
        'quantity': quantity,
        'recipient': recipient,
        'price_per_star': str(usd.decimal_amount(price_per_star)),
        'base_rate': str(usd.decimal_amount(rate)),
        'total_amount': total_price,
        'amount_without_commission': float(usd.decimal_amount(total_price) - profit),
        'profit': float(profit),
    }


def get_stars_confirmation(data, message_id):
    selection = get_stars_selection(data)
    confirmation = data.get('stars_confirmation')
    if not selection or not isinstance(confirmation, dict) or confirmation.get('confirmation_message_id') != message_id:
        return None
    try:
        expected = build_stars_quote(selection, confirmation['recipient'], confirmation['price_per_star'],
                                     confirmation['base_rate'])
    except (KeyError, ValueError, TypeError):
        return None
    if confirmation != dict(expected, confirmation_message_id=message_id):
        return None
    return confirmation

