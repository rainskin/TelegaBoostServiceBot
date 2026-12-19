import asyncio

import aiohttp
import requests

import config
from core.db import admin, users
from core.db import orders as orders_db
from core.db.main_orders_queue import orders_queue
from core.db.models.order_item import OrderItem
from core.localisation.texts import messages
from enums.orders.order_status import OrderStatus
from loader import bot
from utils.currencies import usd, usdt

API_KEY = config.TG_STARS_API_KEY
BASE_URL = config.TG_STARS_API_BASE_URL
# BASE_URL = 'http://127.0.0.1:8000/api/v1'


async def get_ton_balance():
    header = {'X-API-KEY': API_KEY}
    body = {'in_ton': True}
    method = 'get_balance'
    url = f'{BASE_URL}/{method}'

    for attempt in range(1, 4):  # 3 попытки
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=header, json=body, timeout=50) as response:
                    response.raise_for_status()
                    return await response.json()

        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            if attempt < 3:
                error_message = (
                    f"❌ Ошибка HTTP-запроса к stars-api при запросе баланса (попытка {attempt}).\n"
                    f"Ошибка: {str(e)}"
                )
                await bot.send_message(chat_id=config.ADMIN_ID, text=error_message)
                await asyncio.sleep(5 * attempt)
                continue
            return None

        except Exception:
            return None

async def buy_stars(recipient: str, amount: int) -> dict:
    header = {'X-API-KEY': API_KEY}
    body = {'recipient': recipient, 'amount': amount}
    url = f'{BASE_URL}/buy_stars'
    # This provider has no documented idempotency key. Never retry a purchase
    # after a timeout: the remote transaction may already have committed.
    try:
        async with (
            aiohttp.ClientSession() as session,
            session.post(url, headers=header, json=body, timeout=100) as response,
        ):
            try:
                data = await response.json()
            except (ValueError, aiohttp.ClientError):
                return {'error': 'Invalid provider response', 'uncertain': True}
            if not isinstance(data, dict):
                return {'error': 'Invalid provider response', 'uncertain': True}
            if (response.status >= 500 or response.status in (408, 409)
                    or (response.status >= 400 and data.get('Successful') is True)):
                data['uncertain'] = True
            return data
    except (aiohttp.ClientError, TimeoutError):
        return {'error': 'Provider result unknown; reconcile before retry or refund', 'uncertain': True}


def _known_stars_error(message: str | None) -> str | None:
    if not isinstance(message, str) or 'PaymentGetInfoError' in message:
        return None
    known = [text for text in ('Not enough balance', 'No Telegram users found') if text in message]
    return known[0] if len(known) == 1 else None


async def process_tg_stars_order(order_item: OrderItem):
    if (usd.money(order_item.total_amount) <= 0 or usd.money(order_item.amount_without_commission) < 0
            or usd.money(order_item.total_amount) < usd.money(order_item.amount_without_commission)):
        raise ValueError('Order does not cover its recorded cost')
    saved = await orders_queue.get(order_item.internal_order_id)
    if not saved or saved.execution_queue_state == 'closed':
        return False
    if saved.provider_submission_state == 'succeeded':
        order_item = saved
    elif (saved.provider_submission_state == 'rejected'
          and _known_stars_error(saved.provider_error_message) == 'No Telegram users found'):
        order_item = saved
    else:
        # Old releases saved a definite provider insufficient-funds response as rejected.
        retry_rejection = (saved.provider_error_message if saved.provider_submission_state == 'rejected'
                           and _known_stars_error(saved.provider_error_message) == 'Not enough balance' else None)
        if ((saved.provider_submission_state in ('in_flight', 'unknown', 'succeeded', 'rejected') and not retry_rejection)
                or saved.order_status not in (OrderStatus.PAID, OrderStatus.PENDING) or saved.deleted):
            return False
        rate = usdt.positive_rate(await usdt.to_rub_rate())
        if rate is None:
            raise OrderProcessingError('Current Stars cost is unavailable; retry later')
        if calculate_profit(saved.quantity, saved.total_amount, rate) < 0:
            from handlers.callback_handlers.cancel_order import cancel_not_accepted_order_by_internal_order_id

            await cancel_not_accepted_order_by_internal_order_id(
                saved.user_id, saved.internal_order_id,
                provider_error_message='Current Stars cost exceeds net paid amount', send_user_notification=True,
            )
            return False
        if not await orders_queue.claim_provider_submission(order_item.internal_order_id, retry_rejection):
            return False
        order_item = saved
        order_item.provider_submission_state = 'in_flight'
        result = await buy_stars(order_item.url, order_item.quantity)
        if not isinstance(result, dict):
            result = {}
        error_message = result.get('error')
        known_error = _known_stars_error(error_message)
        definite_response = not result.get('uncertain') and 'PaymentGetInfoError' not in result
        definite_rejection = (definite_response and ('Successful' not in result or result['Successful'] is False))
        if definite_rejection and known_error == 'Not enough balance':
            await orders_queue.set_provider_submission(order_item.internal_order_id, 'retryable', known_error)
            raise InsufficientBalanceError(
                f"⚠️ Недостаточно средств для покупки звезд. Заказ {order_item.internal_order_id}, количество звезд {order_item.quantity}")
        if definite_rejection and known_error == 'No Telegram users found':
            state = 'rejected'
            error_message = known_error
        elif definite_response and result.get('Successful') is True and error_message in (None, ''):
            state = 'succeeded'
            error_message = None
        else:
            await orders_queue.set_provider_submission(order_item.internal_order_id, 'unknown',
                                                        str(error_message) if error_message is not None else None)
            raise OrderProcessingError('Provider result unknown; reconcile before retry or refund')
        await orders_queue.set_provider_submission(order_item.internal_order_id, state, error_message)
        order_item.provider_submission_state = state
        order_item.provider_error_message = error_message
    lang = await users.get_user_lang(order_item.user_id)
    await orders_db.new_order('telegram', order_item)

    if order_item.provider_submission_state == 'rejected':
        await orders_db.return_money_for_current_order(order_item.user_id, order_item.internal_order_id,
                                                       order_item.total_amount)
        order_item.order_status = OrderStatus.CANCELED
        order_item.deleted = True
        order_item.is_money_returned = True
        order_item.refund_state = 'done'
        order_item.refund_amount_rub = order_item.total_amount
        await orders_queue.update(order_item)

        await orders_db.update_active_order(order_item.internal_order_id, order_item)
        await orders_db.move_orders_to_archive(order_item.user_id, order_item.internal_order_id)
        await orders_db.remove_not_accepted_order(order_item.user_id, order_item.internal_order_id)
        await admin.remove_order_from_execution_queue(order_item.internal_order_id)
        text = messages.tg_stars_order_invalid_username[lang].format(internal_order_id=order_item.internal_order_id)
        await bot.send_message(chat_id=order_item.user_id, text=text)

        error_message = f'Заказ на звезды {order_item.internal_order_id} отменен. Invalid username'
        raise InvalidUsernameError(error_message)

    order_item.order_status = OrderStatus.COMPLETED
    await orders_queue.update(order_item)
    order_item = await orders_queue.get(order_item.internal_order_id)

    await orders_db.update_active_order(order_item.internal_order_id, order_item)
    await orders_db.move_orders_to_archive(order_item.user_id, order_item.internal_order_id)
    await orders_db.remove_not_accepted_order(order_item.user_id, order_item.internal_order_id)
    await admin.remove_order_from_execution_queue(order_item.internal_order_id)
    text = messages.tg_stars_order_completed[lang].format(internal_order_id=order_item.internal_order_id,
                                                          amount=order_item.quantity,
                                                          username=order_item.url)
    await bot.send_message(chat_id=order_item.user_id, text=text)
    return True


async def calculate_price_rub(stars: int) -> float:
    """
    Рассчитывает цену в рублях, прибыль и маржу за заданное количество звёзд,
    с учётом курса доллара к рублю.
    """
    return price_for_stars(stars, await get_stars_price_per_star(stars))


async def get_stars_price_per_star(stars: int) -> float:
    # Таблица диапазонов: (минимум звёзд, цена за 1 звезду в рублях)
    price_ranges = await admin.get_tg_stars_price_ranges_in_rub()
    if not price_ranges:
        raise ValueError('Stars prices are not configured')
    price_per_star = price_ranges[0][1]
    for min_stars, rub_price in price_ranges:
        if stars >= min_stars:
            price_per_star = rub_price
        else:
            break
    return price_per_star


def price_for_stars(stars: int, price_per_star: float) -> float:
    if stars <= 0 or usd.decimal_amount(price_per_star) <= 0:
        raise ValueError('Invalid Stars price')
    return float(usd.money(usd.decimal_amount(stars) * usd.decimal_amount(price_per_star)))


def calculate_profit(stars: int, total_price: float, usd_rub_rate: float, payment_fee: float = 0.16) -> float:
    fee = usd.decimal_amount(payment_fee)
    rate = usd.decimal_amount(usd_rub_rate)
    if stars <= 0 or rate <= 0 or not 0 <= fee < 1:
        raise ValueError('Invalid Stars cost settings')
    total_cost = usd.decimal_amount(stars) * usd.decimal_amount('0.015') * rate
    net_revenue = usd.decimal_amount(total_price) * (1 - fee)
    return float(net_revenue - total_cost)


class OrderProcessingError(Exception):
    """Базовое исключение при обработке заказа"""


class InsufficientBalanceError(OrderProcessingError):
    """Недостаточно средств выполнения заказа"""


class InvalidUsernameError(OrderProcessingError):
    """Неверно указан юзернейм для получения звёзд"""


class OrderExecutionError(OrderProcessingError):
    """Ошибка выполнения заказа"""
