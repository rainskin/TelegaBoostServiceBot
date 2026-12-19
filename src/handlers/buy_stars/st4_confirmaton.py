from aiogram import F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from core.db import users
from core.db.models.order_item import OrderItem
from core.localisation.texts import unpaid_order_summary, messages
from core.localisation.texts.buttons import buy_stars_button
from core.storage import storage
from enums.orders.service_type import ServiceType
from handlers.buy_stars.st3_username_selection import get_stars_confirmation
from handlers.new_order.create import save_unpaid_order
from handlers.new_order.st4_make_order import get_internal_order_id
from loader import bot, dp
from utils import states
from utils.currencies import usd
from utils.callback_templates import balance_recharge_template
from utils.keyboards import unpaid_orders
from utils.methods import delete_messages
from utils.navigation import return_to_menu


@dp.callback_query(F.data == 'yes', states.BuyStars.confirmation)
async def confirm_stars_order(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    chat_id = query.message.chat.id
    lang = await users.get_user_lang(user_id) or 'ru'
    key = StorageKey(bot.id, chat_id, user_id)
    data = await storage.get_data(key)
    quote = get_stars_confirmation(data, query.message.message_id)
    if not quote:
        await query.answer(messages.action_is_not_available[lang], show_alert=True)
        return

    msgs_to_delete = data.get('msgs_to_delete', [])
    internal_order_id = await get_internal_order_id(user_id)


    order_item = OrderItem(
        internal_order_id=internal_order_id,
        user_id=user_id,
        service_type=ServiceType.TG_STARS,
        service_id=None,
        service_name='⭐ Telegram Stars',
        url=quote['recipient'],
        quantity=quote['quantity'],
        amount_without_commission=quote['amount_without_commission'],
        total_amount=quote['total_amount'],
        profit=quote['profit']
    )

    await save_unpaid_order(order_item)
    await state.set_state(None)
    await storage.reset_data(key)

    currency, display_rate = await usd.display_context(user_id)
    order_summary_text = unpaid_order_summary.TG_STARS_ORDER[lang].format(internal_order_id=internal_order_id,
                                                                          service_name=order_item.service_name,
                                                                          quantity=order_item.quantity,
                                                                          username=order_item.url,
                                                                          total_amount=usd.price_from_rub(order_item.total_amount, display_rate),
                                                                          currency=currency)
    kb = unpaid_orders.get_keyboard(lang, internal_order_id)
    await query.message.answer(order_summary_text, reply_markup=kb.as_markup())
    await query.answer()

    await delete_messages(chat_id, msgs_to_delete)

@dp.callback_query(F.data == 'no', states.BuyStars.confirmation)
async def reject_stars_order(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage) or query.data is None:
        await query.answer()
        return
    user_id = query.from_user.id
    chat_id = query.message.chat.id
    lang = await users.get_user_lang(user_id) or 'ru'
    key = StorageKey(bot.id, chat_id, user_id)
    data = await storage.get_data(key)
    if not get_stars_confirmation(data, query.message.message_id):
        await query.answer(messages.action_is_not_available[lang], show_alert=True)
        return
    msgs_to_delete = data.get('msgs_to_delete', [])

    await query.answer(messages.cancel_action[lang])
    await delete_messages(chat_id, msgs_to_delete)
    await return_to_menu(user_id, state)
