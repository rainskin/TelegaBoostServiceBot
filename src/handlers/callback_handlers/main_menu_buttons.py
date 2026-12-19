from aiogram import types, F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from busines_logic.order_managment.handle_canceled_orders import \
    remove_orders_to_history_and_return_money_for_canceled_orders, update_statuses
from core.db import users, orders
from core.db.main_orders_queue import orders_queue
from core.localisation.texts import messages
from core.storage import storage
from enums.orders.service_type import ServiceType
from handlers.callback_handlers.orders_navigation_buttons import get_order_statuses_text, get_order_ids, try_get_orders
from loader import dp, bot
from utils import api, navigation
from utils.currencies import usd
from utils.api import get_order_statuses_for_order_records
from utils.keyboards import navigation_kb
from utils.keyboards.navigation_kb import cancel_order
from utils.methods import safe_delete_callback_message
from utils.states import ManageOrders


@dp.callback_query(F.data == 'current_orders')
async def _(query: types.CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id)
    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    not_accepted_orders = await orders.get_not_accepted_orders(user_id)
    if not_accepted_orders:
        await query.message.answer(messages.not_accepted_order[lang])
        for internal_order_id, _order_info in not_accepted_orders.items():
            print(internal_order_id)
            # заказы на звезды не отображаются
            try:
                order_item = await orders_queue.get(internal_order_id)
                if order_item.service_type == ServiceType.TG_STARS:
                    continue
                else:
                    print("hello")
            except Exception:
                pass

            url = _order_info.get('url')
            quantity = _order_info.get('quantity')
            currency, display_rate = await usd.display_context(user_id)
            total_amount = f"{usd.from_rub(_order_info.get('total_amount'), display_rate):.2f} {currency}"

            if _order_info.get('provider_service_type') == api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE:
                text = messages.not_accepted_subscription_order_status[lang].format(
                    order_id=internal_order_id,
                    url=url,
                    posts=_order_info.get('subscription_posts'),
                    min_views=_order_info.get('subscription_min'),
                    max_views=_order_info.get('subscription_max'),
                    quantity=quantity,
                    total_amount=total_amount,
                )
            else:
                text = messages.not_accepted_order_status[lang].format(order_id=internal_order_id, url=url,
                                                                       quantity=quantity, total_amount=total_amount)
            kb = cancel_order(lang, internal_order_id)
            await query.message.answer(text, reply_markup=kb.as_markup())

    current_orders = True
    _orders = await try_get_orders(user_id, lang, current_orders=current_orders)

    if not _orders:
        await query.answer()
        return
    order_ids = get_order_ids(_orders)

    if not order_ids:
        print('no order ids')
        await query.message.answer(messages.no_active_orders[lang],
                                   reply_markup=navigation_kb.orders(lang, current_orders=current_orders).as_markup())
        return

    print(len(order_ids))  # check amount of orders

    await query.answer()

    while order_ids:

        if len(order_ids) > 50:
            print('Получаю первую пачку заказов из 50 штук')
            current_batch = order_ids[:50]
            order_ids = order_ids[50:]
            order_ids_part = await get_orders_without_tg_stars_orders(current_batch)
            print('получил отфильтрованные заказы')
            if not order_ids_part:
                continue
        else:
            order_ids_part = await get_orders_without_tg_stars_orders(order_ids)
            if not order_ids_part:
                await query.message.answer(messages.no_active_orders[lang],
                                           reply_markup=navigation_kb.orders(lang,
                                                                             current_orders=current_orders).as_markup())
                return

            order_ids = []

        # Получаем текущие статусы заказов
        current_order_statuses = await get_order_statuses_for_order_records(
            {order_id: _orders[order_id] for order_id in order_ids_part if order_id in _orders}
        )
        print('Проверяю статусы')
        await update_statuses(user_id, current_order_statuses)
        await remove_orders_to_history_and_return_money_for_canceled_orders(user_id, current_order_statuses)

        await get_order_statuses_text(user_id, lang, order_ids_part, current_orders=current_orders)

        await storage.set_data(key, current_orders=current_orders, order_ids=order_ids_part)

    await state.set_state(ManageOrders.scroll_orders)


@dp.callback_query(F.data == 'archive_orders')
async def _(query: types.CallbackQuery, state: FSMContext):
    await query.answer('This action temporarily unavailable.')
    return
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id)
    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)

    current_orders = False
    _orders = await try_get_orders(user_id, lang, current_orders=current_orders)

    if not _orders:
        await query.message.answer(messages.no_history_of_orders[lang],
                                   reply_markup=navigation_kb.orders(lang, current_orders=current_orders).as_markup())
        return
    order_ids = get_order_ids(_orders)

    if not order_ids:
        await query.message.answer(messages.no_history_of_orders[lang],
                                   reply_markup=navigation_kb.orders(lang, current_orders=current_orders).as_markup())
        return

    order_ids = await get_orders_without_tg_stars_orders(order_ids)

    if not order_ids:
        await query.message.answer(messages.no_history_of_orders[lang],
                                   reply_markup=navigation_kb.orders(lang, current_orders=current_orders).as_markup())
        return

    await get_order_statuses_text(user_id, lang, order_ids, current_orders=current_orders)
    await state.set_state(ManageOrders.scroll_orders)
    await storage.set_data(key, current_orders=current_orders, order_ids=order_ids)
    await query.answer()


@dp.callback_query(F.data == 'new_order')
async def _(query: types.CallbackQuery):
    user_id = query.from_user.id
    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    await storage.delete_data(key)
    await navigation.get_categories(user_id)
    await query.answer()
    await safe_delete_callback_message(query)


@dp.callback_query(F.data == 'change_language')
async def _(query: types.CallbackQuery):
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id)

    await query.message.answer(messages.change_lang[lang], reply_markup=navigation_kb.select_lang().as_markup())
    await query.answer()
    await safe_delete_callback_message(query)


async def get_orders_without_tg_stars_orders(order_ids: list[str]):
    print('Filtering standard orders')
    for order_id in order_ids:
        try:
            order_item = await orders_queue.get(order_id)
            if order_item:
                service_type = order_item.service_type
                if service_type == ServiceType.TG_STARS:
                    order_ids.remove(order_item.internal_order_id)

        except Exception:
            continue

    return order_ids

