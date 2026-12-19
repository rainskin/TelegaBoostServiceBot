from html import escape

from aiogram import F, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from core.db import users
from core.localisation.texts import messages
from core.storage import storage
from handlers.new_order.quote import get_price_quote
from loader import dp, bot
from utils import api
from utils.currencies import usd
from utils.keyboards import navigation_kb
from utils.states import NewOrder


@dp.callback_query(F.data == 'to_continue', NewOrder.choosing_subscription_max)
@dp.callback_query(F.data == 'to_continue', NewOrder.choosing_quantity)
async def _(query: types.CallbackQuery, state: FSMContext):
    if query.message is None or isinstance(query.message, types.InaccessibleMessage):
        await query.answer()
        return
    user_id = query.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    chat_id = query.message.chat.id
    key = StorageKey(bot.id, chat_id, user_id)
    data = await storage.get_data(key)
    quote = get_price_quote(data)
    if not quote or quote['quantity_message_id'] != query.message.message_id:
        await query.answer(messages.action_is_not_available[lang], show_alert=True)
        return
    service_msg_ids: list = data['service_msg_ids']

    await query.answer()
    msg = await query.message.answer(messages.ask_url[lang])
    service_msg_ids.append(msg.message_id)
    await storage.update_data(key, service_msg_ids=service_msg_ids)
    await state.set_state(NewOrder.waiting_for_url)
    await query.message.delete()


@dp.message(~F.successful_payment, NewOrder.waiting_for_url)
async def _(msg: types.Message, state: FSMContext):
    user_id = msg.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    currency, display_rate = await usd.display_context(user_id)
    chat_id = msg.chat.id
    key = StorageKey(bot.id, chat_id, user_id)
    data = await storage.get_data(key)
    quote = get_price_quote(data)
    if not quote:
        await msg.answer(messages.action_is_not_available[lang])
        return
    service_msg_ids: list = data['service_msg_ids']

    entities = msg.entities or msg.caption_entities or []
    text = msg.text or msg.caption
    url = _get_url_from_text(text, entities)

    if not url:
        service_msg = await msg.answer(messages.incorrect_url[lang])
        service_msg_ids.append(service_msg.message_id)
        return

    url = url[0]  # first value

    quantity = quote['quantity']
    total_amount = quote['total_amount']

    if quote['provider_service_type'] == api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE:
        msg_text = messages.correct_subscription_url[lang].format(
            url=escape(url),
            posts=quote['subscription_posts'],
            min_views=quote['subscription_min'],
            max_views=quote['subscription_max'],
            quantity=quantity,
            total_amount=usd.price_from_rub(total_amount, display_rate),
            currency=currency,
        )
    else:
        msg_text = messages.correct_url[lang].format(url=escape(url), quantity=quantity, total_amount=usd.price_from_rub(total_amount, display_rate),
                                                     currency=currency)

    # await state.set_state(NewOrder.check_details)
    service_msg = await msg.answer(msg_text,
                                   reply_markup=navigation_kb.order_navigation(lang, make_order_btn=True).as_markup())
    service_msg_ids.append(service_msg.message_id)
    await storage.update_data(key, service_msg_ids=service_msg_ids, order_confirmation={
        'price_quote': quote,
        'url': url,
        'confirmation_message_id': service_msg.message_id,
    })


def _get_url_from_text(text, entities) -> list | None:
    """
    return first correct url (url type) or []
    """
    url = []
    if not text:
        return url
    for entity in entities:
        if entity.type == 'url':
            url.append(text[entity.offset:entity.offset + entity.length])

    return url
