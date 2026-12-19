import asyncio
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html import escape
from uuid import uuid4

from aiogram import F, types
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
from busines_logic import balance_recharge
from core.db import users
from core.localisation.texts import messages
from loader import bot, dp
from utils import states
from utils.currencies import usd
from utils.keyboards import admin as admin_kb
from utils.methods import safe_delete_callback_message

ADMIN_GIVE_BALANCE_CALLBACK = 'admin_give_balance'
ADMIN_CONFIRM_DEPOSIT_CALLBACK = 'admin_confirm_balance_deposit'
ADMIN_CANCEL_DEPOSIT_CALLBACK = 'admin_cancel_balance_deposit'

# Защита от двойного клика/параллельной обработки подтверждения в рамках процесса.
_manual_deposit_lock = asyncio.Lock()


async def _is_admin(user_id: int) -> bool:
    return user_id == config.ADMIN_ID


def _format_amount(amount: float) -> str:
    if float(amount).is_integer():
        return str(int(amount))
    return f'{amount:.2f}'


def _build_user_link(user_doc: dict) -> str:
    user_id = user_doc.get('id')
    username = user_doc.get('username')
    name = user_doc.get('name') or username or f'ID {user_id}'
    safe_name = escape(name)

    if username:
        return f'<a href="https://t.me/{username}">{safe_name}</a>'
    return f'<a href="tg://user?id={user_id}">{safe_name}</a>'


def _parse_user_id(text: str | None) -> int | None:
    value = (text or '').strip()
    if not value.isdigit():
        return None

    user_id = int(value)
    if user_id <= 0:
        return None

    return user_id


def _parse_amount(text: str | None) -> float | None:
    normalized = (text or '').strip().replace(',', '.')

    try:
        amount = Decimal(normalized)
    except InvalidOperation:
        return None

    if not amount.is_finite() or amount <= 0 or amount > Decimal(1000000000000):
        return None

    amount = amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return float(amount)


async def _build_confirmation_text(target_user: dict, amount: float, lang='ru') -> str:
    return messages.manual_deposit_flow[lang]['confirmation'].format(
        amount=_format_amount(amount), user_link=_build_user_link(target_user),
        user_id=target_user.get('id'),
    )


async def notification_to_user(user_id: int, amount: float):
    try:
        lang = await users.get_user_lang(user_id) or 'ru'
        display_amount, currency = await usd.notification_amount(user_id, amount)
        text = messages.manual_balance_deposit_received[lang].format(amount=f'{display_amount:.2f}', currency=currency)
        await bot.send_message(user_id, text)
    except Exception as e:
        print(f'[manual_deposit] Failed to notify user {user_id}: {e}')


@dp.callback_query(F.data == ADMIN_GIVE_BALANCE_CALLBACK)
async def start_manual_balance_flow(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    if not await _is_admin(user_id):
        await query.answer()
        return

    await state.clear()
    await state.set_state(states.AdminStates.waiting_for_balance_user_id)

    lang = await users.get_user_lang(user_id) or 'ru'
    await query.message.answer(messages.manual_deposit_flow[lang]['ask_user'])
    await query.answer()


@dp.message(states.AdminStates.waiting_for_balance_user_id, ~F.successful_payment)
async def take_target_user_id(msg: types.Message, state: FSMContext):
    if msg.from_user is None:
        return
    if not await _is_admin(msg.from_user.id):
        return

    lang = await users.get_user_lang(msg.from_user.id) or 'ru'
    target_user_id = _parse_user_id(msg.text)
    if target_user_id is None:
        await msg.answer(messages.manual_deposit_flow[lang]['bad_user'])
        return

    target_user = await users.collection.find_one({'id': target_user_id}, {'id': 1, 'username': 1, 'name': 1})
    if not target_user:
        await msg.answer(messages.manual_deposit_flow[lang]['user_not_found'])
        return

    await state.update_data(target_user=target_user)
    await state.set_state(states.AdminStates.waiting_for_balance_currency)
    builder = InlineKeyboardBuilder()
    for currency in ('RUB', 'USD'):
        builder.button(text=currency, callback_data=f'admin_deposit_currency:{currency}')
    await msg.answer(messages.manual_deposit_currency[lang], reply_markup=builder.adjust(2).as_markup())


@dp.callback_query(F.data.startswith('admin_deposit_currency:'), states.AdminStates.waiting_for_balance_currency)
async def take_balance_currency(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    if not await _is_admin(query.from_user.id):
        await query.answer()
        return
    currency = query.data.removeprefix('admin_deposit_currency:')
    if currency not in ('RUB', 'USD'):
        await query.answer()
        return
    lang = await users.get_user_lang(query.from_user.id) or 'ru'
    try:
        rate = await usd.to_rub_rate() if currency != 'RUB' else 1
    except usd.RateUnavailable:
        await query.answer(messages.currency_rate_unavailable[lang], show_alert=True)
        return
    await state.update_data(input_currency=currency, conversion_rate=str(rate))
    await state.set_state(states.AdminStates.waiting_for_balance_amount)
    await query.message.answer(messages.manual_deposit_amount[lang].format(currency=currency))
    await query.answer()
    await query.message.delete()


@dp.message(states.AdminStates.waiting_for_balance_amount, ~F.successful_payment)
async def take_balance_amount(msg: types.Message, state: FSMContext):
    if msg.from_user is None:
        return
    if not await _is_admin(msg.from_user.id):
        return

    lang = await users.get_user_lang(msg.from_user.id) or 'ru'
    amount = _parse_amount(msg.text)
    if amount is None:
        await msg.answer(messages.manual_deposit_flow[lang]['bad_amount'])
        return

    data = await state.get_data()
    target_user = data.get('target_user')
    if not target_user:
        await state.clear()
        await msg.answer(messages.manual_deposit_flow[lang]['missing_user'])
        return

    try:
        rate = await usd.to_rub_rate() if data.get('input_currency') == 'USD' else 1
    except usd.RateUnavailable:
        await msg.answer(messages.currency_rate_unavailable[lang])
        return
    try:
        quote = usd.build_recharge_quote(amount, data['input_currency'], rate, 0)
    except (ValueError, KeyError):
        await msg.answer(messages.balance_recharge_wrong_amount[lang])
        return
    amount = quote['credited_amount_rub']
    operation_id = str(uuid4())
    await state.update_data(amount=amount, operation_id=operation_id, quote=quote, conversion_rate=str(rate))
    await state.set_state(states.AdminStates.waiting_for_balance_confirmation)

    confirmation_text = messages.get_manual_deposit_quote_text(lang, quote) + '\n\n'
    confirmation_text += await _build_confirmation_text(target_user, amount, lang)
    confirmation_message = await msg.answer(confirmation_text, reply_markup=admin_kb.manual_balance_confirmation(lang).as_markup())
    await state.update_data(confirmation_message_id=confirmation_message.message_id)


@dp.callback_query(
    F.data == ADMIN_CONFIRM_DEPOSIT_CALLBACK,
    states.AdminStates.waiting_for_balance_confirmation,
)
async def confirm_balance_deposit(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    admin_id = query.from_user.id
    if not await _is_admin(admin_id):
        await query.answer()
        return

    async with _manual_deposit_lock:
        data = await state.get_data()
        if query.message.message_id != data.get('confirmation_message_id'):
            await query.answer()
            return
        lang = await users.get_user_lang(admin_id) or 'ru'
        target_user = data.get('target_user')
        amount = data.get('amount')
        operation_id = data.get('operation_id')

        if not target_user or not amount or not operation_id:
            await state.clear()
            await query.message.answer(messages.manual_deposit_flow[lang]['missing_operation'])
            await query.answer()
            return

        try:
            balance_after, already_processed = await balance_recharge.apply_manual_deposit(
                admin_id=admin_id,
                target_user=target_user,
                amount=float(amount),
                operation_id=operation_id,
                quote=data.get('quote'),
            )
        except Exception as e:
            await query.message.answer(messages.manual_deposit_flow[lang]['error'].format(error=escape(str(e))))
            await query.answer()
            return

        user_link = _build_user_link(target_user)
        amount_text = _format_amount(float(amount))

        if already_processed:
            await query.message.answer(messages.manual_deposit_flow[lang]['already_processed'].format(
                user_link=user_link, balance_after=balance_after))
        else:
            await query.message.answer(messages.manual_deposit_flow[lang]['completed'].format(
                amount=amount_text, user_link=user_link, balance_after=balance_after))
            await notification_to_user(target_user.get('id'), float(amount))

        await state.clear()
        await safe_delete_callback_message(query)
        await query.answer(messages.manual_deposit_flow[lang]['processed'])


@dp.callback_query(
    F.data == ADMIN_CANCEL_DEPOSIT_CALLBACK,
    states.AdminStates.waiting_for_balance_confirmation,
)
async def cancel_balance_deposit(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    if not await _is_admin(query.from_user.id):
        await query.answer()
        return

    lang = await users.get_user_lang(query.from_user.id) or 'ru'
    await state.clear()
    await query.message.answer(messages.manual_deposit_flow[lang]['cancelled'])
    await safe_delete_callback_message(query)
    await query.answer(messages.manual_deposit_flow[lang]['cancelled'])







