import config
from core.db import orders, users
from core.db.main_orders_queue import orders_queue
from core.localisation.texts import messages
from enums.orders.order_status import OrderStatus
from loader import bot
from utils import api, raw_telegram_methods
from utils.currencies import usd


def is_subscription_order(backend_order_id, order_info):
    return (order_info.get('provider_service_type') == api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE
            or str(backend_order_id).startswith(f'{api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE}:'))

# async def return_money_for_canceled_or_partial_order(user_id: int, backend_order_id: str, order_status_info: dict):
#     status = order_status_info['status']
#     notification_for_user_text = ''
#     notification_for_admin_text = ''
#     currency = 'RUB'
#
#     print(f"Processing refund for user_id: {user_id}, backend_order_id: {backend_order_id}, status: {status}")
#     full_order_info = await orders.get_order_info(user_id, backend_order_id, current_orders=True)
#     internal_order_id = full_order_info['internal_order_id']
#     if status == "Canceled":
#
#         amount = full_order_info['total_amount']
#
#         await update_db(user_id, backend_order_id, internal_order_id, amount, status)
#         lang = await users.get_user_lang(user_id)
#         notification_for_user_text = messages.order_was_canceled[lang].format(internal_order_id=internal_order_id, amount=amount, currency=currency)
#         notification_for_admin_text = f'типа вернул {amount} за заказ {internal_order_id} ({backend_order_id}) пользователя {user_id}'
#     if status == 'Partial':
#
#         total_amount = full_order_info['total_amount']
#         quantity = full_order_info['quantity']
#
#         # TODO: хорошо бы remains тоже в бд держать
#         remains = int(order_status_info['remains'])
#
#         cost_per_one_execution = total_amount / quantity
#         amount = cost_per_one_execution * remains
#         internal_order_id = full_order_info['internal_order_id']
#         notification_for_admin_text = (f'Оформляю возврат за частично выполненный заказ:\n\n'
#                 f'Заказ: {internal_order_id} ({backend_order_id}), ID пользователя: {user_id}\n\n'
#                 f'Количество: {quantity}\n'
#                 f'На сумму: {total_amount}\n'
#                 f'Остаток: {remains} единиц\n'
#                 f'Цена одного выполнения: {cost_per_one_execution}\n\n'
#                 f'Возвращаю пользователю: {amount}')
#
#         notification_for_user_text = f'Заказ <b>{internal_order_id}</b> выполнен частично. Возвращено на баланс: {amount} {currency}'
#
#         await update_db(user_id, backend_order_id, internal_order_id, amount, status)
#     try:
#         if notification_for_admin_text:
#             await bot.send_message(config.ADMIN_ID, notification_for_admin_text)
#
#         if notification_for_user_text:
#             await bot.send_message(user_id, notification_for_user_text)
#     except Exception as e:
#         pass


async def return_money_for_canceled_or_partial_order(user_id: int, backend_order_id: str,
                                                     order_status_info: dict) -> bool:

    status = order_status_info.get('status')
    if status not in ('Canceled', 'Fail', 'Error', 'Partial'):
        return False
    currency = 'RUB'

    # 1. Получаем инфо о заказе
    full_order_info = await orders.get_order_info(user_id, backend_order_id, current_orders=True)
    print('Full order info: ', full_order_info)
    if not full_order_info:
        print('❌ Не найден заказ в текущих:', backend_order_id)
        # Если заказа нет в текущих, возможно он уже в архиве?
        # Проверяем архив, чтобы понять, нужно ли возвращать True для очистки
        archived_info = await orders.get_order_info(user_id, backend_order_id, current_orders=False)
        if archived_info:
            print('⚠️ Заказ уже в архиве, возврат не требуется:', backend_order_id)
            return True  # Заказ уже обработан и в архиве
        return False

    # Если деньги уже помечены как возвращенные в базе
    if full_order_info.get('is_money_returned'):
        print(f'⚠️ Деньги уже возвращены для заказа {backend_order_id}, пропускаю возврат.')
        return True  # Возвращаем True, чтобы главный цикл архивировал этот заказ

    internal_order_id = full_order_info.get('internal_order_id')
    print('✅ Рассчитываю сумму для возврата ', backend_order_id, 'internal_order_id:', internal_order_id)

    # 2. Рассчитываем сумму возврата
    amount = 0.0
    try:
        is_subscription = is_subscription_order(backend_order_id, full_order_info)
        if is_subscription:
            posts = full_order_info.get('subscription_posts')
            max_views = full_order_info.get('subscription_max')
            orders_count = usd.decimal_amount(order_status_info.get('orders_count'))
            if (type(posts) is not int or posts <= 0 or type(max_views) is not int or max_views <= 0
                    or orders_count != orders_count.to_integral_value() or not 0 <= orders_count <= posts):
                return False
            if orders_count and full_order_info.get('quantity') != posts * max_views:
                # Legacy average-priced subscriptions need actual provider charge reconciliation.
                return False
            total_amount = usd.decimal_amount(full_order_info.get('total_amount', 0))
            # The provider reports generated orders, but not their charge. Retain
            # the reserved maximum price for generated posts and refund unused posts.
            amount = float(usd.money_floor(total_amount * (posts - orders_count) / posts))
        elif status in ["Canceled", "Fail", "Error"]:
            amount = float(full_order_info.get('total_amount', 0))
        elif status == 'Partial':
            total_amount = usd.decimal_amount(full_order_info.get('total_amount', 0))
            quantity = int(full_order_info.get('quantity', 0))
            remains_value = usd.decimal_amount(order_status_info.get('remains'))
            if quantity <= 0 or remains_value != remains_value.to_integral_value() or not 0 <= remains_value <= quantity:
                return False
            amount = float(usd.money_floor(total_amount * remains_value / quantity))
    except (ValueError, TypeError, ZeroDivisionError) as e:
        print(f"❌ Ошибка расчета суммы для {backend_order_id}: {e}")
        return False

    if amount <= 0 and status in ["Canceled", "Fail", "Error"] and not is_subscription:
        print(f"⚠️ Сумма возврата 0 для заказа {backend_order_id}, статус {status}")
        # Если статус отменен, но сумма 0 — все равно архивируем
        return True

        # 3. Атомарное обновление баланса
    is_refunded = await update_db(user_id, backend_order_id, internal_order_id, amount, status)
    print(f'🔄 Попытка возврата {round(amount, 2)} RUB для заказа {backend_order_id} пользователю {user_id}. Результат: {is_refunded}')
    # Если возврат не прошел сейчас (например, конкурентный запрос уже изменил флаг)
    if not is_refunded:
        print('⚠️ Возврат не выполнен, возможно уже был обработан ранее для заказа', backend_order_id)
        # Проверяем еще раз: может флаг успел измениться?
        check_info = await orders.get_order_info(user_id, backend_order_id, current_orders=True)
        return check_info.get('is_money_returned', False) if check_info else True

    # 4. Уведомления (только если начисление произошло только что)
    try:
        lang = await users.get_user_lang(user_id) or 'ru'
        display_amount, currency = await usd.notification_amount(user_id, amount)
        if status in ["Canceled", "Fail", "Error"]:
            notification_for_user_text = messages.order_was_canceled[lang].format(
                internal_order_id=internal_order_id, amount=display_amount, currency=currency
            )
            admin_text = f'✅ Возврат {round(amount, 2)} RUB | ID: {backend_order_id} ({internal_order_id}) | User: {user_id}'
        else:
            notification_for_user_text = messages.partial_order_refund[lang].format(
                internal_order_id=internal_order_id, amount=display_amount, currency=currency)
            admin_text = f'⚠️ Частичный возврат {round(amount, 2)} RUB | ID: {backend_order_id} ({internal_order_id}) | User: {user_id}'

        await bot.send_message(config.ADMIN_ID, admin_text)
        await bot.send_message(user_id, notification_for_user_text)
    except Exception as e:
        print(f"📦 Ошибка отправки сообщения: {e}")

    return True


# async def update_db(user_id: int, backend_order_id: str, internal_order_id: str, amount: float, order_status: str):
#     meta = {
#         "order_id": backend_order_id,
#         "note": f"Refund for {order_status} order"}
#     try:
#         order_item = await orders_queue.get(internal_order_id)
#         order_item.order_status = OrderStatus.CANCELED if order_status == 'Canceled' else OrderStatus.PARTIAL
#         order_item.is_money_returned = True
#         await orders_queue.update(order_item)
#     except Exception:
#         pass
#
#     await orders.return_money_for_current_order(user_id, backend_order_id, amount)
#
#     user_balance = await users.get_balance(user_id)
#
#     transaction_item = TransactionItem(
#         user_id=user_id,
#         transaction_type=TransactionType.REFUND,
#         amount=amount,
#         balance_after=round((user_balance + amount), 2),
#         meta=meta
#     )
#     await transactions.save(transaction_item)


async def update_db(user_id: int, backend_order_id: str, internal_order_id: str, amount: float,
                    order_status: str) -> bool:
    balance_after = await orders.return_money_for_current_order(user_id, backend_order_id, amount)
    if balance_after is None:
        return False
    order_item = await orders_queue.get(internal_order_id)
    if order_item:
        order_item.order_status = OrderStatus.PARTIAL if order_status == 'Partial' else OrderStatus.CANCELED
        order_item.is_money_returned = True
        order_item.refund_state = 'done'
        order_item.refund_amount_rub = amount
        await orders_queue.update(order_item)
    return True

#
# async def update_db(user_id: int, backend_order_id: str, internal_order_id: str, amount: float, order_status: str):
#     meta = {
#         "order_id": backend_order_id,
#         "note": f"Refund for {order_status} order"
#     }
#
#     # 1. Обновляем статус заказа (тут можно оставить как есть)
#     try:
#         order_item = await orders_queue.get(internal_order_id)
#         if order_item:
#             order_item.order_status = OrderStatus.CANCELED if order_status == 'Canceled' else OrderStatus.PARTIAL
#             order_item.is_money_returned = True
#             await orders_queue.update(order_item)
#     except Exception:
#         pass
#
#     # 2. Возвращаем деньги и получаем ФИНАЛЬНЫЙ баланс из базы одним махом
#     actual_balance_after = await orders.return_money_for_current_order(user_id, backend_order_id, amount)
#
#     # Если actual_balance_after is None, значит возврат уже был обработан ранее (защита от дублей)
#     if actual_balance_after is not None:
#         transaction_item = TransactionItem(
#             user_id=user_id,
#             transaction_type=TransactionType.REFUND,
#             amount=amount,
#             balance_after=actual_balance_after,  # Используем точное число из БД
#             meta=meta
#         )
#         await transactions.save(transaction_item)
#     else:
#         print(f"⚠️ Попытка повторного возврата для заказа {backend_order_id} отклонена.")


# async def remove_orders_to_history_and_return_money_for_canceled_orders(user_id: int, _orders: dict):
#     for order_id, order_status_info in _orders.items():
#         status = order_status_info['status']
#
#         if status == 'Canceled' or status == 'Partial' or status == 'Fail':
#             await return_money_for_canceled_or_partial_order(user_id, order_id, order_status_info)
#
#         elif status == 'In progress' and status == 'Awaiting':
#             return
#
#         else:
#             await orders.move_orders_to_archive(user_id, order_id)
#             print('Moved order to archive:', order_id)

async def remove_orders_to_history_and_return_money_for_canceled_orders(user_id: int, _orders_info: dict):
    print(f'Пробую переместить заказы в архив и вернуть деньги при необходимости... Количество заказов {len(_orders_info)}')
    for order_id, order_status_info in _orders_info.items():
        status = order_status_info.get('status')

        # 1. Если заказ требует возврата денег
        if status in ['Canceled', 'Partial', 'Fail', 'Error']:
            print(f'🔄 Processing refund for order {order_id} with status {status}...')
            # Пытаемся вернуть деньги
            was_refunded = await return_money_for_canceled_or_partial_order(user_id, order_id, order_status_info)
            print(f'Result: {was_refunded}')
            # Если возврат прошел успешно (или если это дубликат, который уже был обработан)
            if was_refunded:
                await orders.move_orders_to_archive(user_id, order_id)
                print(f'✅ Order {order_id} refunded and moved to archive.')
            else:
                # Если возврат не прошел, МЫ НЕ АРХИВИРУЕМ, чтобы не потерять заказ
                print(f'❌ Order {order_id} NOT refunded. Keeping in current_orders for retry.')

        # 2. Активные заказы — пропускаем
        elif status in ['In progress', 'Awaiting', 'Pending', 'Processing']:
            continue

        # 3. Успешно завершенные — сразу в архив
        elif status == 'Completed':
            order_info = await orders.get_order_info(user_id, order_id, current_orders=True) or {}
            if is_subscription_order(order_id, order_info):
                try:
                    count = usd.decimal_amount(order_status_info.get('orders_count'))
                    posts = usd.decimal_amount(order_info.get('subscription_posts'))
                except ValueError:
                    continue
                if posts <= 0 or count != posts:
                    continue
            await orders.move_orders_to_archive(user_id, order_id)
            print(f'📦 Order {order_id} (Completed) moved to archive.')

# async def remove_orders_to_history_and_return_money_for_canceled_orders(user_id: int, backend_order_id: str, order_status_info: dict):
#
#     await return_money_for_canceled_or_partial_order(user_id, backend_order_id, order_status_info)
#
#     status = order_status_info['status']
#     if status != 'In progress' and status != 'Awaiting':
#         orders.move_orders_to_archive(user_id, backend_order_id)


# def update_order_status(user_id: int, backend_order_id: str, status: str):
#     status_mapping = {
#         'In progress': OrderStatus.IN_PROGRESS,
#         'Completed': OrderStatus.COMPLETED,
#         'Awaiting': OrderStatus.AWAITING,
#         'Canceled': OrderStatus.CANCELED,
#         'Fail': OrderStatus.FAIL,
#         'Partial': OrderStatus.PARTIAL
#
#     }
#     status: OrderStatus = status_mapping.get(status)
#
#     # Update in user's orders
#     orders.update_order_status(backend_order_id, status)
#
#     # Update in main orders queue
#     internal_order_id = orders.get_internal_order_id_by_backend_order_id(user_id, backend_order_id)
#     order_item = orders_queue.get(internal_order_id)
#     order_item.order_status = status
#     await orders_queue.update(order_item)


async def update_statuses(user_id: int, order_statuses: dict):
    status_mapping = {
        'In progress': OrderStatus.IN_PROGRESS,
        'Processing': OrderStatus.IN_PROGRESS,
        'Pending': OrderStatus.PENDING,
        'Completed': OrderStatus.COMPLETED,
        'Awaiting': OrderStatus.AWAITING,
        'Canceled': OrderStatus.CANCELED,
        'Fail': OrderStatus.FAIL,
        'Error': OrderStatus.FAIL,
        'Partial': OrderStatus.PARTIAL

    }

    for backend_order_id, order_status_info in order_statuses.items():
        raw_status = order_status_info.get('status')
        status = status_mapping.get(raw_status)
        if status is None:
            continue


        # Update in main orders queue
        internal_order_id = await orders.get_internal_order_id_by_backend_order_id(user_id, backend_order_id)
        print('internal_order_id:', internal_order_id, 'backend_order_id:', backend_order_id, 'status:', status)
        if internal_order_id:
            await orders_queue.update_status(internal_order_id, user_id, status)
        await orders.update_order_status(user_id, backend_order_id, status)
