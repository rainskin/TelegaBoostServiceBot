from busines_logic.process_orders.tg_stars_order import InsufficientBalanceError
from core.db import admin, orders as orders_db, users
from core.db.main_orders_queue import orders_queue
from core.db.models.order_item import OrderItem
from enums.orders.order_status import OrderStatus
from utils import api
from utils.currencies import usd


class OrderProcessingAlreadyLoggedError(Exception):
    pass


def get_amount_by_rate_and_quantity(rate: float, quantity: int):
    if quantity <= 0 or usd.decimal_amount(rate) <= 0:
        raise ValueError('Invalid order price or quantity')
    return float(usd.minimum_from_rub(usd.decimal_amount(quantity) * usd.decimal_amount(rate) / 1000, 1))


def calculate_subscription_quantity(posts: int, min_views: int, max_views: int) -> int:
    return posts * max_views


def get_subscription_amount_by_rate(rate: float, posts: int, max_views: int):
    if type(posts) is not int or type(max_views) is not int or posts <= 0 or max_views <= 0:
        raise ValueError('Invalid subscription quantity')
    usd.decimal_amount(posts * max_views)
    post_amount = usd.decimal_amount(get_amount_by_rate_and_quantity(rate, max_views))
    return float(usd.money(post_amount * posts))


def get_subscription_posts_min(service_id: int | str, provider_service_type: str) -> int:
    if provider_service_type == api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE and str(service_id) == '262':
        return 3
    return 1


class OrderQuoteExpiredError(ValueError):
    pass


async def get_current_provider_cost(order_item: OrderItem):
    service = await api.get_service(order_item.service_id)
    if not service:
        raise RuntimeError('Current provider tariff is unavailable; retry later')
    try:
        provider_type = service['type']
        if int(service['service']) != order_item.service_id or not api.is_supported_provider_service_type(provider_type):
            raise ValueError('Invalid provider service')
        rate = usd.decimal_amount(service['rate'])
        min_value, max_value = int(service['min']), int(service['max'])
        if rate <= 0 or not 0 < min_value <= max_value:
            raise ValueError('Invalid provider tariff')
    except (KeyError, ValueError, TypeError):
        raise RuntimeError('Current provider tariff is invalid; retry later') from None

    if provider_type != (order_item.provider_service_type or api.DEFAULT_PROVIDER_SERVICE_TYPE):
        raise OrderQuoteExpiredError('Provider service type changed')
    if provider_type == api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE:
        posts = order_item.subscription_posts
        min_views, max_views = order_item.subscription_min, order_item.subscription_max
        if (not posts or posts < get_subscription_posts_min(order_item.service_id, provider_type)
                or min_views is None or max_views is None
                or not min_value <= min_views < max_views <= max_value
                or order_item.quantity != calculate_subscription_quantity(posts, min_views, max_views)):
            raise OrderQuoteExpiredError('Subscription quantity no longer matches the provider tariff')
        cost = get_subscription_amount_by_rate(rate, posts, max_views)
    elif not min_value <= order_item.quantity <= max_value:
        raise OrderQuoteExpiredError('Order quantity is outside the current provider limits')
    else:
        cost = get_amount_by_rate_and_quantity(rate, order_item.quantity)

    if usd.decimal_amount(cost) > usd.money(order_item.total_amount):
        raise OrderQuoteExpiredError('Current provider cost exceeds the paid amount')
    return cost


async def process_standard_order(order_item: OrderItem):
    request_item = order_item
    if (usd.money(order_item.total_amount) <= 0 or usd.money(order_item.amount_without_commission) < 0
            or usd.money(order_item.total_amount) < usd.money(order_item.amount_without_commission)):
        raise ValueError('Order does not cover its recorded cost')
    saved = await orders_queue.get(order_item.internal_order_id)
    if not saved:
        return False
    if saved.execution_queue_state == 'closed':
        return False
    if saved.order_status == OrderStatus.CANCELED and saved.is_money_returned:
        await orders_db.remove_not_accepted_order(saved.user_id, saved.internal_order_id)
        await admin.remove_order_from_execution_queue(saved.internal_order_id)
        return False
    if saved.provider_submission_state == 'succeeded' and saved.backend_order_id:
        order_item = saved
        if saved.order_status != OrderStatus.IN_PROGRESS:
            # The polling worker may already have advanced or archived this order.
            await orders_db.remove_not_accepted_order(saved.user_id, saved.internal_order_id)
            await admin.remove_order_from_execution_queue(saved.internal_order_id)
            return False
    else:
        order_item = saved
        if (saved.provider_submission_state in ('in_flight', 'unknown', 'succeeded', 'rejected')
                or saved.order_status not in (OrderStatus.PAID, OrderStatus.PENDING) or saved.deleted):
            return False
        try:
            current_cost = await get_current_provider_cost(order_item)
        except OrderQuoteExpiredError as exc:
            from handlers.callback_handlers.cancel_order import cancel_not_accepted_order_by_internal_order_id

            await cancel_not_accepted_order_by_internal_order_id(
                order_item.user_id, order_item.internal_order_id,
                provider_error_message=str(exc), send_user_notification=True,
            )
            return False
        available_balance = await api.get_account_balance()
        if available_balance < current_cost:
            raise InsufficientBalanceError('Insufficient provider balance')
        if not await orders_queue.claim_provider_submission(order_item.internal_order_id):
            return False
        order_item.provider_submission_state = 'in_flight'
        try:
            backend_order_id = await create_order(order_item)
        except api.ProviderOrderCreateError as exc:
            definite_rejection = 400 <= exc.status_code < 500 and exc.status_code not in (408, 409)
            state = 'rejected' if definite_rejection else 'unknown'
            await orders_queue.set_provider_submission(
                order_item.internal_order_id, state, exc.provider_message,
                order_status=order_item.order_status.value, http_status=exc.status_code,
            )
            order_item.provider_submission_state = state
            request_item.provider_submission_state = state
            raise
        except Exception:
            await orders_queue.set_provider_submission(order_item.internal_order_id, 'unknown')
            raise
        if not backend_order_id:
            await orders_queue.set_provider_submission(order_item.internal_order_id, 'unknown')
            raise OrderProcessingAlreadyLoggedError(
                f'{order_item.internal_order_id}: provider result unknown; reconcile before retry/refund'
            )
        # Persist the provider result atomically before publishing the active order.
        await orders_queue.set_provider_submission(
            order_item.internal_order_id, 'succeeded', order_status=OrderStatus.IN_PROGRESS.value,
            backend_order_id=backend_order_id,
        )
        order_item = await orders_queue.get(order_item.internal_order_id)

    # сохранение заказа в current_orders
    platform = await users.get_user_platform(order_item.user_id)
    await orders_db.new_order(platform, order_item)

    # TODO : через время поменять сигнатуру методов под order_item
    await orders_db.remove_not_accepted_order(order_item.user_id, order_item.internal_order_id)
    await admin.remove_order_from_execution_queue(order_item.internal_order_id)
    return True
    # ------       ------        ------        ------        ------


async def create_order(order_item: OrderItem):
    service_id = order_item.service_id
    url = order_item.url
    quantity = order_item.quantity

    try:
        return await api.create_new_order(
            str(service_id),
            url,
            quantity,
            provider_service_type=order_item.provider_service_type or api.DEFAULT_PROVIDER_SERVICE_TYPE,
            subscription_posts=order_item.subscription_posts,
            subscription_min=order_item.subscription_min,
            subscription_max=order_item.subscription_max,
        )
    except api.ProviderOrderCreateError as exc:
        order_item.provider_http_status = exc.status_code
        order_item.provider_error_message = exc.provider_message
        order_item.order_status = (OrderStatus.FAIL if 400 <= exc.status_code < 500
                                  and exc.status_code not in (408, 409) else OrderStatus.PENDING)
        raise
