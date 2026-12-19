import asyncio
import html
import traceback

import config
from busines_logic.process_orders.standard_order import process_standard_order, OrderProcessingAlreadyLoggedError
from busines_logic.process_orders.tg_stars_order import process_tg_stars_order, get_ton_balance
from core.db import admin, users
from core.db import orders as orders_db
from core.db.models.order_item import OrderItem
from core.localisation.texts import messages
from enums.orders.order_status import OrderStatus
from enums.orders.service_type import ServiceType
from loader import bot
from utils import api
from utils.keyboards import navigation_kb


async def try_get_orders_for_execution() -> dict | None:
    # orders_to_execution = admin.get_orders_for_execution()
    # if orders_to_execution:
    #     return orders_to_execution

    orders_queue = await admin.get_orders_queue()
    if orders_queue:
        await admin.move_orders_to_execution_queue(orders_queue)

    orders_to_execution = await admin.get_orders_for_execution()
    if not orders_to_execution:
        return None

    return orders_to_execution


def get_total_amount(orders: dict) -> float:
    total_amount = 0.0
    for order_info in orders.values():
        total_amount += order_info.get('amount_without_commission')
    return total_amount


def get_summary_text(orders: dict, available_balance: float) -> str:
    total_amount = 0
    total_spent_by_users = 0.0
    total_profit = 0.0
    total_orders = 0

    for order_id, order_info in orders.items():
        total_amount += order_info['amount_without_commission']
        total_spent_by_users += order_info['total_amount']
        total_profit += order_info['profit']
        total_orders += 1

    text = (f'<b>Текущая очередь заказов</b>\n\n'
            f'<b>Всего заказов:</b> {total_orders}\n'
            f'<b>Текущий баланс:</b> {available_balance}\n'
            f'<b>Для оплаты необходимо:</b> {round(total_amount, 2)}\n'
            f'<b>Потрачено пользователями:</b> {total_spent_by_users:.2f}\n'
            f'<b>Прибыль:</b> {round(total_profit, 2)}')

    return text


# async def create_order(internal_order_id: str, order_info: dict):
#     quantity = order_info['quantity']
#     service_id = order_info['service_id']
#     user_id = order_info['user_id']
#     url = order_info['url']
#     platform = users.get_user_platform(user_id)
#
#     default_datetime_format = '%d-%m-%Y %H:%M'
#     current_datetime = datetime.datetime.now().strftime(default_datetime_format)
#     order_info['execution_date'] = current_datetime
#     order_info['internal_order_id'] = internal_order_id
#
#     order_id = await api.create_new_order(user_id, service_id, url, quantity)
#     orders_db.new_order(user_id, platform, order_id, order_info)
#
#     return order_id
#


async def send_notification_to_user(user_id, internal_order_id):
    lang = await users.get_user_lang(user_id)
    text = messages.take_order_into_work[lang].format(internal_order_id=internal_order_id)
    await bot.send_message(user_id, text)


# async def take_orders_into_work(orders: dict):
#     count = 0
#     non_active_users_number = 0
#     total_amount = 0.0
#     available_balance = await api.get_account_balance()
#     for internal_order_id, order_info in orders.items():
#         user_id = order_info.get('user_id')
#         amount = order_info.get('amount_without_commission')
#
#         order_id = await create_order(internal_order_id, order_info)
#
#         admin.remove_order_from_execution_queue(internal_order_id)
#         orders_db.remove_not_accepted_order(user_id, internal_order_id)
#
#         try:
#             await send_notification_to_user(user_id, order_id)
#         except Exception as e:
#             non_active_users_number += 1
#             print(f"Error sending notification to user {user_id}: {e}")
#         count += 1
#         total_amount += amount
#
#     non_active_users_stats_text = f'Заблокировали бота: {non_active_users_number}' if non_active_users_number > 0 else ''
#     text = f'Оформил {count} заказ(ов)\n\n{non_active_users_stats_text}\n\nПредполагаемый остаток на балансе:{available_balance-total_amount}'
#     await send_report_to_admin(text)


async def take_orders_into_work(orders: dict):
    count = 0
    non_active_users_number = 0
    total_amount_without_commission = 0.0
    spend_by_users = 0.0
    profit = 0.0

    for internal_order_id, order_info in orders.items():
        print(f"[take_into_work] Start processing order: {internal_order_id}")

        try:
            service_type = ServiceType(order_info.get('service_type', ServiceType.STANDARD))

            order_item = OrderItem(
                internal_order_id=internal_order_id,
                user_id=order_info.get('user_id'),
                service_type=service_type,
                url=order_info.get('url'),
                quantity=order_info.get('quantity'),
                amount_without_commission=order_info.get('amount_without_commission'),
                total_amount=order_info.get('total_amount'),
                profit=order_info.get('profit'),
                creation_date=order_info.get('creation_date'),
                updated_at=order_info.get('updated_at'),
                service_id=order_info.get('service_id'),
                service_name=order_info.get('service_name'),
                provider_service_type=order_info.get('provider_service_type'),
                provider_http_status=order_info.get('provider_http_status'),
                provider_error_message=order_info.get('provider_error_message'),
                subscription_posts=order_info.get('subscription_posts'),
                subscription_min=order_info.get('subscription_min'),
                subscription_max=order_info.get('subscription_max'),
                canceling_is_available=order_info.get('canceling_is_available'),
                order_status=order_info.get('order_status', OrderStatus.PENDING),
                payment_started=order_info.get('payment_started', False),
                provider_submission_state=order_info.get('provider_submission_state'),
                deleted=order_info.get('deleted'),
            )

            if ServiceType(order_item.service_type) == ServiceType.TG_STARS:
                try:
                    if not await process_tg_stars_order(order_item):
                        continue
                    current_balance = await get_ton_balance()
                    text = ("<b>New #Telegram_Stars_Order</b>\n"
                            f"Текущий баланс кошелька {current_balance} TON")
                    await send_report_to_admin(text)
                    print(f"[take_into_work] Telegram Stars order is processed: {internal_order_id}")
                except Exception as e:
                    await send_report_to_admin(
                        f"⚠ <b>ОШИБКА при покупке телеграм звезд:</b>\n"
                        f"order={internal_order_id}\n{e}"
                    )
                    continue

            elif ServiceType(order_item.service_type) == ServiceType.STANDARD:
                try:
                    if not await process_standard_order(order_item):
                        continue
                    print(f"[take_into_work] Standard order sent to backend: {internal_order_id}")
                except api.ProviderOrderCreateError as e:
                    order_item.provider_http_status = e.status_code
                    order_item.provider_error_message = e.provider_message
                    await send_provider_rejection_to_admin(order_item, e)
                    continue
                except OrderProcessingAlreadyLoggedError:
                    continue
                except Exception as e:
                    await send_report_to_admin(
                        f"⚠ Ошибка оформления стандартного заказа {internal_order_id}: {e}"
                    )
                    continue

                try:
                    await send_notification_to_user(order_item.user_id, order_item.internal_order_id)
                except Exception as e:
                    non_active_users_number += 1
                    print(
                        f"[take_into_work] Notification error for user={order_item.user_id}, "
                        f"order={internal_order_id}: {e}"
                    )
            else:
                print(f"Unknown service type for order {internal_order_id}, skipping...")
                continue

            count += 1
            spend_by_users += order_item.total_amount
            profit += order_item.profit
            total_amount_without_commission += order_item.amount_without_commission
            print(f"[take_into_work] Order processed successfully: {internal_order_id}")

        except Exception as e:
            print(f"[take_into_work] Unexpected error for order {internal_order_id}: {e}")
            print(traceback.format_exc())
            continue

    non_active_users_stats_text = (f'Заблокировали бота: '
                                   f'{non_active_users_number}') if non_active_users_number > 0 else ''
    if count <= 0:
        return

    available_balance = await api.get_account_balance()
    text = (f'Оформил {count} заказ(ов)\n\n'
            f'Потрачено пользователями: {spend_by_users:.2f}\n'
            f'Прибыль: {round(profit, 2)}\n\n'
            f'Доступный баланс: {round((available_balance - total_amount_without_commission), 2)}\n\n'
            f'{non_active_users_stats_text}')

    await send_report_to_admin(text)


async def send_report_to_admin(text):
    try:
        await bot.send_message(config.ADMIN_ID, text)
    except Exception as e:
        # Не роняем фоновый воркер, если Telegram API временно недоступен.
        print(f"[take_into_work] Failed to send admin report: {e}")


async def send_provider_rejection_to_admin(order_item: OrderItem, error: api.ProviderOrderCreateError):
    message = (
        f"⚠ <b>Провайдер отклонил заказ {order_item.internal_order_id}</b>\n\n"
        f"<b>Пояснение:</b> {html.escape(error.provider_message)}\n"
        f"<b>HTTP status:</b> {error.status_code}\n"
        f"<b>URL:</b> {html.escape(error.request_url_redacted)}\n"
        f"<b>Content-Type:</b> {html.escape(error.content_type or 'unknown')}\n\n"
        f"<b>Response body:</b>\n<pre>{html.escape(error.formatted_body)}</pre>"
    )
    keyboard = (navigation_kb.admin_cancel_broken_order('ru', order_item.internal_order_id).as_markup()
                if order_item.provider_submission_state != 'unknown' else None)

    try:
        await bot.send_message(config.ADMIN_ID, message, reply_markup=keyboard)
    except Exception as exc:
        print(f"[take_into_work] Failed to send provider rejection admin report: {exc}")


async def try_take_orders_into_work():
    orders = await try_get_orders_for_execution()
    if not orders:
        return

    print(f"[take_into_work] Orders fetched for execution: {len(orders)}")

    # text = get_summary_text(orders, available_balance)
    # await send_report_to_admin(text)

    # total_amount = get_total_amount(orders)
    # available_balance = await api.get_account_balance()
    #
    # if total_amount > available_balance:
    #     text = (f'<b>Недостаточно средств для оформления заказов.</b>\n'
    #             f'Текущий баланс: <b>{available_balance:.2f} руб.</b>\n'
    #             f'Необходимо пополнить счет еще минимум на <b>{round((total_amount - available_balance), 2)} руб.</b>')
    #     await send_report_to_admin(text)
    #     return

    # Если достаточно средств, то берем заказы в работу
    await take_orders_into_work(orders)


async def try_take_orders_into_work_repeatedly(cooldown: int = 60):
    while True:
        try:
            await try_take_orders_into_work()
        except Exception as e:
            print(f"[take_into_work] Worker iteration failed: {e}")
            print(traceback.format_exc())

        await asyncio.sleep(cooldown)
