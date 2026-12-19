import asyncio
import logging

from core.db import users
from core.db.main_orders_queue import orders_queue
from core.db.models.order_item import OrderItem
from enums.orders.order_status import OrderStatus
from handlers.new_order.create import place_order

logger = logging.getLogger(__name__)


async def try_place_paid_orders():
    from handlers.callback_handlers.cancel_order import (
        cancel_not_accepted_order_by_internal_order_id,
    )
    from handlers.payment_processing.from_balance import pay_order

    for order in await orders_queue.get_pending_cancellations():
        try:
            await cancel_not_accepted_order_by_internal_order_id(order.user_id, order.internal_order_id)
        except Exception:
            logger.exception('Cancellation recovery failed for %s', order.internal_order_id)
    for order in await orders_queue.get_awaiting_payments():
        try:
            # Recover committed debits only. A failed insufficient-funds attempt
            # must not silently consume a future top-up without another pay action.
            if await users.get_debit_receipt(order.user_id, f'order:{order.internal_order_id}'):
                await pay_order(order.user_id, order)
            elif await users.is_debit_rejected(order.user_id, order.payment_attempt):
                await orders_queue.rollback_payment(order.internal_order_id, order.user_id, order.payment_attempt)
        except Exception:
            logger.exception('Payment recovery failed for %s', order.internal_order_id)
    paid_orders = await orders_queue.get_paid_orders()
    if not paid_orders:
        return

    for order in paid_orders:
        try:
            await place_paid_order(order)
        except Exception:
            logger.exception('Enqueue recovery failed for %s', order.internal_order_id)


async def place_paid_order(order: OrderItem):
    saved = await orders_queue.get(order.internal_order_id)
    if not saved or saved.user_id != order.user_id or saved.deleted or saved.order_status != OrderStatus.PAID:
        return
    # Persist the queue entry first. Retrying after a crash upserts the same ID.
    await place_order(saved)
    await orders_queue.mark_pending(saved.internal_order_id)


async def try_place_paid_orders_repeatedly(cooldown: int):
    while True:
        try:
            await try_place_paid_orders()
        except Exception:
            logger.exception('Order payment recovery failed; will retry')
        await asyncio.sleep(cooldown)
