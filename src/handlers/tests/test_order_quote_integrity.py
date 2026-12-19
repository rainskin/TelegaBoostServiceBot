from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from busines_logic.process_orders import standard_order
from core.db.models.order_item import OrderItem
from enums.orders.service_type import ServiceType
from handlers.buy_stars import st3_username_selection, st4_confirmaton
from handlers.new_order import st3_url_input, st4_make_order
from handlers.new_order.quote import build_price_quote


def standard_draft(subscription=False):
    return {
        'draft_id': 'standard-draft',
        'service_type': ServiceType.STANDARD.value,
        'service_id': '262' if subscription else '1',
        'service_name': 'Test service',
        'provider_service_type': 'Subscriptions' if subscription else 'Default',
        'subscription_posts_min': 3 if subscription else 1,
        'old_rate': 50,
        'rate': 100,
        'min_value': 10,
        'max_value': 1000,
        'canceling_is_available': False,
    }


def standard_data(subscription=False):
    draft = standard_draft(subscription)
    data = {'order_draft': draft, 'service_msg_ids': []}
    if subscription:
        data['subscription_selection'] = {
            'draft_id': draft['draft_id'], 'subscription_posts': 3, 'subscription_min': 100,
        }
        quote = build_price_quote(draft, subscription_posts=3, subscription_min=100, subscription_max=200)
    else:
        quote = build_price_quote(draft, quantity=100)
    data['price_quote'] = dict(quote, quantity_message_id=100)
    data['order_confirmation'] = {
        'price_quote': deepcopy(data['price_quote']),
        'url': 'https://target.example/test',
        'confirmation_message_id': 200,
    }
    return data


def test_subscription_reserves_each_maximum_post_rounded_up():
    draft = dict(standard_draft(subscription=True), rate=1.1, old_rate=0.51)

    quote = build_price_quote(draft, subscription_posts=3, subscription_min=10, subscription_max=11)

    assert quote['quantity'] == 33
    assert quote['total_amount'] == 0.06
    assert quote['amount_without_commission'] == 0.03
    assert quote['profit'] == 0.03
    assert standard_order.get_amount_by_rate_and_quantity(draft['old_rate'], quote['quantity']) == 0.02


def test_subscription_amount_rejects_a_total_above_the_money_bound():
    with pytest.raises(ValueError):
        standard_order.get_subscription_amount_by_rate(1000000000000, 1000, 2)


@pytest.mark.asyncio
async def test_current_subscription_cost_checks_per_post_rounding(monkeypatch):
    order_item = OrderItem(
        internal_order_id='42_N003', user_id=42, service_id=262, service_type=ServiceType.STANDARD,
        provider_service_type='Subscriptions', subscription_posts=3, subscription_min=10, subscription_max=11,
        url='https://target.example/test', quantity=33, amount_without_commission=0.02, total_amount=0.02, profit=0,
    )
    monkeypatch.setattr(standard_order.api, 'get_service', AsyncMock(return_value={
        'service': 262, 'type': 'Subscriptions', 'rate': 0.51, 'min': 10, 'max': 1000,
    }))

    with pytest.raises(standard_order.OrderQuoteExpiredError, match='exceeds the paid amount'):
        await standard_order.get_current_provider_cost(order_item)


def stars_data():
    selection = {'draft_id': 'stars-draft', 'quantity': 100}
    quote = st3_username_selection.build_stars_quote(selection, 'valid_name', 2, 80)
    return {
        'stars_draft_id': 'stars-draft',
        'stars_selection': selection,
        'stars_confirmation': dict(quote, confirmation_message_id=200),
        'msgs_to_delete': [],
    }


def install_confirmation_mocks(monkeypatch, module, data):
    monkeypatch.setattr(module.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(module.usd, 'display_context', AsyncMock(return_value=('RUB', 1)))
    monkeypatch.setattr(module.storage, 'get_data', AsyncMock(return_value=data))
    monkeypatch.setattr(module.storage, 'reset_data', AsyncMock())
    monkeypatch.setattr(module, 'get_internal_order_id', AsyncMock(return_value='42_N100'))
    save = AsyncMock()
    monkeypatch.setattr(module, 'save_unpaid_order', save)
    monkeypatch.setattr(module, 'delete_messages', AsyncMock())
    query = SimpleNamespace(
        message=SimpleNamespace(chat=SimpleNamespace(id=42), message_id=200, answer=AsyncMock()),
        from_user=SimpleNamespace(id=42), data='make_order', answer=AsyncMock(),
    )
    return query, save


@pytest.mark.asyncio
@pytest.mark.parametrize('subscription', [False, True])
async def test_standard_confirmation_ignores_unrelated_flat_draft_fields(monkeypatch, subscription):
    data = standard_data(subscription)
    data.update(service_id='999', quantity=1000000, total_amount=0.01, subscription_max=30000,
                url='https://wrong.example')
    query, save = install_confirmation_mocks(monkeypatch, st4_make_order, data)
    state = AsyncMock()

    await st4_make_order._(query, state)

    saved = save.call_args.args[0]
    quote = data['price_quote']
    assert saved.service_id == int(quote['service_id'])
    assert saved.quantity == quote['quantity']
    assert saved.total_amount == quote['total_amount']
    assert saved.amount_without_commission == quote['amount_without_commission']
    assert saved.profit == quote['profit']
    assert saved.subscription_max == quote['subscription_max']
    assert saved.url == data['order_confirmation']['url']
    if subscription:
        assert saved.quantity == 600
        assert saved.total_amount == 60
    state.set_state.assert_awaited_once_with(None)


@pytest.mark.asyncio
@pytest.mark.parametrize('subscription', [False, True])
@pytest.mark.parametrize('mismatch', ['draft', 'price', 'quantity'])
async def test_standard_confirmation_rejects_cross_draft_or_changed_quote(monkeypatch, subscription, mismatch):
    data = standard_data(subscription)
    if mismatch == 'draft':
        data['order_draft'] = dict(data['order_draft'], draft_id='new-draft', service_id='3')
    elif mismatch == 'price':
        data['price_quote']['total_amount'] = 0.01
        data['order_confirmation']['price_quote']['total_amount'] = 0.01
    else:
        data['price_quote']['quantity'] += 100
        data['order_confirmation']['price_quote']['quantity'] += 100
    query, save = install_confirmation_mocks(monkeypatch, st4_make_order, data)

    await st4_make_order._(query, AsyncMock())

    save.assert_not_awaited()
    st4_make_order.get_internal_order_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_selection_from_another_draft_cannot_be_confirmed(monkeypatch):
    data = standard_data(True)
    data['subscription_selection']['draft_id'] = 'new-draft'
    query, save = install_confirmation_mocks(monkeypatch, st4_make_order, data)

    await st4_make_order._(query, AsyncMock())

    save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('subscription', [False, True])
async def test_url_confirmation_binds_the_displayed_quantity_quote(monkeypatch, subscription):
    data = standard_data(subscription)
    monkeypatch.setattr(st3_url_input.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(st3_url_input.usd, 'display_context', AsyncMock(return_value=('USD', 10)))
    monkeypatch.setattr(st3_url_input.storage, 'get_data', AsyncMock(return_value=data))
    update = AsyncMock()
    monkeypatch.setattr(st3_url_input.storage, 'update_data', update)
    url = 'https://target.example/next'
    msg = SimpleNamespace(chat=SimpleNamespace(id=42), from_user=SimpleNamespace(id=42),
                          text=url, caption=None, entities=[SimpleNamespace(type='url', offset=0, length=len(url))],
                          answer=AsyncMock(return_value=SimpleNamespace(message_id=201)))

    await st3_url_input._(msg, AsyncMock())

    confirmation = update.call_args.kwargs['order_confirmation']
    assert confirmation == {'price_quote': data['price_quote'], 'url': url, 'confirmation_message_id': 201}
    assert 'USD' in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_stale_url_handler_writes_cannot_bind_new_service_draft(monkeypatch):
    data = standard_data()
    data.pop('order_confirmation')

    async def read(*args):
        return deepcopy(data)

    async def update(key, **changes):
        data.update(deepcopy(changes))

    async def answer(*args, **kwargs):
        data.clear()
        data.update(standard_data(subscription=True))
        data.pop('order_confirmation')
        return SimpleNamespace(message_id=200)

    monkeypatch.setattr(st3_url_input.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(st3_url_input.usd, 'display_context', AsyncMock(return_value=('RUB', 1)))
    monkeypatch.setattr(st3_url_input.storage, 'get_data', read)
    monkeypatch.setattr(st3_url_input.storage, 'update_data', update)
    url = 'https://target.example/next'
    msg = SimpleNamespace(chat=SimpleNamespace(id=42), from_user=SimpleNamespace(id=42),
                          text=url, caption=None, entities=[SimpleNamespace(type='url', offset=0, length=len(url))],
                          answer=answer)

    await st3_url_input._(msg, AsyncMock())

    assert data['price_quote']['service_id'] == '262'
    assert data['order_confirmation']['price_quote']['service_id'] == '1'
    query, save = install_confirmation_mocks(monkeypatch, st4_make_order, data)
    await st4_make_order._(query, AsyncMock())
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_stars_confirmation_uses_bound_quantity_recipient_and_price(monkeypatch):
    data = stars_data()
    data.update(quantity=1000000, total_amount=0.01, recipient='wrong_name')
    query, save = install_confirmation_mocks(monkeypatch, st4_confirmaton, data)
    query.data = 'yes'
    state = AsyncMock()

    await st4_confirmaton.confirm_stars_order(query, state)

    saved = save.call_args.args[0]
    assert saved.service_type == ServiceType.TG_STARS
    assert saved.url == 'valid_name'
    assert saved.quantity == 100
    assert saved.total_amount == 200
    assert saved.amount_without_commission == 152
    assert saved.profit == 48
    state.set_state.assert_awaited_once_with(None)


@pytest.mark.asyncio
@pytest.mark.parametrize('mismatch', ['draft', 'quantity', 'total_amount', 'profit'])
async def test_stars_confirmation_rejects_mixed_or_inconsistent_snapshot(monkeypatch, mismatch):
    data = stars_data()
    if mismatch == 'draft':
        data['stars_draft_id'] = 'new-draft'
    elif mismatch == 'quantity':
        data['stars_selection']['quantity'] = 1000000
    else:
        data['stars_confirmation'][mismatch] = 0.01
    query, save = install_confirmation_mocks(monkeypatch, st4_confirmaton, data)
    query.data = 'yes'

    await st4_confirmaton.confirm_stars_order(query, AsyncMock())

    save.assert_not_awaited()
    st4_confirmaton.get_internal_order_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_stars_calculation_finishing_after_new_draft_cannot_create_order(monkeypatch):
    data = stars_data()
    data.pop('stars_confirmation')

    async def read(*args):
        return deepcopy(data)

    async def update(key, **changes):
        data.update(deepcopy(changes))

    async def price(quantity):
        assert quantity == 100
        data.clear()
        data.update(stars_draft_id='new-draft',
                    stars_selection={'draft_id': 'new-draft', 'quantity': 1000000}, msgs_to_delete=[])
        return 2

    monkeypatch.setattr(st3_username_selection.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(st3_username_selection.usd, 'display_context', AsyncMock(return_value=('RUB', 1)))
    monkeypatch.setattr(st3_username_selection.storage, 'get_data', read)
    monkeypatch.setattr(st3_username_selection.storage, 'update_data', update)
    monkeypatch.setattr(st3_username_selection.usdt, 'to_rub_rate', AsyncMock(return_value=80))
    monkeypatch.setattr(st3_username_selection, 'get_stars_price_per_star', price)
    msg = SimpleNamespace(chat=SimpleNamespace(id=42), from_user=SimpleNamespace(id=42), message_id=100,
                          text='valid_name', answer=AsyncMock(return_value=SimpleNamespace(message_id=200)))

    await st3_username_selection._(msg, AsyncMock())

    assert data['stars_confirmation']['quantity'] == 100
    assert data['stars_selection']['quantity'] == 1000000
    query, save = install_confirmation_mocks(monkeypatch, st4_confirmaton, data)
    query.data = 'yes'
    await st4_confirmaton.confirm_stars_order(query, AsyncMock())
    save.assert_not_awaited()
