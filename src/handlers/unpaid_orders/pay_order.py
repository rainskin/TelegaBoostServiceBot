from aiogram import types, F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import Message

from core.db.main_orders_queue import orders_queue
from core.localisation.texts import messages
from core.storage import storage
from enums.orders.order_status import OrderStatus
from loader import dp, bot
from core.db import users
from utils import callback_templates
from utils.currencies import usd
from busines_logic import special_offers
from utils.keyboards import categories, payment_methods
from utils.category_names import get_category_name
from utils.keyboards.navigation_kb import navigation
from utils.states import Payment

"""
Обработка нажатия кнопки "Оплатить заказ" под неоплаченным заказом.
"""

callback_template = callback_templates.pay_unpaid_order_template()


@dp.callback_query(F.data.startswith(callback_template))
async def _(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage):
        await query.answer()
        return
    user_id = query.from_user.id
    key = StorageKey(bot.id, user_id, user_id)
    lang = await users.get_user_lang(user_id) or 'ru'

    internal_order_id = query.data.replace(callback_template, '')

    await query.answer()

    order_item = await orders_queue.get(internal_order_id)
    if not order_item or order_item.user_id != user_id:
        return
    order_status = order_item.order_status
    if (not order_item.deleted and not order_item.backend_order_id and not order_item.provider_submission_state
            and (order_status == OrderStatus.UNPAID or
                 (order_status == OrderStatus.AWAITING and order_item.payment_started))):
        if query.message.chat.id != user_id:
            return
        payment_message = await send_payment_keyboard(user_id, internal_order_id, state)
        if payment_message is None:
            return
        await storage.set_data(key, payment_purpose='order', payment_message_id=payment_message.message_id,
                               internal_order_id=internal_order_id, message_with_order_info_id=query.message.message_id)
        await state.set_state(Payment.choosing_method)

    else:
        text = messages.unpaid_order_failed_to_do[lang].format(internal_order_id=internal_order_id, status=order_status.value)
        await query.message.edit_text(text, reply_markup=None)


async def send_payment_keyboard(user_id: int, internal_order_id: str, state: FSMContext):
    lang = await users.get_user_lang(user_id) or 'ru'
    order_item = await orders_queue.get(internal_order_id)
    if not order_item or order_item.user_id != user_id:
        return
    currency, display_rate = await usd.display_context(user_id)
    user_balance = await users.get_balance(user_id)

    kb = payment_methods.kb(lang, from_balance=True)
    text = messages.confirm_order_payment[lang].format(total_amount=usd.price_from_rub(order_item.total_amount, display_rate),
                                                       currency=currency, current_balance=usd.from_rub(user_balance, display_rate))
    return await bot.send_message(chat_id=user_id, text=text, reply_markup=kb.as_markup())


