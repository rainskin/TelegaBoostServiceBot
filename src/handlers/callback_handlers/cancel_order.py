from aiogram import F, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from core.db import admin, orders, users
from core.db.main_orders_queue import orders_queue
from core.localisation.texts import messages
from core.storage import storage
from enums.orders.order_status import OrderStatus
from loader import bot, dp
from utils import callback_templates
from utils.currencies import usd
from utils.keyboards import navigation_kb
from utils.states import ManageOrders

template = callback_templates.cancel_order()


@dp.callback_query(F.data.startswith(template))
async def _(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    internal_order_id: str = query.data.replace(template, '')
    lang = await users.get_user_lang(user_id) or 'ru'
    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    status = await orders_queue.get_status(internal_order_id)
    if is_not_accepted_order(user_id, internal_order_id) and status != OrderStatus.IN_PROGRESS:
        if not await orders.is_order_exist(user_id, internal_order_id,
                                     not_accepted_order=True) or await admin.is_order_in_execution_queue(internal_order_id):
            text = messages.canceling_not_accepted_order_is_not_available[lang]
            kb = None
        else:
            text = messages.cancel_order[lang].format(order_id=internal_order_id)
            kb = navigation_kb.yes_or_no_kb(lang).as_markup()
    else:
        text = messages.action_is_not_available[lang]
        kb = None

    await query.message.edit_text(text, reply_markup=kb)
    await storage.set_data(key, order_id=internal_order_id, confirmation_message_id=query.message.message_id)
    await state.set_state(ManageOrders.cancel_order)
    await query.answer()


@dp.callback_query(F.data == 'yes', ManageOrders.cancel_order)
async def confirm_cancel(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    lang = await users.get_user_lang(user_id) or 'ru'
    data = await storage.get_data(key)
    if query.message.message_id != data.get('confirmation_message_id'):
        await query.answer(messages.action_is_not_available[lang], show_alert=True)
        return
    internal_order_id = data.get('order_id')

    if is_not_accepted_order(user_id, internal_order_id):
        is_canceled, _ = await cancel_not_accepted_order_by_internal_order_id(user_id, internal_order_id)
        if is_canceled:
            await query.message.edit_text(messages.order_successfully_canceled[lang])
        else:
            await query.message.edit_text(messages.canceling_not_accepted_order_is_not_available[lang])

    await storage.delete_data(key)
    await state.set_state(None)
    await query.answer()


@dp.callback_query(F.data == 'no', ManageOrders.cancel_order)
async def _(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    lang = await users.get_user_lang(user_id) or 'ru'
    await query.message.answer(messages.cancel_action[lang])

    await storage.delete_data(key)
    await query.message.delete()
    await state.set_state(None)
    await query.answer()


def is_not_accepted_order(user_id: int, order_id: str):
    return order_id.startswith(str(user_id))


async def cancel_not_accepted_order_by_internal_order_id(
        user_id: int,
        internal_order_id: str,
        provider_error_message: str | None = None,
        send_user_notification: bool = False,
) -> tuple[bool, float | None]:
    not_accepted_orders = await orders.get_not_accepted_orders(user_id) or {}
    order = not_accepted_orders.get(internal_order_id)
    order_item = await orders_queue.get(internal_order_id)

    if not order_item or order_item.user_id != user_id or order_item.is_money_returned:
        return False, None

    if not order and order_item.order_status == OrderStatus.CANCELED and order_item.refund_state != 'crediting':
        return False, None

    claimed = await orders_queue.claim_cancellation(internal_order_id, user_id)
    if not claimed:
        return False, None
    if not order:
        # Older releases could publish the admin queue before creating this
        # refund source. The cancellation claim guarantees it was never accepted.
        if order_item.refund_state == 'crediting' and order_item.refund_amount_rub is None:
            # Recovery can see the queue cancellation claim before the user's
            # refund record has been created or its amount has been reserved.
            order_item.refund_state = None
        await orders.add_not_accepted_order(order_item)
        not_accepted_orders = await orders.get_not_accepted_orders(user_id) or {}
        order = not_accepted_orders.get(internal_order_id)
        if not order:
            return False, None
    amount = float(order['total_amount'])
    await orders.cancel_order(user_id, internal_order_id, not_accepted_orders=True)

    if order_item:
        order_item.order_status = OrderStatus.CANCELED
        order_item.is_money_returned = True
        order_item.refund_state = 'done'
        order_item.refund_amount_rub = amount
        if provider_error_message:
            order_item.provider_error_message = provider_error_message
        await orders_queue.update(order_item)

    await orders.remove_not_accepted_order(user_id, internal_order_id)
    await admin.remove_order_from_main_queue(internal_order_id)
    await admin.remove_order_from_execution_queue(internal_order_id)

    if send_user_notification:
        try:
            lang = await users.get_user_lang(user_id) or 'ru'
            display_amount, currency = await usd.notification_amount(user_id, amount)
            await bot.send_message(
                user_id,
                messages.order_was_canceled[lang].format(
                    internal_order_id=internal_order_id,
                    amount=display_amount,
                    currency=currency,
                )
            )
        except Exception:
            pass

    return True, amount
