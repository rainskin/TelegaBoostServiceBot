from aiogram import types, F
from aiogram.enums import ContentType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from busines_logic.process_orders.standard_order import (
    get_amount_by_rate_and_quantity, calculate_subscription_quantity,
)
from core.db import users
from core.localisation.texts import messages
from core.storage import storage
from handlers.new_order.quote import build_price_quote, get_draft, get_subscription_selection
from loader import dp, bot
from utils import states, api
from utils.currencies import usd
from utils.keyboards import navigation_kb


@dp.message(F.content_type == ContentType.TEXT, ~F.successful_payment, states.NewOrder.choosing_quantity)
async def _(msg: types.Message, state: FSMContext):
    user_id = msg.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    chat_id = msg.chat.id
    key = StorageKey(bot.id, chat_id, user_id)
    data = await storage.get_data(key)
    draft = get_draft(data, api.DEFAULT_PROVIDER_SERVICE_TYPE)
    if not draft:
        await msg.answer(messages.action_is_not_available[lang])
        return
    min_value = draft['min_value']
    max_value = draft['max_value']
    service_msg_ids: list = data['service_msg_ids']

    try:
        value = int(msg.text)
    except ValueError as e:
        service_msg = await msg.answer(
            messages.value_is_not_number[lang].format(min_value=min_value, max_value=max_value))
        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, service_msg_ids=service_msg_ids)
        return

    if not is_valid_quantity(value, min_value, max_value):

        service_msg = await msg.answer(messages.wrong_quantity[lang].format(min_value=min_value, max_value=max_value))
        service_msg_ids.append(service_msg.message_id)

    else:
        try:
            quote = build_price_quote(draft, quantity=value)
        except ValueError:
            await msg.answer(messages.action_is_not_available[lang])
            return
        currency, display_rate = await usd.display_context(user_id)
        service_msg = await msg.answer(messages.valid_quantity[lang].format(total_cost=usd.price_from_rub(quote['total_amount'], display_rate), currency=currency),
                                       reply_markup=navigation_kb.order_navigation(lang).as_markup())
        if service_msg_ids:
            await bot.delete_messages(chat_id, service_msg_ids)
            service_msg_ids = []

        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, price_quote=dict(quote, quantity_message_id=service_msg.message_id),
                                  order_confirmation=None)

    await storage.update_data(key, service_msg_ids=service_msg_ids)


def is_valid_quantity(value: int, min_value: int, max_value: int):
    return min_value <= value <= max_value


@dp.message(F.content_type == ContentType.TEXT, ~F.successful_payment, states.NewOrder.choosing_subscription_posts)
async def _(msg: types.Message, state: FSMContext):
    user_id = msg.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    chat_id = msg.chat.id
    key = StorageKey(bot.id, chat_id, user_id)
    data = await storage.get_data(key)
    draft = get_draft(data, api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE)
    if not draft:
        await msg.answer(messages.action_is_not_available[lang])
        return
    service_msg_ids: list = data['service_msg_ids']
    subscription_posts_min = draft['subscription_posts_min']

    try:
        posts = int(msg.text)
    except ValueError:
        service_msg = await msg.answer(
            messages.subscription_posts_is_not_number[lang].format(min_value=subscription_posts_min)
        )
        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, service_msg_ids=service_msg_ids)
        return

    if posts < subscription_posts_min:
        service_msg = await msg.answer(
            messages.wrong_subscription_posts[lang].format(min_value=subscription_posts_min)
        )
        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, service_msg_ids=service_msg_ids)
        return

    service_msg = await msg.answer(messages.ask_subscription_min[lang].format(min_value=draft['min_value']))
    service_msg_ids.append(service_msg.message_id)
    await storage.update_data(key, subscription_selection={'draft_id': draft['draft_id'], 'subscription_posts': posts},
                              price_quote=None, order_confirmation=None, service_msg_ids=service_msg_ids)
    await state.set_state(states.NewOrder.choosing_subscription_min)


@dp.message(F.content_type == ContentType.TEXT, ~F.successful_payment, states.NewOrder.choosing_subscription_min)
async def _(msg: types.Message, state: FSMContext):
    user_id = msg.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    chat_id = msg.chat.id
    key = StorageKey(bot.id, chat_id, user_id)
    data = await storage.get_data(key)
    draft = get_draft(data, api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE)
    selection = get_subscription_selection(data, draft) if draft else None
    if not selection:
        await msg.answer(messages.action_is_not_available[lang])
        return
    service_msg_ids: list = data['service_msg_ids']
    min_value = draft['min_value']

    try:
        subscription_min = int(msg.text)
    except ValueError:
        service_msg = await msg.answer(messages.subscription_min_is_not_number[lang].format(min_value=min_value))
        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, service_msg_ids=service_msg_ids)
        return

    if subscription_min < min_value:
        service_msg = await msg.answer(messages.wrong_subscription_min[lang].format(min_value=min_value))
        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, service_msg_ids=service_msg_ids)
        return

    service_msg = await msg.answer(messages.ask_subscription_max[lang].format(max_value=draft['max_value']))
    service_msg_ids.append(service_msg.message_id)
    await storage.update_data(key, subscription_selection=dict(selection, subscription_min=subscription_min),
                              price_quote=None, order_confirmation=None, service_msg_ids=service_msg_ids)
    await state.set_state(states.NewOrder.choosing_subscription_max)


@dp.message(F.content_type == ContentType.TEXT, ~F.successful_payment, states.NewOrder.choosing_subscription_max)
async def _(msg: types.Message, state: FSMContext):
    user_id = msg.from_user.id
    lang = await users.get_user_lang(user_id) or 'ru'
    chat_id = msg.chat.id
    key = StorageKey(bot.id, chat_id, user_id)
    data = await storage.get_data(key)
    draft = get_draft(data, api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE)
    selection = get_subscription_selection(data, draft) if draft else None
    if not selection or 'subscription_min' not in selection:
        await msg.answer(messages.action_is_not_available[lang])
        return
    service_msg_ids: list = data['service_msg_ids']
    max_value = draft['max_value']
    subscription_min = selection['subscription_min']

    try:
        subscription_max = int(msg.text)
    except ValueError:
        service_msg = await msg.answer(messages.subscription_max_is_not_number[lang].format(max_value=max_value))
        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, service_msg_ids=service_msg_ids)
        return

    if subscription_max > max_value:
        service_msg = await msg.answer(messages.wrong_subscription_max[lang].format(max_value=max_value))
        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, service_msg_ids=service_msg_ids)
        return

    if subscription_min >= subscription_max:
        service_msg = await msg.answer(messages.subscription_min_greater_than_max[lang])
        service_msg_ids.append(service_msg.message_id)
        await storage.update_data(key, service_msg_ids=service_msg_ids)
        return

    subscription_posts = selection['subscription_posts']
    try:
        quote = build_price_quote(draft, subscription_posts=subscription_posts,
                                  subscription_min=subscription_min, subscription_max=subscription_max)
    except ValueError:
        await msg.answer(messages.action_is_not_available[lang])
        return
    currency, display_rate = await usd.display_context(user_id)

    service_msg = await msg.answer(
        messages.valid_subscription_quantity[lang].format(
            posts=subscription_posts,
            min_views=subscription_min,
            max_views=subscription_max,
            quantity=quote['quantity'],
            total_cost=usd.price_from_rub(quote['total_amount'], display_rate),
            currency=currency,
        ),
        reply_markup=navigation_kb.order_navigation(lang).as_markup(),
    )
    if service_msg_ids:
        await bot.delete_messages(chat_id, service_msg_ids)
        service_msg_ids = []

    service_msg_ids.append(service_msg.message_id)
    await storage.update_data(
        key,
        price_quote=dict(quote, quantity_message_id=service_msg.message_id),
        order_confirmation=None,
        service_msg_ids=service_msg_ids,
    )
