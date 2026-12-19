from aiogram import types, F
from aiogram.fsm.context import FSMContext

from core.db.main_orders_queue import orders_queue
from core.localisation.texts import messages
from enums.orders.order_status import OrderStatus
from loader import dp
from core.db import users
from utils import callback_templates
from busines_logic import special_offers
from utils.keyboards import categories
from utils.category_names import get_category_name
from utils.keyboards.navigation_kb import navigation
from utils.navigation import return_to_menu

"""
Обработка нажатия кнопки "Удалить" под неоплаченным заказом.
"""

callback_template = callback_templates.delete_unpaid_order_template()


async def delete_unpaid_order(user_id: int, internal_order_id: str):
    order = await orders_queue.get(internal_order_id)
    if not order or order.user_id != user_id or order.deleted:
        return False
    if order.order_status == OrderStatus.AWAITING and order.payment_started:
        claimed = await orders_queue.claim_payment(internal_order_id, user_id)
        if not claimed:
            return False
        receipt = await users.reject_debit_attempt(user_id, f'order:{internal_order_id}', claimed.payment_attempt)
        if receipt is not None:
            return False
        await orders_queue.rollback_payment(internal_order_id, user_id, claimed.payment_attempt)
    return await orders_queue.delete(internal_order_id, user_id=user_id)


@dp.callback_query(F.data.startswith(callback_template))
async def _(query: types.CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id)
    internal_order_id = query.data.replace(callback_template, '')

    if await delete_unpaid_order(user_id, internal_order_id):

        text = messages.unpaid_order_was_deleted[lang].format(internal_order_id=internal_order_id)
        await query.answer()
        await query.message.edit_text(text, reply_markup=None)

    else:
        order_status = await orders_queue.get_status(internal_order_id)
        text = messages.unpaid_order_failed_to_do[lang].format(internal_order_id=internal_order_id, status=order_status.value)
        await query.message.edit_text(text, reply_markup=None)

    await return_to_menu(user_id, state)
