from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import loader
from busines_logic import balance_recharge
from handlers.admin_panel import give_balance_to_user as manual
from handlers.balance_recharge import st2_choosing_amount, st4_choose_payment_method
from handlers.buy_stars import st3_username_selection, st4_confirmaton
from handlers.callback_handlers import cancel_order, switch_currency
from handlers.new_order import st4_make_order
from utils import navigation, order_status
from utils.currencies import usd
from utils.states import AdminStates


def query(data, user_id=42):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=user_id), answer=AsyncMock(),
                           message=SimpleNamespace(chat=SimpleNamespace(id=user_id),
                                                   answer=AsyncMock(), delete=AsyncMock()))


@pytest.mark.parametrize('amount', ['NaN', 'sNaN', 'Infinity', '-Infinity', '-1', '0', '1e100'])
def test_manual_amount_parser_rejects_nonfinite_and_nonpositive_values(amount):
    assert manual._parse_amount(amount) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('selling_price', [1, 178.57])
async def test_stars_sale_with_negative_estimated_margin_is_not_created(monkeypatch, selling_price):
    monkeypatch.setattr(st3_username_selection.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(st3_username_selection.storage, 'get_data', AsyncMock(return_value={
        'stars_draft_id': 'old', 'stars_selection': {'draft_id': 'old', 'quantity': 100}, 'msgs_to_delete': [],
    }))
    update = AsyncMock()
    monkeypatch.setattr(st3_username_selection.storage, 'update_data', update)
    monkeypatch.setattr(st3_username_selection.usdt, 'to_rub_rate', AsyncMock(return_value=100))
    monkeypatch.setattr(st3_username_selection, 'get_stars_price_per_star', AsyncMock(return_value=selling_price / 100))
    state = AsyncMock()
    msg = SimpleNamespace(chat=SimpleNamespace(id=42), from_user=SimpleNamespace(id=42),
                          message_id=1, text='valid_user', answer=AsyncMock())
    await st3_username_selection._(msg, state)
    state.set_state.assert_not_awaited()
    assert all('stars_confirmation' not in call.kwargs for call in update.call_args_list)


@pytest.mark.asyncio
async def test_currency_selection_clears_fsm_and_keeps_ledger(monkeypatch):
    monkeypatch.setattr(switch_currency.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(return_value=Decimal(98)))
    save = AsyncMock()
    monkeypatch.setattr(switch_currency.users, 'switch_currency', save)
    remove = AsyncMock()
    monkeypatch.setattr(switch_currency.storage, 'delete_data', remove)
    menu = AsyncMock()
    monkeypatch.setattr(switch_currency, 'return_to_menu', menu)
    balance = AsyncMock()
    monkeypatch.setattr(switch_currency.users, 'update_balance', balance)
    state = AsyncMock()
    await switch_currency.select_currency(query('select_currency:USD'), state)
    save.assert_awaited_once_with(42, 'USD')
    state.clear.assert_awaited_once()
    remove.assert_awaited_once()
    balance.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_confirmation_cannot_confirm_new_quote(monkeypatch):
    monkeypatch.setattr(st4_choose_payment_method.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(st4_choose_payment_method.storage, 'get_data', AsyncMock(return_value={'quote_token': 'new'}))
    state = AsyncMock()
    event = query('confirm_recharge:old')
    await st4_choose_payment_method._(event, state)
    state.set_state.assert_not_awaited()
    event.message.answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('module,handler,effect', [
    (st4_confirmaton, st4_confirmaton.confirm_stars_order, 'save_unpaid_order'),
    (cancel_order, cancel_order.confirm_cancel, 'cancel_not_accepted_order_by_internal_order_id'),
    (st4_make_order, st4_make_order._, 'save_unpaid_order'),
])
async def test_stale_confirmation_message_cannot_affect_new_fsm(monkeypatch, module, handler, effect):
    monkeypatch.setattr(module.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(module.storage, 'get_data', AsyncMock(return_value={
        'confirmation_message_id': 200, 'order_id': '42_N002',
    }))
    mutation = AsyncMock()
    monkeypatch.setattr(module, effect, mutation)
    event = query('yes')
    event.message.message_id = 100
    await handler(event, AsyncMock())
    mutation.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_admin_confirmation_cannot_credit_new_manual_quote(monkeypatch):
    monkeypatch.setattr(manual, '_is_admin', AsyncMock(return_value=True))
    apply = AsyncMock()
    monkeypatch.setattr(balance_recharge, 'apply_manual_deposit', apply)
    state = AsyncMock()
    state.get_data.return_value = {
        'confirmation_message_id': 200, 'target_user': {'id': 42},
        'amount': 980, 'operation_id': 'new',
    }
    event = query(manual.ADMIN_CONFIRM_DEPOSIT_CALLBACK, 1)
    event.message.message_id = 100
    await manual.confirm_balance_deposit(event, state)
    apply.assert_not_awaited()


@pytest.mark.asyncio
async def test_usd_input_stores_separate_quote_and_rub_legacy_fields(monkeypatch):
    monkeypatch.setattr(st2_choosing_amount.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(return_value=Decimal(98)))
    monkeypatch.setattr(st2_choosing_amount.storage, 'get_data', AsyncMock(return_value={
        'currency': 'USD', 'conversion_rate': '10', 'minimum_display': '50.00',
        'minimal_recharge_amount': 500,
    }))
    monkeypatch.setattr(st2_choosing_amount.admin, 'get_balance_recharge_commission', AsyncMock(return_value=5))
    update = AsyncMock()
    monkeypatch.setattr(st2_choosing_amount.storage, 'update_data', update)
    msg = SimpleNamespace(from_user=SimpleNamespace(id=42), chat=SimpleNamespace(id=42),
                          text='10,00', message_id=1, answer=AsyncMock(return_value=SimpleNamespace(message_id=2)))
    await st2_choosing_amount._(msg)
    saved = update.call_args.kwargs
    assert saved['amount'] == saved['invoice_amount_rub'] == 980
    assert saved['amount_with_commission'] == saved['credited_amount_rub'] == 931
    assert saved['input_amount'] == 10
    assert saved['conversion_rate'] == '98'
    markup = msg.answer.call_args.kwargs['reply_markup']
    assert markup.inline_keyboard[0][0].callback_data == 'confirm_recharge:' + saved['quote_token']


@pytest.mark.asyncio
async def test_manual_usd_quote_is_locked_before_confirmation(monkeypatch):
    monkeypatch.setattr(manual, '_is_admin', AsyncMock(return_value=True))
    monkeypatch.setattr(manual.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(return_value=Decimal(98)))
    state = AsyncMock()
    state.get_data.return_value = {
        'target_user': {'id': 42, 'name': '<unsafe>'},
        'input_currency': 'USD', 'conversion_rate': '10',
    }
    msg = SimpleNamespace(from_user=SimpleNamespace(id=1), text='10',
                          answer=AsyncMock(return_value=SimpleNamespace(message_id=123)))
    await manual.take_balance_amount(msg, state)
    data = state.update_data.call_args_list[0].kwargs
    assert data['amount'] == 980
    assert data['quote']['input_currency'] == 'USD'
    assert data['quote']['conversion_rate'] == '98'
    state.set_state.assert_awaited_once_with(AdminStates.waiting_for_balance_confirmation)
    text = msg.answer.call_args.args[0]
    assert '980.00 RUB' in text
    assert '&lt;unsafe&gt;' in text and '<unsafe>' not in text
    assert 'Credit ' in text


@pytest.mark.asyncio
async def test_manual_deposit_currency_choices_are_only_rub_and_usd(monkeypatch):
    monkeypatch.setattr(manual, '_is_admin', AsyncMock(return_value=True))
    monkeypatch.setattr(manual.users, 'get_user_lang', AsyncMock(return_value='en'))
    collection = SimpleNamespace(find_one=AsyncMock(return_value={'id': 42, 'name': 'User'}))
    monkeypatch.setattr(loader, 'db_users', collection)
    msg = SimpleNamespace(from_user=SimpleNamespace(id=1), text='42', answer=AsyncMock())
    await manual.take_target_user_id(msg, AsyncMock())
    markup = msg.answer.call_args.kwargs['reply_markup']
    assert [button.text for row in markup.inline_keyboard for button in row] == ['RUB', 'USD']


@pytest.mark.asyncio
async def test_old_usdt_currency_button_is_rejected(monkeypatch):
    monkeypatch.setattr(manual, '_is_admin', AsyncMock(return_value=True))
    rate = AsyncMock()
    monkeypatch.setattr(usd, 'to_rub_rate', rate)
    state = AsyncMock()
    await manual.take_balance_currency(query('admin_deposit_currency:USDT', 1), state)
    rate.assert_not_awaited()
    state.update_data.assert_not_awaited()
    state.set_state.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('lang,word', [('en', 'Credit '), ('ru', 'Начислить')])
async def test_manual_confirmation_is_localized_and_escaped(lang, word):
    text = await manual._build_confirmation_text({'id': 42, 'name': '<name>'}, 980, lang)
    assert word in text and '980' in text
    assert '&lt;name&gt;' in text and '<name>' not in text


@pytest.mark.asyncio
@pytest.mark.parametrize('lang,word', [('en', 'Credited '), ('ru', 'Готово.')])
async def test_manual_completed_response_is_localized(monkeypatch, lang, word):
    monkeypatch.setattr(manual, '_is_admin', AsyncMock(return_value=True))
    monkeypatch.setattr(manual.users, 'get_user_lang', AsyncMock(return_value=lang))
    monkeypatch.setattr(balance_recharge, 'apply_manual_deposit', AsyncMock(return_value=(980, False)))
    monkeypatch.setattr(manual, 'notification_to_user', AsyncMock())
    monkeypatch.setattr(manual, 'safe_delete_callback_message', AsyncMock())
    state = AsyncMock()
    state.get_data.return_value = {
        'confirmation_message_id': 200, 'target_user': {'id': 42, 'name': '<name>'},
        'amount': 980, 'operation_id': 'test',
    }
    event = query(manual.ADMIN_CONFIRM_DEPOSIT_CALLBACK, 1)
    event.message.message_id = 200
    await manual.confirm_balance_deposit(event, state)
    assert word in event.message.answer.call_args.args[0]
    assert '&lt;name&gt;' in event.message.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_expired_rate_blocks_new_input_quote_even_if_fsm_has_old_rate(monkeypatch):
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(side_effect=usd.RateUnavailable()))
    monkeypatch.setattr(st2_choosing_amount.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(st2_choosing_amount.storage, 'get_data', AsyncMock(return_value={
        'currency': 'USD', 'conversion_rate': '98', 'minimal_recharge_amount': 500,
    }))
    update = AsyncMock()
    monkeypatch.setattr(st2_choosing_amount.storage, 'update_data', update)
    msg = SimpleNamespace(from_user=SimpleNamespace(id=42), chat=SimpleNamespace(id=42),
                          text='10', message_id=1, answer=AsyncMock())
    await st2_choosing_amount._(msg)
    update.assert_not_awaited()
    assert 'unavailable' in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_expired_rate_blocks_new_manual_quote(monkeypatch):
    monkeypatch.setattr(manual, '_is_admin', AsyncMock(return_value=True))
    monkeypatch.setattr(manual.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(side_effect=usd.RateUnavailable()))
    state = AsyncMock()
    state.get_data.return_value = {
        'target_user': {'id': 42}, 'input_currency': 'USD', 'conversion_rate': '98',
    }
    msg = SimpleNamespace(from_user=SimpleNamespace(id=1), text='10', answer=AsyncMock())
    await manual.take_balance_amount(msg, state)
    state.update_data.assert_not_awaited()
    state.set_state.assert_not_awaited()
    assert 'unavailable' in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_manual_credit_retries_with_same_operation_and_metadata(monkeypatch):
    credit_once = AsyncMock(return_value={'balance_after': 980})
    monkeypatch.setattr(balance_recharge.users, 'credit_once', credit_once)
    collection = SimpleNamespace(find_one=AsyncMock(return_value=None),
                                 update_one=AsyncMock(return_value=SimpleNamespace(upserted_id='id')))
    monkeypatch.setattr(loader, 'motor_client', {'isolated_tests': {'transactions': collection}})
    quote = usd.build_recharge_quote(10, 'USD', 98, 0)
    assert await balance_recharge.apply_manual_deposit(
        admin_id=1, target_user={'id': 42}, amount=980, operation_id='test', quote=quote
    ) == (980, False)
    credit_once.assert_awaited_once_with(42, 980, 'manual:test')
    document = collection.update_one.call_args.args[1]['$setOnInsert']
    assert document['currency'] == 'RUB'
    assert document['meta']['input_currency'] == 'USD'
    collection.find_one.return_value = {'balance_after': 980, 'user_id': 42, 'amount': 980}
    assert await balance_recharge.apply_manual_deposit(
        admin_id=1, target_user={'id': 42}, amount=980, operation_id='test', quote=quote
    ) == (980, True)
    credit_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_menu_labels_usd_as_equivalent(monkeypatch):
    monkeypatch.setattr(navigation.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(navigation.users, 'get_balance', AsyncMock(return_value=1960))
    monkeypatch.setattr(navigation.users, 'get_user_currency', AsyncMock(return_value='USD'))
    monkeypatch.setattr(usd, 'display_context', AsyncMock(return_value=('USD', Decimal(98))))
    monkeypatch.setattr(navigation.storage, 'delete_data', AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr(navigation.bot, 'send_message', send)
    await navigation.return_to_menu(42, AsyncMock())
    text = send.call_args.args[1]
    assert '20.00 USD' in text and 'RUB balance' in text
    labels = [button.text for row in send.call_args.kwargs['reply_markup'].inline_keyboard for button in row]
    assert '💱 Currency: USD' in labels


@pytest.mark.asyncio
async def test_order_status_formats_total_without_mutating_saved_rubles(monkeypatch):
    saved = {'internal_order_id': '42_N001', 'total_amount': 980, 'status': 'Completed'}
    monkeypatch.setattr(order_status.orders, 'get_order_info', AsyncMock(return_value=saved))
    monkeypatch.setattr(usd, 'display_context', AsyncMock(return_value=('USD', Decimal(98))))
    text = await order_status.get_order_status_text(42, 'en', {'Default:123': {}})
    assert '10.00 USD' in text
    assert saved['total_amount'] == 980
